package worker

import (
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"syscall"
	"time"
)

// Collect runs in the local publisher process. It never starts HTTPS.
func Collect(ctx context.Context, input io.Reader, path string, gid int, refresh time.Duration) error {
	return CollectReady(ctx, input, path, gid, refresh, nil)
}

// CheckCollectorConfig validates the private configuration without reading storage.
func CheckCollectorConfig(input io.Reader) error {
	_, err := collectorConfig(input)
	return err
}

func collectorConfig(input io.Reader) (observerConfig, error) {
	config, err := readObserverConfig(input)
	if err == nil && (len(config.Targets) == 0 || config.AllowedClientFingerprints != nil) {
		err = errors.New("collector configuration requires targets and must omit TLS authorization")
	}
	return config, err
}

// CollectReady reports process startup after acquiring the lock and publishing pending.
// Observation readiness is determined separately from the published snapshot.
func CollectReady(ctx context.Context, input io.Reader, path string, gid int, refresh time.Duration, ready func()) error {
	store, err := runtimeSnapshotStore(path, gid, true)
	if err != nil {
		return err
	}
	if refresh <= 0 {
		return errors.New("refresh interval must be positive")
	}
	config, err := collectorConfig(input)
	if err != nil {
		return err
	}
	observer, err := systemObserver(config)
	if err != nil {
		return err
	}
	return collectWithReady(ctx, store, observer, refresh, ready)
}

func (store snapshotStore) lockCollector() (*os.File, error) {
	if err := store.checkDirectory(); err != nil {
		return nil, err
	}
	file, err := os.OpenFile(filepath.Join(store.path, "collector.lock"),
		os.O_RDWR|os.O_CREATE|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0600)
	if err != nil {
		return nil, err
	}
	info, err := file.Stat()
	if err != nil || info.Mode() != 0600 || int(owner(info).Uid) != store.uid || owner(info).Nlink != 1 {
		file.Close()
		return nil, errors.New("unsafe collector lock")
	}
	if err := syscall.Flock(int(file.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		file.Close()
		return nil, errors.New("collector lock unavailable")
	}
	return file, nil
}

func collect(ctx context.Context, store snapshotStore, observer Observer, refresh time.Duration) error {
	return collectWithReady(ctx, store, observer, refresh, nil)
}

func collectWithReady(ctx context.Context, store snapshotStore, observer Observer, refresh time.Duration, ready func()) error {
	lock, err := store.lockCollector()
	if err != nil {
		return err
	}
	defer lock.Close()
	publish := func(record snapshotRecord) error {
		if err := store.publish(record); err != nil {
			// On publication failure, invalidate any previous result if possible.
			if store.checkDirectory() == nil {
				_ = os.Remove(filepath.Join(store.path, snapshotName))
			}
			return err
		}
		return nil
	}
	newRecord := func(state string) snapshotRecord {
		return snapshotRecord{Version: snapshotVersion, StartedAt: time.Now().UTC().Truncate(time.Second),
			State: state, Targets: []StorageStatus{}, Diagnostics: []Diagnostic{}}
	}
	if err := publish(newRecord("pending")); err != nil {
		return err
	}
	if ready != nil {
		ready()
	}
	for ctx.Err() == nil {
		record := newRecord("failed")
		report := observer.Observe(ctx)
		if ctx.Err() != nil {
			return nil
		}
		record.Failure = observationFailure(report)
		if record.Failure == "" {
			record.State = "ready"
			record.Targets = append(record.Targets, report.Targets...)
			for i := range record.Targets {
				record.Targets[i].ObservedAt = record.StartedAt
			}
			record.Diagnostics = append(record.Diagnostics, report.Diagnostics...)
			if !record.valid() {
				record.State = "failed"
				record.Failure = "invalid_observation"
				record.Targets, record.Diagnostics = []StorageStatus{}, []Diagnostic{}
			}
		}
		if err := publish(record); err != nil {
			return err
		}
		timer := time.NewTimer(refresh)
		select {
		case <-ctx.Done():
			timer.Stop()
			return nil
		case <-timer.C:
		}
	}
	return nil
}
