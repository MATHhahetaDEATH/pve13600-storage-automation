//go:build linux

package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"github.com/MATHhahetaDEATH/pve13600-storage-automation/unraid-worker/internal/worker"
)

const pollInterval = 100 * time.Millisecond
const candidateHealthLimit = 75 * time.Second
const snapshotMaxAge = 120 * time.Second

type stageResult struct {
	version staged
	err     error
}

type supervisor struct {
	path             string
	snapshot         string
	settings         settings
	lease            *os.File
	parent           *os.File
	applied          uint64
	intent           request
	phase, result    string
	active, old      staged
	collector, https serviceProcess
	staging          chan stageResult
	committing       chan error
	cancel           context.CancelFunc
	transaction      request
	previous         status
	readyAt          time.Time
	healthDeadline   time.Time
	stopSince        time.Time
	spawnWorker      func(string, settings, bool, *os.File, *os.File) (*process, error)
	commit           func(context.Context, settings, staged) error
}

func serve(path string) error {
	lease, err := acquire(filepath.Join(path, "supervisor.lock"))
	if errors.Is(err, syscall.EWOULDBLOCK) {
		return errors.New("supervisor or an inherited worker lease is already active")
	}
	if err != nil {
		return err
	}
	defer lease.Close()
	daemon, err := acquire(filepath.Join(path, "daemon.lock"))
	if err != nil {
		return err
	}
	defer daemon.Close()
	if err := os.Remove(filepath.Join(path, "status.json")); err != nil && !os.IsNotExist(err) {
		return errors.New("cannot invalidate previous supervisor status")
	}
	parent, heartbeat, err := os.Pipe()
	if err != nil {
		return err
	}
	defer parent.Close()
	defer heartbeat.Close()
	var settings settings
	if readLocal(filepath.Join(path, "settings.json"), &settings) != nil || !settings.valid() {
		return errors.New("missing or invalid bootstrap settings")
	}
	for _, pattern := range []string{".stage-*", "version-*"} {
		paths, err := filepath.Glob(filepath.Join(path, pattern))
		if err != nil {
			return err
		}
		for _, stale := range paths {
			if err := os.RemoveAll(stale); err != nil {
				return errors.New("cannot clean stale runtime version")
			}
		}
	}
	// A daemon that crashed during an upgrade must recover the durable
	// selection, rather than replay an unacknowledged upgrade or rollback.
	recovering := true
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	ticker := time.NewTicker(pollInterval)
	defer ticker.Stop()
	s := supervisor{path: path, snapshot: snapshotDir, settings: settings, lease: lease, parent: parent, phase: "stopped",
		spawnWorker: spawn, commit: commitSelection}
	for {
		intent, err := readRequest(path)
		if err != nil || ctx.Err() != nil {
			intent = s.intent
			if intent.Run {
				intent.Run = false
				intent.Stop++
			}
		}
		if recovering && intent.Run {
			intent.Operation, intent.Release = "start", ""
		}
		recovering = false
		s.tick(time.Now(), intent)
		s.publish()
		if ctx.Err() != nil && s.phase == "stopped" {
			return nil
		}
		<-ticker.C
	}
}

func (s *supervisor) tick(now time.Time, intent request) {
	stopping := !intent.Run || intent.Stop != s.intent.Stop
	s.intent = intent
	if stopping {
		s.beginStop("stopping", "")
	}
	if s.phase == "stopping" || s.phase == "stop_timeout" {
		s.applied = intent.Serial
		if s.stopSince.IsZero() {
			s.stopSince = now
		}
		if !s.drain(now) {
			return
		}
		s.clearVersions()
		s.phase = "stopped"
		s.stopSince = time.Time{}
		if !intent.Run {
			return
		}
		// A stop barrier invalidates an earlier upgrade even if a mount
		// event arrived before the daemon saw the stop request.
		intent.Operation, intent.Release = "start", ""
	}
	if !intent.Run {
		return
	}
	if intent.Serial != s.transaction.Serial && s.staging != nil {
		s.cancel()
	}
	if s.staging != nil {
		select {
		case result := <-s.staging:
			s.staging = nil
			if s.transaction.Serial != intent.Serial {
				removeVersion(result.version)
			} else {
				s.finishStage(result)
			}
		default:
		}
	}
	if s.committing != nil {
		select {
		case err := <-s.committing:
			s.committing = nil
			if err != nil && !errors.Is(err, errSelectionSync) {
				s.beginStop("rollback", "selection_commit_failed")
			} else {
				removeVersion(s.old)
				s.old = staged{}
				s.active.before = selection{Current: s.active.release, Previous: s.active.before.Current}
				s.healthDeadline = time.Time{}
				s.phase = "running"
				if err != nil {
					logWarning(s.path, err.Error())
				}
			}
		default:
		}
	}
	if s.phase == "cutover" || s.phase == "rollback" || s.phase == "exhausted" {
		if !s.stopWorkers(now) {
			if (s.collector.child.overdue(now) || s.https.child.overdue(now)) && !strings.HasSuffix(s.result, "worker_not_reaped") {
				s.result += " worker_not_reaped"
			}
			return
		}
		s.collector, s.https = serviceProcess{}, serviceProcess{}
		s.readyAt = time.Time{}
		s.healthDeadline = time.Time{}
		s.clearSnapshot()
		switch s.phase {
		case "rollback":
			removeVersion(s.active)
			s.active, s.old = s.old, staged{}
			if s.active.path == "" {
				s.phase = "failed"
				return
			}
		case "exhausted":
			s.clearVersions()
			s.phase = "failed"
			return
		}
		s.result = strings.TrimSuffix(s.result, " worker_not_reaped")
		s.phase = "starting"
	}
	if s.staging == nil && s.committing == nil &&
		(s.phase == "stopped" || (intent.Serial != s.applied && (s.phase == "running" || s.phase == "failed" || s.phase == "staging"))) {
		s.startStage(intent)
	}
	if s.active.path != "" && s.phase != "failed" && s.phase != "cutover" && s.phase != "rollback" {
		s.monitor(now)
	}
}

