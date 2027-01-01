package worker

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"
)

const observationMode = "observation"
const snapshotName = "snapshot.json"
const maxSnapshotBytes = 64 << 10
const snapshotVersion = 1

var observationTag = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,128}$`)

type snapshotRecord struct {
	Version     int             `json:"snapshot_version"`
	StartedAt   time.Time       `json:"started_at"`
	State       string          `json:"state"`
	Failure     string          `json:"failure,omitempty"`
	Targets     []StorageStatus `json:"targets"`
	Diagnostics []Diagnostic    `json:"diagnostics"`
}

type snapshotStore struct {
	path     string
	uid, gid int
}

func runtimeSnapshotStore(path string, gid int, collector bool) (snapshotStore, error) {
	if filepath.Dir(path) != "/run" || filepath.Clean(path) != path || gid <= 0 {
		return snapshotStore{}, errors.New("use a direct /run subdirectory and a dedicated positive snapshot GID")
	}
	if (os.Geteuid() == 0) != collector {
		return snapshotStore{}, errors.New("collector requires root; observation HTTPS requires a non-root account")
	}
	parent, err := os.Lstat("/run")
	if err != nil || !parent.IsDir() || owner(parent).Uid != 0 || parent.Mode().Perm()&0022 != 0 {
		return snapshotStore{}, errors.New("unsafe /run directory")
	}
	store := snapshotStore{path: path, uid: 0, gid: gid}
	if collector {
		return store, store.checkDirectory()
	}
	// A missing or unsafe snapshot directory is reported as unavailable by HTTP.
	return store, nil
}

func owner(info os.FileInfo) *syscall.Stat_t {
	return info.Sys().(*syscall.Stat_t)
}

func (store snapshotStore) checkDirectory() error {
	info, err := os.Lstat(store.path)
	if err != nil {
		return err
	}
	if !info.IsDir() || info.Mode() != os.ModeDir|0750 ||
		int(owner(info).Uid) != store.uid || int(owner(info).Gid) != store.gid {
		return errors.New("unsafe snapshot directory")
	}
	return nil
}

func (store snapshotStore) publish(record snapshotRecord) error {
	if err := store.checkDirectory(); err != nil {
		return err
	}
	data, err := json.Marshal(record)
	if err != nil || len(data) > maxSnapshotBytes {
		return errors.New("cannot encode bounded observation snapshot")
	}
	temp, err := os.CreateTemp(store.path, ".snapshot-")
	if err != nil {
		return err
	}
	defer os.Remove(temp.Name())
	defer temp.Close()
	if err := temp.Chown(store.uid, store.gid); err != nil {
		return err
	}
	if _, err := temp.Write(data); err != nil {
		return err
	}
	if err := temp.Chmod(0640); err != nil {
		return err
	}
	if err := temp.Close(); err != nil {
		return err
	}
	return os.Rename(temp.Name(), filepath.Join(store.path, snapshotName))
}

func decodeBounded(input io.Reader, limit int64, value any) error {
	raw, err := io.ReadAll(io.LimitReader(input, limit+1))
	if err != nil || int64(len(raw)) > limit {
		return errors.New("unreadable or oversized JSON")
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(value); err != nil || decoder.Decode(new(any)) != io.EOF {
		return errors.New("invalid JSON document")
	}
	return nil
}

func (store snapshotStore) read() (snapshotRecord, error) {
	var record snapshotRecord
	if err := store.checkDirectory(); err != nil {
		return record, err
	}
	file, err := os.OpenFile(filepath.Join(store.path, snapshotName),
		os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return record, err
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil {
		return record, err
	}
	// An atomically replaced file can have zero links by the time fstat runs.
	if info.Mode() != 0640 || int(owner(info).Uid) != store.uid ||
		int(owner(info).Gid) != store.gid || owner(info).Nlink > 1 ||
		info.Size() <= 0 || info.Size() > maxSnapshotBytes {
		return record, errors.New("unsafe snapshot file")
	}
	if err := decodeBounded(file, maxSnapshotBytes, &record); err != nil || !record.valid() {
		return record, errors.New("invalid observation snapshot")
	}
	return record, nil
}

func (record snapshotRecord) valid() bool {
	if record.Version != snapshotVersion || record.StartedAt.IsZero() || record.StartedAt.Year() < 1 || record.StartedAt.Nanosecond() != 0 ||
		record.Targets == nil || len(record.Targets) > 32 || record.Diagnostics == nil ||
		len(record.Diagnostics) > 128 {
		return false
	}
	switch record.State {
	case "pending":
		return record.Failure == "" && len(record.Targets) == 0 && len(record.Diagnostics) == 0
	case "failed":
		return storageID.MatchString(record.Failure) && len(record.Targets) == 0 && len(record.Diagnostics) == 0
	case "ready":
		if record.Failure != "" || len(record.Targets) == 0 {
			return false
		}
	default:
		return false
	}
	seen := make(map[string]bool)
	for _, target := range record.Targets {
		if !storageID.MatchString(target.StorageID) || seen[target.StorageID] ||
			target.ObservedAt.Location() != time.UTC || !target.ObservedAt.Equal(record.StartedAt) ||
			(target.MountIdentity != nil && !observationTag.MatchString(*target.MountIdentity)) ||
			(target.TotalBytes != nil && *target.TotalBytes > maxBytes) ||
			(target.FreeBytes != nil && (*target.FreeBytes > maxBytes ||
				(target.TotalBytes != nil && *target.FreeBytes > *target.TotalBytes))) {
			return false
		}
		seen[target.StorageID] = true
	}
	for _, diagnostic := range record.Diagnostics {
		if !seen[diagnostic.StorageID] || !storageID.MatchString(diagnostic.Code) {
			return false
		}
	}
	return true
}

func (store snapshotStore) current(now time.Time, maxAge time.Duration) (ObservationReport, string) {
	record, err := store.read()
	switch {
	case errors.Is(err, os.ErrNotExist):
		return ObservationReport{}, "observation_pending"
	case err != nil:
		return ObservationReport{}, "observation_invalid"
	case now.Before(record.StartedAt) || now.Sub(record.StartedAt) > maxAge:
		return ObservationReport{}, "observation_stale"
	case record.State != "ready":
		return ObservationReport{}, "observation_" + record.State
	default:
		return ObservationReport{Targets: record.Targets, Diagnostics: record.Diagnostics}, ""
	}
}

// FreshSnapshotSince requires a valid observation from the current collector run.
// The collector publishes pending before signaling startup and records seconds.
func FreshSnapshotSince(path string, gid int, now time.Time, maxAge time.Duration, started time.Time) bool {
	store := snapshotStore{path: path, uid: 0, gid: gid}
	report, unavailable := store.current(now, maxAge)
	return unavailable == "" && !report.Targets[0].ObservedAt.Before(started.Truncate(time.Second))
}

// SnapshotHealth summarizes the same protected snapshot consumed by HTTPS.
func SnapshotHealth(path string, gid int, now time.Time, maxAge time.Duration) (string, bool) {
	store := snapshotStore{path: path, uid: 0, gid: gid}
	report, unavailable := store.current(now, maxAge)
	if unavailable != "" {
		return unavailable, false
	}
	for _, target := range report.Targets {
		if target.Online == nil || !*target.Online || target.Mounted == nil || !*target.Mounted ||
			target.ReadOnly == nil || *target.ReadOnly || target.Maintenance == nil || *target.Maintenance ||
			target.MountIdentity == nil || target.TotalBytes == nil || target.FreeBytes == nil {
			return "fresh", false
		}
	}
	return "fresh", len(report.Targets) > 0 && len(report.Diagnostics) == 0
}

func observationFailure(report ObservationReport) string {
	if len(report.Targets) == 0 {
		return "observation_unavailable"
	}
	for _, diagnostic := range report.Diagnostics {
		code := diagnostic.Code
		if strings.HasSuffix(code, "_timeout") || strings.HasSuffix(code, "_failed") ||
			code == "mount_inventory_invalid" || code == "array_status_invalid" {
			return code
		}
	}
	return ""
}
