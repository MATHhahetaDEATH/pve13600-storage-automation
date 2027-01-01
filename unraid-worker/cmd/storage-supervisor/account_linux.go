//go:build linux

package main

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

const accountMarker = "PVE Storage Worker managed service"
const accountShell = "/bin/false"

func accountState(s settings, passwd, group, shadow string) (bool, error) {
	uid, gid := strconv.Itoa(s.UID), strconv.Itoa(s.GID)
	conflict := errors.New("service account name, UID, GID or membership conflicts")
	var userSeen, groupSeen, locked bool
	for _, line := range strings.Split(passwd, "\n") {
		fields := strings.Split(line, ":")
		if len(fields) != 7 || (fields[0] != accountName && fields[2] != uid && fields[3] != gid) {
			continue
		}
		if userSeen || line != strings.Join([]string{accountName, "x", uid, gid, accountMarker, "/nonexistent", accountShell}, ":") {
			return false, conflict
		}
		userSeen = true
	}
	for _, line := range strings.Split(group, "\n") {
		fields := strings.Split(line, ":")
		if len(fields) != 4 {
			continue
		}
		if fields[0] == accountName || fields[2] == gid {
			if groupSeen || fields[0] != accountName || fields[2] != gid || fields[3] != "" {
				return false, conflict
			}
			groupSeen = true
		}
		for _, member := range strings.Split(fields[3], ",") {
			if member == accountName {
				return false, conflict
			}
		}
	}
	for _, line := range strings.Split(shadow, "\n") {
		fields := strings.Split(line, ":")
		if len(fields) > 1 && fields[0] == accountName {
			if locked || !(strings.HasPrefix(fields[1], "!") || fields[1] == "*") {
				return false, conflict
			}
			locked = true
		}
	}
	if userSeen != groupSeen || userSeen != locked {
		return false, conflict
	}
	return userSeen, nil
}

func localAccount(s settings) (bool, error) {
	passwd, e1 := os.ReadFile("/etc/passwd")
	group, e2 := os.ReadFile("/etc/group")
	shadow, e3 := os.ReadFile("/etc/shadow")
	if errors.Join(e1, e2, e3) != nil {
		return false, errors.New("cannot inspect local account databases")
	}
	return accountState(s, string(passwd), string(group), string(shadow))
}

func ensureAccount(ctx context.Context, path string, s settings) error {
	exists, err := localAccount(s)
	if err != nil {
		return err
	}
	claimPath := filepath.Join(path, "account.json")
	var claim struct{ UID, GID int }
	err = readLocal(claimPath, &claim)
	if exists {
		if err != nil || claim.UID != s.UID || claim.GID != s.GID {
			return errors.New("existing service account has no verified runtime claim")
		}
		return nil
	}
	if !os.IsNotExist(err) {
		return errors.New("service account disappeared or runtime claim is invalid")
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	if command(ctx, "/usr/sbin/groupadd", "-g", strconv.Itoa(s.GID), accountName).Run() != nil ||
		command(ctx, "/usr/sbin/useradd", "-M", "-N", "-u", strconv.Itoa(s.UID), "-g", strconv.Itoa(s.GID),
			"-d", "/nonexistent", "-s", accountShell, "-c", accountMarker, accountName).Run() != nil {
		return errors.New("service account creation failed or is incomplete")
	}
	if exists, err = localAccount(s); err != nil || !exists {
		return errors.New("created service account failed verification")
	}
	claim.UID, claim.GID = s.UID, s.GID
	return writeLocal(claimPath, claim)
}

func workerCommand(ctx context.Context, path string, s settings, collector bool, option string) *exec.Cmd {
	args := []string{option, "-snapshot-dir", snapshotDir, "-snapshot-gid", strconv.Itoa(s.GID)}
	if collector {
		args = append(args, "-mode", "collector", "-config", path+"/observer.json")
	} else {
		args = append(args, "-mode", "observation", "-listen", s.Listen, "-tls-config", path+"/authorization.json",
			"-tls-cert", path+"/server.pem", "-tls-key", path+"/server.key", "-client-ca", path+"/client-ca.pem")
	}
	cmd := command(ctx, path+"/storage-worker", args...)
	cmd.Dir = path
	cmd.SysProcAttr = &syscall.SysProcAttr{}
	if !collector {
		cmd.SysProcAttr.Credential = &syscall.Credential{Uid: uint32(s.UID), Gid: uint32(s.GID), Groups: []uint32{}}
	}
	return cmd
}

func preflight(ctx context.Context, path string, s settings) error {
	ctx, cancel := context.WithTimeout(ctx, 4*time.Second)
	defer cancel()
	if workerCommand(ctx, path, s, true, "-check-config").Run() != nil {
		return errors.New("candidate collector configuration check failed")
	}
	if workerCommand(ctx, path, s, false, "-check-config").Run() != nil {
		return errors.New("candidate HTTPS configuration or TLS check failed")
	}
	return nil
}
