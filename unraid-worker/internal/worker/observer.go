package worker

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"time"
)

const maxBytes = 1<<53 - 1

type Observer interface {
	Observe(context.Context) ObservationReport
}

type ObservationReport struct {
	Targets     []StorageStatus
	Diagnostics []Diagnostic
}

type Diagnostic struct {
	StorageID string `json:"storage_id"`
	Code      string `json:"code"`
}

type MockObserver struct{}

func (MockObserver) Observe(context.Context) ObservationReport {
	return ObservationReport{Targets: mockStatus(time.Now())}
}

type readOperation uint8

const (
	readArray readOperation = iota
	readMounts
)

type commandReader func(context.Context, readOperation) ([]byte, error)
type statReader func(mountEntry) (total, free uint64, readOnly bool, err error)

var errMountChanged = errors.New("mount changed before statistics")

// LinuxObserver evaluates kernel/Unraid observations. Its two inputs are
// injected so parsing and safety decisions can be tested on other platforms.
type LinuxObserver struct {
	config observerConfig
	read   commandReader
	stat   statReader
}

type mountEntry struct {
	ID         json.Number `json:"id"`
	Target     string      `json:"target"`
	Filesystem string      `json:"fstype"`
	UUID       string      `json:"uuid"`
}

func mountInventory(data []byte) (map[string][]mountEntry, error) {
	var document struct {
		Filesystems []mountEntry `json:"filesystems"`
	}
	if err := json.Unmarshal(data, &document); err != nil || document.Filesystems == nil {
		return nil, errors.New("invalid mount inventory")
	}
	result := make(map[string][]mountEntry)
	for _, mount := range document.Filesystems {
		id, err := strconv.ParseUint(mount.ID.String(), 10, 64)
		if err != nil || id == 0 || !strings.HasPrefix(mount.Target, "/") || mount.Filesystem == "" {
			return nil, errors.New("incomplete mount inventory")
		}
		result[mount.Target] = append(result[mount.Target], mount)
	}
	return result, nil
}

func parseArray(data []byte) (map[string]string, error) {
	fields := make(map[string]string)
	scanner := bufio.NewScanner(bytes.NewReader(data))
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		key, value, ok := strings.Cut(line, "=")
		if !ok || key == "" {
			return nil, errors.New("invalid array status line")
		}
		if _, duplicate := fields[key]; duplicate {
			return nil, errors.New("duplicate array status field")
		}
		fields[key] = value
	}
	return fields, scanner.Err()
}

func arrayHealth(fields map[string]string, array *arrayConfig) (online, sync *bool, code string) {
	switch fields["mdState"] {
	case "STOPPED":
		return pointer(false), nil, "array_stopped"
	case "STARTED":
	default:
		return nil, nil, "array_state_unknown"
	}
	resync, err := strconv.ParseUint(fields["mdResync"], 10, 64)
	if err != nil {
		return nil, nil, "array_sync_unknown"
	}
	sync = pointer(resync != 0)

	slots := make([]int, 0, len(array.ParitySlots)+len(array.DataDisks))
	for _, slot := range array.ParitySlots {
		slots = append(slots, *slot)
	}
	for _, disk := range array.DataDisks {
		slots = append(slots, *disk.Slot)
	}
	assigned := make(map[string]bool, len(slots))
	for _, slot := range slots {
		suffix := strconv.Itoa(slot)
		assigned[suffix] = true
		name, hasName := fields["rdevName."+suffix]
		status, hasStatus := fields["rdevStatus."+suffix]
		if !hasName || !hasStatus || status == "" {
			return nil, sync, "array_slot_unknown"
		}
		if name == "" || status != "DISK_OK" {
			return pointer(false), sync, "array_disk_unhealthy"
		}
		diskErrors, err := strconv.ParseUint(fields["rdevNumErrors."+suffix], 10, 64)
		if err != nil {
			return nil, sync, "array_disk_errors_unknown"
		}
		if diskErrors != 0 {
			return pointer(false), sync, "array_disk_errors"
		}
	}
	for key, value := range fields {
		suffix, ok := strings.CutPrefix(key, "rdevName.")
		if ok && value != "" && !assigned[suffix] {
			return nil, sync, "unexpected_array_assignment"
		}
		suffix, ok = strings.CutPrefix(key, "rdevStatus.")
		if ok && value == "DISK_OK" && !assigned[suffix] {
			return nil, sync, "unexpected_array_assignment"
		}
	}
	for _, key := range []string{"mdNumMissing", "mdNumWrong"} {
		count, err := strconv.ParseUint(fields[key], 10, 64)
		if err != nil {
			return nil, sync, "array_assignment_unknown"
		}
		if count != 0 {
			return pointer(false), sync, "array_assignment_unhealthy"
		}
	}
	return pointer(true), sync, ""
}