func (s *supervisor) startStage(intent request) {
	s.transaction = intent
	s.applied = intent.Serial
	s.phase, s.result = "staging", ""
	ctx, cancel := context.WithCancel(context.Background())
	s.cancel = cancel
	s.staging = make(chan stageResult, 1)
	go func(result chan<- stageResult, initial bool) {
		if err := ensureAccount(ctx, s.path, s.settings); err != nil {
			result <- stageResult{err: err}
			return
		}
		if err := initSnapshot(s.snapshot, s.settings.GID); err != nil {
			result <- stageResult{err: err}
			return
		}
		if initial {
			s.clearSnapshot()
		}
		version, err := stage(ctx, s.path, s.settings, intent, openDeployment)
		result <- stageResult{version, err}
	}(s.staging, s.active.path == "")
}

func initSnapshot(path string, gid int) error {
	if err := os.Mkdir(path, 0700); err == nil {
		if os.Chown(path, 0, gid) != nil || os.Chmod(path, 0750) != nil {
			return errors.New("cannot initialize managed snapshot permissions")
		}
	} else if !os.IsExist(err) {
		return errors.New("cannot initialize managed snapshot directory")
	}
	info, err := os.Lstat(path)
	if err != nil || info.Mode() != os.ModeDir|0750 || info.Sys().(*syscall.Stat_t).Uid != 0 || int(info.Sys().(*syscall.Stat_t).Gid) != gid {
		return errors.New("unsafe managed snapshot directory")
	}
	return nil
}

func (s *supervisor) finishStage(result stageResult) {
	if result.err != nil {
		s.result = result.err.Error()
		s.phase = "failed"
		if s.active.path != "" {
			s.phase = "starting"
		}
		return
	}
	if s.active.path != "" {
		s.old, s.active = s.active, result.version
		s.phase = "cutover"
		return
	}
	s.active, s.phase = result.version, "starting"
}

func (s *supervisor) monitor(now time.Time) {
	candidate := s.staging == nil && s.committing == nil &&
		(s.old.path != "" || s.active.before.Current != s.active.release)
	if candidate {
		if s.healthDeadline.IsZero() {
			s.healthDeadline = now.Add(candidateHealthLimit)
		}
		if !now.Before(s.healthDeadline) {
			s.beginStop("rollback", "candidate_health_timeout")
			return
		}
	}
	collector := s.keepRunning(now, &s.collector, true)
	https := s.keepRunning(now, &s.https, false)
	if s.collector.failures >= restartLimit || s.https.failures >= restartLimit {
		if s.old.path != "" && s.committing == nil {
			s.beginStop("rollback", "candidate_start_failed_rolled_back")
		} else if s.committing == nil && s.staging == nil {
			if s.result == "candidate_start_failed_rolled_back" || s.result == "selection_commit_failed" {
				s.beginStop("exhausted", "rollback_worker_start_failed")
			} else {
				s.beginStop("exhausted", "worker_restart_limit")
			}
		}
		return
	}
	if s.staging != nil || s.committing != nil {
		return
	}
	if !collector || !https {
		s.readyAt = time.Time{}
		s.phase = "starting"
		return
	}
	if candidate && !worker.FreshSnapshotSince(s.snapshot, s.settings.GID, now, snapshotMaxAge, s.collector.child.started) {
		s.readyAt = time.Time{}
		s.phase = "starting"
		return
	}
	s.result = strings.TrimSpace(strings.TrimSuffix(s.result, "worker_not_reaped"))
	// A short stability window catches immediately exiting candidates.
	if s.readyAt.IsZero() {
		s.readyAt = now
	}
	if now.Sub(s.readyAt) < 500*time.Millisecond || s.phase == "running" {
		return
	}
	if s.result != "" || s.active.before.Current == s.active.release {
		s.phase = "running"
		s.healthDeadline = time.Time{}
		removeVersion(s.old)
		s.old = staged{}
		return
	}
	s.phase = "committing"
	ctx, cancel := context.WithCancel(context.Background())
	s.cancel = cancel
	s.committing = make(chan error, 1)
	go func(result chan<- error, candidate staged) {
		result <- s.commit(ctx, s.settings, candidate)
	}(s.committing, s.active)
}

