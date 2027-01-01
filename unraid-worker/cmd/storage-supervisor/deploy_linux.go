//go:build linux

package main

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
)

const (
	maxBinary = 16 << 20
	maxConfig = 64 << 10
	reserve   = 4 << 20
	deployDir = ".pvestorage-worker"
)

var uuidPattern = regexp.MustCompile(`(?i)^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$`)
var errSelectionSync = errors.New("selection published but directory sync failed")

type settings struct {
	Mount           string `json:"mount"`
	Device          string `json:"device"`
	UUID            string `json:"uuid"`
	DeploymentInode uint64 `json:"deployment_inode"`
	UID             int    `json:"uid"`
	GID             int    `json:"gid"`
	Listen          string `json:"listen"`
}

func (s settings) valid() bool {
	_, port, listenErr := net.SplitHostPort(s.Listen)
	p, portErr := strconv.Atoi(port)
	return filepath.Dir(s.Mount) == "/mnt" && filepath.Clean(s.Mount) == s.Mount &&
		s.Mount != "/mnt/user" && s.Mount != "/mnt/user0" && strings.HasPrefix(s.Device, "/dev/") &&
		filepath.Clean(s.Device) == s.Device && !strings.ContainsAny(s.Mount+s.Device, "\x00\r\n") &&
		uuidPattern.MatchString(s.UUID) && s.DeploymentInode != 0 &&
		s.UID >= 100 && s.UID < 65534 && s.GID >= 100 && s.GID < 65534 &&
		listenErr == nil && portErr == nil && p >= 1024 && p <= 65535
}

type mountEntry struct {
	ID     json.Number `json:"id"`
	Target string      `json:"target"`
	Type   string      `json:"fstype"`
	UUID   string      `json:"uuid"`
	Source string      `json:"source"`
}

func selectMount(entries []mountEntry, s settings) (uint64, error) {
	var id uint64
	for _, entry := range entries {
		if entry.Target != s.Mount {
			continue
		}
		number, err := strconv.ParseUint(entry.ID.String(), 10, 64)
		if id != 0 || err != nil || number == 0 || entry.Type != "btrfs" || !strings.EqualFold(entry.UUID, s.UUID) || entry.Source != s.Device {
			return 0, errors.New("deployment mount identity mismatch")
		}
		id = number
	}
	if id == 0 {
		return 0, errors.New("deployment mount missing")
	}
	return id, nil
}

type cappedOutput struct {
	data  []byte
	limit int
}

func (b *cappedOutput) Write(p []byte) (int, error) {
	if len(p) > b.limit-len(b.data) {
		return 0, errors.New("command output limit exceeded")
	}
	b.data = append(b.data, p...)
	return len(p), nil
}

func command(ctx context.Context, path string, args ...string) *exec.Cmd {
	cmd := exec.CommandContext(ctx, path, args...)
	cmd.Env = []string{"LC_ALL=C", "PATH=/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin", "BLKID_FILE=/dev/null"}
	cmd.Dir = "/run"
	cmd.WaitDelay = 250 * time.Millisecond
	return cmd
}

func systemMount(ctx context.Context, s settings) (uint64, error) {
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	output := &cappedOutput{limit: 1 << 20}
	for _, path := range []string{"/usr/bin/findmnt", "/bin/findmnt"} {
		cmd := command(ctx, path, "--kernel", "--list", "--json", "--output", "ID,TARGET,FSTYPE,UUID,SOURCE")
		cmd.Stdout = output
		if err := cmd.Run(); err != nil {
			if errors.Is(err, os.ErrNotExist) {
				continue
			}
			return 0, errors.New("cannot inventory deployment mounts")
		}
		var inventory struct {
			Filesystems []mountEntry `json:"filesystems"`
		}
		if readJSON(output.data, &inventory) != nil {
			return 0, errors.New("invalid deployment mount inventory")
		}
		return selectMount(inventory.Filesystems, s)
	}
	return 0, errors.New("findmnt unavailable")
}

