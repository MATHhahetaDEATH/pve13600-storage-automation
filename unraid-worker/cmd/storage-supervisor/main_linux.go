//go:build linux

// storage-supervisor is a root-only, local controller for the two Worker modes.
package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"
)

const (
	runtimeDir  = "/run/pvestorage-worker"
	snapshotDir = "/run/pvestorage-managed-snapshot"
	accountName = "pvestorage-worker"
)

var releaseName = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$`)

type request struct {
	Serial    uint64 `json:"serial"`
	Stop      uint64 `json:"stop"`
	Mounted   bool   `json:"mounted"`
	Run       bool   `json:"run"`
	Operation string `json:"operation"`
	Release   string `json:"release,omitempty"`
}

type status struct {
	Serial          uint64 `json:"serial"`
	Phase           string `json:"phase"`
	Result          string `json:"result,omitempty"`
	Release         string `json:"release,omitempty"`
	Collector       bool   `json:"collector_process"`
	HTTPS           bool   `json:"https_process"`
	Listening       bool   `json:"https_listening"`
	Snapshot        string `json:"snapshot"`
	AllTargetsReady bool   `json:"all_targets_ready"`
}

func main() {
	code, err := run(os.Args[1:])
	if err != nil {
		fmt.Fprintln(os.Stderr, "pvestorage-worker:", err)
	}
	os.Exit(code)
}

func run(args []string) (int, error) {
	if os.Geteuid() != 0 || len(args) < 1 || len(args) > 2 {
		return 2, errors.New("root usage: storage-supervisor init|serve|status|start|stop|mounted|unmounting|upgrade RELEASE|rollback [RELEASE]")
	}
	syscall.Umask(0077)
	command := args[0]
	var release string
	if len(args) == 2 {
		release = args[1]
		if (command != "upgrade" && command != "rollback") || !releaseName.MatchString(release) {
			return 2, errors.New("invalid command or release name")
		}
	} else if command == "upgrade" {
		return 2, errors.New("upgrade requires a release name")
	}
	if command == "init" || command == "serve" {
		if err := checkRuntime(runtimeDir); err != nil {
			return 1, err
		}
		if command == "init" {
			// Bootstrap validates the staged settings before publishing files.
			path, err := os.Executable()
			var settings settings
			if err != nil || readLocal(filepath.Join(filepath.Dir(path), "settings.json"), &settings) != nil || !settings.valid() {
				return 1, errors.New("missing or invalid bootstrap settings")
			}
			return 0, nil
		}
		if err := serve(runtimeDir); err != nil {
			return 1, err
		}
		return 0, nil
	}
	if err := checkRuntime(runtimeDir); err != nil {
		if os.IsNotExist(err) && (command == "stop" || command == "status" || command == "unmounting") {
			if command == "status" {
				return 3, errors.New("runtime unavailable")
			}
			return 0, nil
		}
		return 1, err
	}
	switch command {
	case "status":
		return report(runtimeDir)
	case "start", "stop", "mounted", "unmounting", "upgrade", "rollback":
	default:
		return 2, errors.New("unknown lifecycle command")
	}
	intent, err := submit(runtimeDir, command, release)
	if err != nil {
		return 1, err
	}
	// Hooks only publish the desired state. They never wait for the daemon,
	// an observation command, a child, or the deployment volume.
	if command == "mounted" || command == "unmounting" {
		return 0, nil
	}
	return waitFor(runtimeDir, intent, command)
}

func checkRootDirectory(path string, forbidden os.FileMode) error {
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if !info.IsDir() || info.Sys().(*syscall.Stat_t).Uid != 0 || info.Mode()&(os.ModeSetuid|os.ModeSetgid|os.ModeSticky|forbidden) != 0 {
		return errors.New("unsafe root-owned directory")
	}
	return nil
}

func checkRuntime(path string) error {
	if err := checkRootDirectory(filepath.Dir(path), 0022); err != nil {
		return err
	}
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	owner := info.Sys().(*syscall.Stat_t)
	if info.Mode() != os.ModeDir|0711 || owner.Uid != 0 || owner.Gid != 0 {
		return errors.New("unsafe runtime directory")
	}
	var fs syscall.Statfs_t
	// Linux statfs flags ST_RDONLY, ST_NOSUID, ST_NODEV and ST_NOEXEC.
	if err := syscall.Statfs(path, &fs); err != nil || fs.Type != 0x01021994 ||
		fs.Flags&15 != 6 || fs.Bsize <= 0 || fs.Blocks*uint64(fs.Bsize) != 64<<20 {
		return errors.New("runtime requires a 64 MiB executable tmpfs with nosuid and nodev")
	}
	guard := filepath.Join(filepath.Dir(path), ".pvestorage-worker-bootstrap")
	if err := checkRootDirectory(guard, 0077); err != nil {
		return errors.New("runtime mount receipt directory unavailable")
	}
	file, err := os.OpenFile(filepath.Join(guard, "mount-id"), os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return errors.New("runtime mount receipt unavailable")
	}
	defer file.Close()
	receipt, err := readMaterial(file, 32, 0600, 0, false)
	if err != nil {
		return errors.New("invalid runtime mount receipt")
	}
	dir, err := os.OpenFile(path, os.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return err
	}
	defer dir.Close()
	id, err := mountID(dir)
	if err != nil || string(receipt) != fmt.Sprintf("%d\n", id) {
		return errors.New("runtime mount does not match bootstrap receipt")
	}
	return nil
}

func acquire(path string) (*os.File, error) {
	file, err := os.OpenFile(path, os.O_RDWR|os.O_CREATE|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0600)
	if err != nil {
		return nil, errors.New("cannot open lifecycle lock")
	}
	info, err := file.Stat()
	if err != nil || info.Mode() != 0600 || info.Sys().(*syscall.Stat_t).Uid != 0 || info.Sys().(*syscall.Stat_t).Nlink != 1 {
		file.Close()
		return nil, errors.New("unsafe lifecycle lock")
	}
	if err := syscall.Flock(int(file.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		file.Close()
		return nil, err
	}
	return file, nil
}

func readJSON(data []byte, value any) error {
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(value); err != nil || decoder.Decode(new(any)) != io.EOF {
		return errors.New("invalid deployment JSON")
	}
	return nil
}

func readLocal(path string, value any) error {
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return err
	}
	defer file.Close()
	data, err := readMaterial(file, 16<<10, 0600, 0, filepath.Base(path) != "settings.json")
	if err != nil {
		return err
	}
	return readJSON(data, value)
}

func writeLocal(path string, value any) error {
	data, err := json.Marshal(value)
	if err != nil {
		return err
	}
	file, err := os.CreateTemp(filepath.Dir(path), ".state-")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	_, writeErr := file.Write(append(data, '\n'))
	closeErr := file.Close()
	if err := errors.Join(writeErr, closeErr); err != nil {
		return err
	}
	return os.Rename(file.Name(), path)
}

func readRequest(path string) (request, error) {
	var intent request
	err := readLocal(filepath.Join(path, "request.json"), &intent)
	if os.IsNotExist(err) {
		err = nil
	}
	return intent, err
}

func applyRequest(intent request, command, release string) (request, error) {
	switch command {
	case "mounted":
		if !intent.Mounted {
			intent.Mounted, intent.Run = true, true
			intent.Operation, intent.Release = "start", ""
		}
	case "unmounting", "stop":
		if intent.Run || (command == "unmounting" && intent.Mounted) {
			intent.Stop++
		}
		intent.Run = false
		intent.Operation, intent.Release = "", ""
		if command == "unmounting" {
			intent.Mounted = false
		}
	case "start", "upgrade", "rollback":
		if !intent.Mounted {
			return intent, errors.New("array mount event required")
		}
		if command == "start" && intent.Run {
			return intent, nil
		}
		intent.Run, intent.Operation, intent.Release = true, command, release
	}
	return intent, nil
}

func submit(path, command, release string) (request, error) {
	const budget = 200 * time.Millisecond
	deadline := time.Now().Add(budget)
	var lock *os.File
	for {
		var err error
		lock, err = acquire(filepath.Join(path, "request.lock"))
		if err == nil {
			break
		}
		if !errors.Is(err, syscall.EWOULDBLOCK) || time.Now().After(deadline) {
			return request{}, errors.New("cannot lock lifecycle request within deadline")
		}
		time.Sleep(10 * time.Millisecond)
	}
	defer lock.Close()
	previous, err := readRequest(path)
	if err != nil {
		return previous, errors.New("lifecycle request state is invalid")
	}
	next, err := applyRequest(previous, command, release)
	if err != nil {
		return next, err
	}
	if previous != next || command == "upgrade" || command == "rollback" {
		next.Serial++
		return next, writeLocal(filepath.Join(path, "request.json"), next)
	}
	return next, nil
}

func report(path string) (int, error) {
	lease, err := acquire(filepath.Join(path, "daemon.lock"))
	if err == nil {
		lease.Close()
		workerLease, err := acquire(filepath.Join(path, "supervisor.lock"))
		if errors.Is(err, syscall.EWOULDBLOCK) {
			return 1, errors.New("workers still hold the lease after supervisor exit")
		}
		if err != nil {
			return 1, err
		}
		workerLease.Close()
		return 3, errors.New("supervisor absent")
	}
	if !errors.Is(err, syscall.EWOULDBLOCK) {
		return 1, err
	}
	var value status
	if err := readLocal(filepath.Join(path, "status.json"), &value); err != nil {
		return 1, errors.New("supervisor status unavailable")
	}
	if err := json.NewEncoder(os.Stdout).Encode(value); err != nil {
		return 1, err
	}
	if value.Phase == "stopped" {
		return 3, nil
	}
	if value.Phase != "running" {
		return 1, nil
	}
	if value.Result != "" && strings.HasSuffix(value.Result, "worker_not_reaped") {
		return 1, nil
	}
	return 0, nil
}

func waitFor(path string, intent request, command string) (int, error) {
	deadline := time.Now().Add(18 * time.Second)
	if command == "stop" {
		deadline = time.Now().Add(8 * time.Second)
	}
	for time.Now().Before(deadline) {
		lease, err := acquire(filepath.Join(path, "supervisor.lock"))
		if err == nil {
			lease.Close()
			if command == "stop" {
				return 0, nil
			}
			return 1, errors.New("supervisor is absent")
		}
		var value status
		if readLocal(filepath.Join(path, "status.json"), &value) == nil && value.Serial >= intent.Serial {
			if value.Serial != intent.Serial {
				return 1, errors.New("lifecycle request superseded")
			}
			if command == "stop" && value.Phase == "stopped" {
				return 0, nil
			}
			if value.Phase == "running" && command != "stop" {
				if value.Result != "" && command != "start" {
					return 1, errors.New(value.Result)
				}
				return 0, nil
			}
			if value.Phase == "failed" || value.Phase == "stop_timeout" || strings.HasSuffix(value.Result, "worker_not_reaped") {
				return 1, fmt.Errorf("%s: %s", value.Phase, value.Result)
			}
		}
		time.Sleep(100 * time.Millisecond)
	}
	return 1, errors.New("lifecycle request still pending; inspect status")
}