func (s *supervisor) keepRunning(now time.Time, slot *serviceProcess, collector bool) bool {
	if slot.child != nil {
		if !slot.child.alive() {
			slot.child = nil
			slot.failed(now)
			logWarning(s.path, fmt.Sprintf("collector=%t unexpected exit (%d/%d)", collector, slot.failures, restartLimit))
		} else if !slot.child.stopping.IsZero() {
			slot.child.stop(now)
			if slot.child.overdue(now) && !strings.HasSuffix(s.result, "worker_not_reaped") {
				s.result = strings.TrimSpace(s.result + " worker_not_reaped")
			}
			return false
		} else if ready, failed := slot.child.readiness(now); failed {
			slot.child.stop(now)
			return false
		} else {
			return ready
		}
		if collector {
			s.clearSnapshot()
		}
	}
	if slot.failures >= restartLimit || now.Before(slot.retryAt) {
		return false
	}
	intent, err := readRequest(s.path)
	if err != nil || !intent.Run || intent.Stop != s.intent.Stop {
		return false
	}
	child, err := s.spawnWorker(s.active.path, s.settings, collector, s.lease, s.parent)
	if err != nil {
		slot.failed(now)
		logWarning(s.path, fmt.Sprintf("collector=%t spawn failure (%d/%d)", collector, slot.failures, restartLimit))
		return false
	}
	slot.child = child
	return false
}

func (s *supervisor) beginStop(phase, result string) {
	if s.cancel != nil {
		s.cancel()
	}
	if s.phase != "stop_timeout" || phase != "stopping" {
		s.phase, s.result = phase, result
	}
}

func (s *supervisor) stopWorkers(now time.Time) bool {
	if s.collector.child != nil {
		s.collector.child.stop(now)
	}
	if s.https.child != nil {
		s.https.child.stop(now)
	}
	return !s.collector.child.alive() && !s.https.child.alive()
}

func (s *supervisor) drain(now time.Time) bool {
	stopped := s.stopWorkers(now)
	if s.staging != nil {
		select {
		case result := <-s.staging:
			removeVersion(result.version)
			s.staging = nil
		default:
		}
	}
	if s.committing != nil {
		select {
		case <-s.committing:
			s.committing = nil
		default:
		}
	}
	if !stopped && (s.collector.child.overdue(now) || s.https.child.overdue(now)) {
		s.phase, s.result = "stop_timeout", "worker_not_reaped"
	} else if stopped && (s.staging != nil || s.committing != nil) && now.Sub(s.stopSince) >= 6*time.Second {
		s.phase, s.result = "stop_timeout", "deployment_io_pending"
	}
	return stopped && s.staging == nil && s.committing == nil
}

func removeVersion(version staged) {
	if version.path != "" {
		_ = os.RemoveAll(version.path)
	}
}

func (s *supervisor) clearVersions() {
	removeVersion(s.active)
	removeVersion(s.old)
	s.active, s.old = staged{}, staged{}
	s.collector, s.https = serviceProcess{}, serviceProcess{}
	s.readyAt = time.Time{}
	s.healthDeadline = time.Time{}
	s.clearSnapshot()
}

func (s *supervisor) clearSnapshot() {
	if s.snapshot != "" && checkRootDirectory(s.snapshot, 0022) == nil {
		_ = os.Remove(filepath.Join(s.snapshot, "snapshot.json"))
	}
}

func (s *supervisor) publish() {
	value := status{Serial: s.applied, Phase: s.phase, Result: s.result, Release: s.active.release,
		Collector: s.collector.child.alive(), HTTPS: s.https.child.alive(), Snapshot: "unavailable"}
	value.Listening = value.HTTPS && s.https.child.listens && s.https.child.stopping.IsZero()
	if value.Collector && s.collector.child.stopping.IsZero() && s.phase != "cutover" && s.phase != "rollback" {
		value.Snapshot, value.AllTargetsReady = worker.SnapshotHealth(s.snapshot, s.settings.GID, time.Now(), snapshotMaxAge)
	}
	if value != s.previous && writeLocal(filepath.Join(s.path, "status.json"), value) == nil {
		if value.Result != "" && value.Result != s.previous.Result {
			logWarning(s.path, value.Result)
		}
		s.previous = value
	}
}

func logWarning(path, message string) {
	file, err := os.OpenFile(filepath.Join(path, "supervisor.log"), os.O_WRONLY|os.O_CREATE|os.O_APPEND|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0600)
	if err != nil {
		return
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil || info.Mode() != 0600 || info.Sys().(*syscall.Stat_t).Uid != 0 || info.Sys().(*syscall.Stat_t).Nlink != 1 {
		return
	}
	if info.Size() >= 24<<10 && file.Truncate(0) != nil {
		return
	}
	_, _ = fmt.Fprintln(file, time.Now().UTC().Format(time.RFC3339), message)
}