func readFailure(prefix string, err error) string {
	if errors.Is(err, context.DeadlineExceeded) {
		return prefix + "_timeout"
	}
	return prefix + "_failed"
}

func (observer LinuxObserver) Observe(ctx context.Context) ObservationReport {
	report := ObservationReport{Targets: []StorageStatus{}, Diagnostics: []Diagnostic{}}
	if len(observer.config.Targets) == 0 {
		return report
	}
	observedAt := time.Now().UTC().Truncate(time.Second)
	data, err := observer.read(ctx, readMounts)
	mountCode := ""
	var mounts map[string][]mountEntry
	if err != nil {
		mountCode = readFailure("mount_inventory", err)
	} else if mounts, err = mountInventory(data); err != nil {
		mountCode = "mount_inventory_invalid"
	}
	for _, target := range observer.config.Targets {
		status := StorageStatus{StorageID: target.StorageID, ObservedAt: observedAt}
		add := func(code string) {
			report.Diagnostics = append(report.Diagnostics, Diagnostic{target.StorageID, code})
		}
		if target.Maintenance {
			status.Maintenance = pointer(true)
			add("configured_maintenance")
		}
		observer.observeTarget(ctx, &status, target, mounts, mountCode, add)
		report.Targets = append(report.Targets, status)
	}
	return report
}

func (observer LinuxObserver) observeTarget(ctx context.Context, status *StorageStatus, target targetConfig,
	mounts map[string][]mountEntry, mountCode string, add func(string)) {
	var configured []mountConfig
	if target.Array != nil {
		data, err := observer.read(ctx, readArray)
		if err != nil {
			add(readFailure("array_status", err))
			return
		}
		fields, err := parseArray(data)
		if err != nil {
			add("array_status_invalid")
			return
		}
		online, syncing, code := arrayHealth(fields, target.Array)
		if syncing != nil {
			status.Maintenance = pointer(target.Maintenance || *syncing)
			if *syncing {
				add("array_sync")
			}
		}
		if code != "" {
			status.Online = online
			add(code)
			return
		}
		for _, disk := range target.Array.DataDisks {
			configured = append(configured, disk.mountConfig)
		}
	} else {
		status.Maintenance = pointer(target.Maintenance)
		configured = []mountConfig{*target.Mount}
	}
	if mountCode != "" {
		add(mountCode)
		return
	}

	entries := make([]mountEntry, 0, len(configured))
	identities := make([]string, 0, len(configured))
	for _, config := range configured {
		found := mounts[config.MountPoint]
		switch {
		case len(found) == 0:
			status.Mounted, status.Online = pointer(false), pointer(false)
			add("not_mounted")
			return
		case len(found) != 1:
			add("mount_ambiguous")
			return
		}
		entries = append(entries, found[0])
	}
	status.Mounted = pointer(true)
	for i, found := range entries {
		config := configured[i]
		switch {
		case found.Filesystem != config.Filesystem:
			status.Online = pointer(false)
			add("filesystem_type_mismatch")
			return
		case !filesystemUUID.MatchString(found.UUID):
			add("mount_identity_unknown")
			return
		case !strings.EqualFold(found.UUID, config.UUID):
			status.Online = pointer(false)
			add("mount_identity_mismatch")
			return
		}
		identities = append(identities, strings.ToLower(found.UUID))
	}

	var total, free uint64
	var readOnly bool
	for _, mount := range entries {
		if ctx.Err() != nil {
			add(readFailure("filesystem_stat", ctx.Err()))
			return
		}
		size, available, ro, err := observer.stat(mount)
		switch {
		case errors.Is(err, errMountChanged):
			status.Mounted = nil
			add("mount_changed")
			return
		case errors.Is(err, errCapacity):
			add("capacity_invalid")
			return
		case err != nil:
			add(readFailure("filesystem_stat", err))
			return
		case size > maxBytes-total || available > size:
			add("capacity_invalid")
			return
		}
		total, free = total+size, free+available
		readOnly = readOnly || ro
	}
	identity := identities[0]
	if target.Array != nil {
		sort.Strings(identities)
		identity = fmt.Sprintf("array-%x", sha256.Sum256([]byte(strings.Join(identities, ","))))
	}
	status.Mounted, status.Online = pointer(true), pointer(true)
	status.MountIdentity, status.ReadOnly = pointer(identity), pointer(readOnly)
	status.TotalBytes, status.FreeBytes = pointer(total), pointer(free)
}

var errCapacity = errors.New("invalid filesystem capacity")

func capacityBytes(blocks, available, blockSize uint64) (uint64, uint64, error) {
	if blockSize == 0 || blocks > maxBytes/blockSize || available > blocks {
		return 0, 0, errCapacity
	}
	return blocks * blockSize, available * blockSize, nil
}