func mountID(file *os.File) (uint64, error) {
	data, err := os.ReadFile(fmt.Sprintf("/proc/self/fdinfo/%d", file.Fd()))
	if err == nil {
		for _, line := range strings.Split(string(data), "\n") {
			if value, ok := strings.CutPrefix(line, "mnt_id:"); ok {
				return strconv.ParseUint(strings.TrimSpace(value), 10, 64)
			}
		}
	}
	return 0, errors.New("cannot identify open mount")
}

func openAt(parent *os.File, name string, flags int, id uint64) (*os.File, error) {
	fd, err := syscall.Openat(int(parent.Fd()), name, flags|syscall.O_CLOEXEC|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	file := os.NewFile(uintptr(fd), name)
	if actual, err := mountID(file); err != nil || actual != id {
		file.Close()
		return nil, errors.New("deployment path crossed a mount boundary")
	}
	return file, nil
}

func privateDir(parent *os.File, name string, id uint64) (*os.File, error) {
	file, err := openAt(parent, name, syscall.O_DIRECTORY, id)
	if err != nil {
		return nil, err
	}
	info, err := file.Stat()
	if err != nil || info.Mode() != os.ModeDir|0700 || info.Sys().(*syscall.Stat_t).Uid != 0 || info.Sys().(*syscall.Stat_t).Gid != 0 {
		file.Close()
		return nil, errors.New("unsafe private deployment directory")
	}
	return file, nil
}

func openPrivateDeployment(root *os.File, id, inode uint64) (*os.File, error) {
	base, err := privateDir(root, deployDir, id)
	if err != nil {
		return nil, errors.New("private deployment directory unavailable or unsafe")
	}
	rootInfo, rootErr := root.Stat()
	baseInfo, baseErr := base.Stat()
	// Btrfs inode numbers are scoped to a subvolume. Match the device
	// reported by the open mount root to exclude nested subvolumes.
	if rootErr != nil || baseErr != nil || inode == 0 ||
		baseInfo.Sys().(*syscall.Stat_t).Dev != rootInfo.Sys().(*syscall.Stat_t).Dev ||
		baseInfo.Sys().(*syscall.Stat_t).Ino != inode {
		base.Close()
		return nil, errors.New("private deployment directory identity mismatch")
	}
	return base, nil
}

func openDeployment(ctx context.Context, s settings) (*os.File, uint64, error) {
	id, err := systemMount(ctx, s)
	if err != nil {
		return nil, 0, err
	}
	if err := checkRootDirectory("/mnt", 0022); err != nil {
		return nil, 0, err
	}
	root, err := os.OpenFile(s.Mount, os.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return nil, 0, errors.New("cannot open verified deployment mount")
	}
	defer root.Close()
	actual, err := mountID(root)
	var fs syscall.Statfs_t
	if err != nil || actual != id ||
		syscall.Fstatfs(int(root.Fd()), &fs) != nil || uint32(fs.Type) != 0x9123683e {
		return nil, 0, errors.New("unsafe or replaced deployment mount")
	}
	base, err := openPrivateDeployment(root, id, s.DeploymentInode)
	if err != nil {
		return nil, 0, err
	}
	return base, id, nil
}

func recheckDeployment(ctx context.Context, s settings, original os.FileInfo, id uint64,
	open func(context.Context, settings) (*os.File, uint64, error)) error {
	base, currentID, err := open(ctx, s)
	if err != nil {
		return err
	}
	defer base.Close()
	info, err := base.Stat()
	if err != nil || currentID != id || !os.SameFile(original, info) {
		return errors.New("private deployment directory moved or changed")
	}
	return nil
}

func readMaterial(file *os.File, limit int64, mode os.FileMode, gid uint32, allowUnlinked bool) ([]byte, error) {
	info, err := file.Stat()
	if err != nil || info.Mode() != mode || !info.Mode().IsRegular() || info.Size() <= 0 || info.Size() > limit {
		return nil, errors.New("invalid material type, size or mode")
	}
	stat := info.Sys().(*syscall.Stat_t)
	if stat.Uid != 0 || stat.Gid != gid || (stat.Nlink != 1 && !(allowUnlinked && stat.Nlink == 0)) {
		return nil, errors.New("invalid material ownership or links")
	}
	data, err := io.ReadAll(io.LimitReader(file, limit+1))
	if err != nil || int64(len(data)) != info.Size() {
		return nil, errors.New("material changed during read")
	}
	return data, nil
}

func readAt(parent *os.File, id uint64, name string, limit int64, mode os.FileMode) ([]byte, error) {
	file, err := openAt(parent, name, os.O_RDONLY, id)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	return readMaterial(file, limit, mode, 0, name == "selection.json")
}

type selection struct {
	Current  string `json:"current"`
	Previous string `json:"previous,omitempty"`
}

func readSelection(base *os.File, id uint64) (selection, error) {
	var current selection
	data, err := readAt(base, id, "selection.json", maxConfig, 0600)
	if err != nil || readJSON(data, &current) != nil || !releaseName.MatchString(current.Current) ||
		(current.Previous != "" && (!releaseName.MatchString(current.Previous) || current.Previous == current.Current)) {
		return selection{}, errors.New("invalid persistent release selection")
	}
	return current, nil
}

type manifest struct {
	Schema    int               `json:"schema"`
	Binary    string            `json:"binary"`
	Collector string            `json:"collector"`
	TLS       string            `json:"tls"`
	SHA256    map[string]string `json:"sha256"`
}

type material struct {
	name, directory, revision string
	limit                     int64
	sourceMode, runtimeMode   os.FileMode
	gid                       uint32
}

func (m manifest) materials(gid uint32) []material {
	return []material{
		{"storage-worker", "binaries", m.Binary, maxBinary, 0700, 0550, gid},
		{"observer.json", "collectors", m.Collector, maxConfig, 0600, 0600, 0},
		{"authorization.json", "tls", m.TLS, maxConfig, 0600, 0640, gid},
		{"server.pem", "tls", m.TLS, maxConfig, 0600, 0640, gid},
		{"server.key", "tls", m.TLS, maxConfig, 0600, 0640, gid},
		{"client-ca.pem", "tls", m.TLS, maxConfig, 0600, 0640, gid},
	}
}

type staged struct {
	path, release string
	before        selection
}

func enoughSpace(blocks uint64, blockSize int64) bool {
	return blockSize > 0 && blocks >= uint64((maxBinary+5*maxConfig+reserve+blockSize-1)/blockSize)
}

func stage(ctx context.Context, path string, s settings, intent request,
	open func(context.Context, settings) (*os.File, uint64, error)) (staged, error) {
	base, id, err := open(ctx, s)
	if err != nil {
		return staged{}, err
	}
	defer base.Close()
	original, err := base.Stat()
	if err != nil {
		return staged{}, errors.New("cannot identify private deployment directory")
	}
	before, err := readSelection(base, id)
	if err != nil {
		return staged{}, err
	}
	name := intent.Release
	if name == "" {
		name = before.Current
		if intent.Operation == "rollback" {
			name = before.Previous
		}
	}
	if !releaseName.MatchString(name) {
		return staged{}, errors.New("no previous release selected")
	}
	releases, err := privateDir(base, "releases", id)
	if err != nil {
		return staged{}, errors.New("releases directory unavailable or unsafe")
	}
	defer releases.Close()
	data, err := readAt(releases, id, name+".json", maxConfig, 0600)
	var m manifest
	if err != nil || readJSON(data, &m) != nil || m.Schema != 1 || len(m.SHA256) != 6 ||
		!releaseName.MatchString(m.Binary) || !releaseName.MatchString(m.Collector) || !releaseName.MatchString(m.TLS) {
		return staged{}, errors.New("invalid release manifest")
	}
	var fs syscall.Statfs_t
	if syscall.Statfs(path, &fs) != nil || fs.Type != 0x01021994 || !enoughSpace(fs.Bavail, fs.Bsize) || fs.Ffree < 16 {
		return staged{}, errors.New("insufficient private runtime tmpfs space")
	}
	tmp, err := os.MkdirTemp(path, ".stage-")
	if err != nil {
		return staged{}, errors.New("cannot create runtime stage")
	}
	defer os.RemoveAll(tmp)
	for _, item := range m.materials(uint32(s.GID)) {
		if ctx.Err() != nil {
			return staged{}, ctx.Err()
		}
		if err := stageMaterial(base, id, tmp, item, m.SHA256[item.name]); err != nil {
			return staged{}, fmt.Errorf("%s: %w", item.name, err)
		}
	}
	// Close all Cache handles before executing or supervising anything.
	releases.Close()
	base.Close()
	if os.Chown(tmp, 0, s.GID) != nil || os.Chmod(tmp, 0710) != nil {
		return staged{}, errors.New("cannot secure runtime stage")
	}
	if err := preflight(ctx, tmp, s); err != nil {
		return staged{}, err
	}
	if err := recheckDeployment(ctx, s, original, id, open); err != nil {
		return staged{}, err
	}
	final := filepath.Join(path, "version-"+strings.TrimPrefix(filepath.Base(tmp), ".stage-"))
	if ctx.Err() != nil || os.Rename(tmp, final) != nil {
		return staged{}, errors.New("cannot publish runtime version")
	}
	return staged{final, name, before}, nil
}

func stageMaterial(base *os.File, id uint64, tmp string, item material, digest string) error {
	category, err := privateDir(base, item.directory, id)
	if err != nil {
		return errors.New("material category unavailable or unsafe")
	}
	defer category.Close()
	revision, err := privateDir(category, item.revision, id)
	if err != nil {
		return errors.New("material revision unavailable or unsafe")
	}
	defer revision.Close()
	data, err := readAt(revision, id, item.name, item.limit, item.sourceMode)
	if err != nil {
		return errors.New("material unavailable or unsafe")
	}
	hash := sha256.Sum256(data)
	if digest != hex.EncodeToString(hash[:]) {
		return errors.New("material SHA-256 mismatch")
	}
	target := filepath.Join(tmp, item.name)
	if os.WriteFile(target, data, 0600) != nil || os.Chown(target, 0, int(item.gid)) != nil || os.Chmod(target, item.runtimeMode) != nil {
		return errors.New("cannot write protected runtime material")
	}
	return nil
}

func commitSelection(ctx context.Context, s settings, candidate staged) error {
	if candidate.before.Current == candidate.release {
		return nil
	}
	base, id, err := openDeployment(ctx, s)
	if err != nil {
		return err
	}
	defer base.Close()
	original, err := base.Stat()
	if err != nil {
		return errors.New("cannot identify private deployment directory")
	}
	current, err := readSelection(base, id)
	if err != nil || current != candidate.before || ctx.Err() != nil {
		return errors.New("persistent selection changed before commit")
	}
	// Anchor temp creation and rename to the validated directory descriptor,
	// even if the mount is detached while the transaction is in progress.
	return writeSelection(ctx, base, selection{candidate.release, current.Current}, func() error {
		return recheckDeployment(ctx, s, original, id, openDeployment)
	})
}

func writeSelection(ctx context.Context, base *os.File, value selection, recheck func() error) error {
	var suffix [16]byte
	if _, err := rand.Read(suffix[:]); err != nil {
		return errors.New("cannot prepare selection transaction")
	}
	name := ".selection-" + hex.EncodeToString(suffix[:])
	dir := int(base.Fd())
	fd, err := syscall.Openat(dir, name, syscall.O_WRONLY|syscall.O_CREAT|syscall.O_EXCL|syscall.O_CLOEXEC, 0600)
	if err != nil {
		return errors.New("cannot create selection transaction")
	}
	defer syscall.Unlinkat(dir, name)
	file := os.NewFile(uintptr(fd), name)
	writeErr := json.NewEncoder(file).Encode(value)
	syncErr := file.Sync()
	closeErr := file.Close()
	if errors.Join(writeErr, syncErr, closeErr) != nil || ctx.Err() != nil {
		return errors.New("cannot publish selection transaction")
	}
	if err := recheck(); err != nil {
		return err
	}
	if ctx.Err() != nil || syscall.Renameat(dir, name, dir, "selection.json") != nil {
		return errors.New("cannot publish selection transaction")
	}
	// After rename the new selection is visible. A failed directory sync
	// means durability is uncertain, so keep serving the selected release.
	if base.Sync() != nil {
		return errSelectionSync
	}
	return nil
}
