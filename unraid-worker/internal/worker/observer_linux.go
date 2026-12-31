//go:build linux

package worker

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"time"
)

const maxCommandOutput = 1 << 20

func systemObserver(config observerConfig) (Observer, error) {
	return LinuxObserver{config: config, read: readSystemCommand, stat: readFilesystem}, nil
}

type commandOutput struct {
	buffer   bytes.Buffer
	cancel   context.CancelFunc
	exceeded bool
}

func (output *commandOutput) Write(data []byte) (int, error) {
	if len(data) > maxCommandOutput-output.buffer.Len() {
		output.exceeded = true
		output.cancel()
		return 0, errors.New("observation command output exceeds limit")
	}
	return output.buffer.Write(data)
}

func readSystemCommand(ctx context.Context, operation readOperation) ([]byte, error) {
	var paths, args []string
	switch operation {
	case readArray:
		paths = []string{"/usr/local/sbin/mdcmd", "/usr/sbin/mdcmd", "/sbin/mdcmd"}
		args = []string{"status"}
	case readMounts:
		paths = []string{"/usr/bin/findmnt", "/bin/findmnt"}
		args = []string{"--kernel", "--list", "--json", "--output", "ID,TARGET,FSTYPE,UUID"}
	default:
		return nil, errors.New("unsupported observation command")
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	for _, path := range paths {
		output := &commandOutput{cancel: cancel}
		command := exec.CommandContext(ctx, path, args...)
		command.Env = []string{"LC_ALL=C", "PATH=/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin", "BLKID_FILE=/dev/null"}
		command.Stdout = output
		command.WaitDelay = 250 * time.Millisecond
		err := command.Run()
		if output.exceeded {
			return nil, errors.New("observation command output exceeds limit")
		}
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			return nil, err
		}
		return output.buffer.Bytes(), nil
	}
	return nil, errors.New("observation command unavailable")
}

func readFilesystem(mount mountEntry) (uint64, uint64, bool, error) {
	fd, err := syscall.Open(mount.Target, syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0)
	if err != nil {
		return 0, 0, false, err
	}
	defer syscall.Close(fd)

	// Verify the mount of the open directory before asking for its capacity.
	// A detached or replaced mount must never cause a stat of rootfs.
	info, err := os.ReadFile(fmt.Sprintf("/proc/self/fdinfo/%d", fd))
	if err != nil {
		return 0, 0, false, err
	}
	var id string
	for _, line := range strings.Split(string(info), "\n") {
		if value, ok := strings.CutPrefix(line, "mnt_id:"); ok {
			id = strings.TrimSpace(value)
			break
		}
	}
	if id != mount.ID.String() {
		return 0, 0, false, errMountChanged
	}
	var stat syscall.Statfs_t
	if err := syscall.Fstatfs(fd, &stat); err != nil {
		return 0, 0, false, err
	}
	magic := map[string]uint32{"xfs": 0x58465342, "btrfs": 0x9123683e, "f2fs": 0xf2f52010}
	if uint32(stat.Type) != magic[mount.Filesystem] {
		return 0, 0, false, errMountChanged
	}
	// ST_RDONLY is bit 0 of the Linux statfs flags.
	total, free, err := capacityBytes(stat.Blocks, stat.Bavail, uint64(stat.Frsize))
	return total, free, stat.Flags&1 != 0, err
}
