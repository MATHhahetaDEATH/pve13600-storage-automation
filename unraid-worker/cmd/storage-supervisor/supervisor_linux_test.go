//go:build linux

package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/MATHhahetaDEATH/pve13600-storage-automation/unraid-worker/internal/worker"
)

func rootFixture(t *testing.T) string {
	t.Helper()
	if os.Geteuid() != 0 || os.Getegid() != 0 {
		t.Skip("root-owned fixture requires disposable Linux root")
	}
	return t.TempDir()
}

func TestDeploymentIdentity(t *testing.T) {
	s := settings{Mount: "/mnt/example", Device: "/dev/example", UUID: "00000000-0000-0000-0000-000000000001"}
	good := mountEntry{"42", s.Mount, "btrfs", s.UUID, s.Device}
	if id, err := selectMount([]mountEntry{good}, s); err != nil || id != 42 {
		t.Fatalf("expected exact mount: %v %v", id, err)
	}
	for _, entries := range [][]mountEntry{nil, {good, good}, {{"42", s.Mount, "btrfs", s.UUID, "/dev/other"}},
		{{"42", s.Mount, "btrfs", "", s.Device}}, {{"42", s.Mount + "-other", "btrfs", s.UUID, s.Device}}} {
		if _, err := selectMount(entries, s); err == nil {
			t.Fatal("accepted missing or invalid mount")
		}
	}
	if enoughSpace(512, 4096) || !enoughSpace(8192, 4096) {
		t.Fatal("incorrect tmpfs capacity bound")
	}
}

func TestPinnedDeploymentUnderWritablePoolRoot(t *testing.T) {
	path := rootFixture(t)
	if err := os.Chown(path, 65534, 100); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(path, 0777); err != nil {
		t.Fatal(err)
	}
	root, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()
	id, err := mountID(root)
	if err != nil {
		t.Fatal(err)
	}
	name := filepath.Join(path, deployDir)
	if err := os.Mkdir(name, 0700); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(name)
	if err != nil {
		t.Fatal(err)
	}
	inode := info.Sys().(*syscall.Stat_t).Ino
	base, err := openPrivateDeployment(root, id, inode)
	if err != nil {
		t.Fatalf("valid deployment under non-root writable pool: %v", err)
	}
	defer base.Close()
	assertRejected := func(pin uint64) {
		t.Helper()
		if opened, err := openPrivateDeployment(root, id, pin); err == nil {
			opened.Close()
			t.Fatal("accepted unpinned or moved deployment directory")
		}
	}
	assertRejected(0)
	assertRejected(inode + 1)
	moved := name + ".moved"
	if err := os.Rename(name, moved); err != nil {
		t.Fatal(err)
	}
	assertRejected(inode)
	if err := os.Symlink(moved, name); err != nil {
		t.Fatal(err)
	}
	assertRejected(inode)
	if err := os.Remove(name); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(name, 0700); err != nil {
		t.Fatal(err)
	}
	assertRejected(inode)
	open := func(context.Context, settings) (*os.File, uint64, error) {
		current, err := openPrivateDeployment(root, id, inode)
		return current, id, err
	}
	recheck := func() error { return recheckDeployment(context.Background(), settings{}, info, id, open) }
	if err := writeSelection(context.Background(), base, selection{Current: "new"}, recheck); err == nil {
		t.Fatal("committed a selection through a moved directory descriptor")
	}
	for _, dir := range []string{name, moved} {
		entries, err := os.ReadDir(dir)
		if err != nil || len(entries) != 0 {
			t.Fatalf("failed selection left files in %s: %v %v", dir, entries, err)
		}
	}
}

func TestMaterialChecks(t *testing.T) {
	path := rootFixture(t)
	for _, name := range []string{"tls", "tls/r1", "out"} {
		if err := os.Mkdir(filepath.Join(path, name), 0700); err != nil {
			t.Fatal(err)
		}
	}
	base, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer base.Close()
	id, err := mountID(base)
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"server.key", "authorization.json", "observer.json"} {
		source := filepath.Join(path, "tls/r1", name)
		output := filepath.Join(path, "out")
		item := material{name, "tls", "r1", 32, 0600, 0640, 12345}
		data := []byte("synthetic")
		sum := sha256.Sum256(data)
		digest := hex.EncodeToString(sum[:])
		if err := os.WriteFile(source, data, 0600); err != nil {
			t.Fatal(err)
		}
		if err := stageMaterial(base, id, output, item, digest); err != nil {
			t.Fatal(err)
		}
		if info, err := os.Stat(filepath.Join(output, name)); err != nil || info.Mode() != 0640 || info.Sys().(*syscall.Stat_t).Gid != item.gid {
			t.Fatalf("incorrect runtime permissions: %v %v", info, err)
		}
		if err := stageMaterial(base, id, output, item, "wrong"); err == nil {
			t.Fatal("accepted incorrect digest")
		}
		if err := os.Chmod(source, 0644); err != nil {
			t.Fatal(err)
		}
		if err := stageMaterial(base, id, output, item, digest); err == nil {
			t.Fatal("accepted unsafe mode")
		}
		if err := os.Rename(source, source+".original"); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(source+".original", source); err != nil {
			t.Fatal(err)
		}
		if err := stageMaterial(base, id, output, item, digest); err == nil {
			t.Fatal("accepted symlink")
		}
	}
	if err := syscall.Mkfifo(filepath.Join(path, "tls/r1/fifo"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := stageMaterial(base, id, path, material{"fifo", "tls", "r1", 32, 0600, 0600, 0}, ""); err == nil {
		t.Fatal("accepted FIFO")
	}
}

func TestStagePublishesOnlyCompleteVersion(t *testing.T) {
	rootFixture(t)
	path, err := os.MkdirTemp("/run", "pvestorage-stage-test-")
	if err != nil {
		t.Skipf("test requires writable tmpfs: %v", err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(path) })
	if err := syscall.Mount("pvestorage-stage-test", path, "tmpfs", syscall.MS_NOSUID|syscall.MS_NODEV, "size=64m,mode=0711"); err != nil {
		t.Skipf("test requires permission to mount a private tmpfs: %v", err)
	}
	t.Cleanup(func() {
		if err := syscall.Unmount(path, 0); err != nil {
			t.Error(err)
		}
	})
	var fs syscall.Statfs_t
	if syscall.Statfs(path, &fs) != nil || fs.Type != 0x01021994 || !enoughSpace(fs.Bavail, fs.Bsize) {
		t.Skip("test requires spare tmpfs space")
	}
	if err := os.Chmod(path, 0711); err != nil {
		t.Fatal(err)
	}
	base := t.TempDir()
	s := settings{UID: 12345, GID: 12346}
	m := manifest{Schema: 1, Binary: "b1", Collector: "c1", TLS: "t1", SHA256: map[string]string{}}
	for _, item := range m.materials(uint32(s.GID)) {
		revision := filepath.Join(base, item.directory, item.revision)
		if err := os.MkdirAll(revision, 0700); err != nil {
			t.Fatal(err)
		}
		data := []byte("synthetic")
		if item.name == "storage-worker" {
			data = []byte("#!/bin/sh\n[ \"$1\" = -check-config ]\n")
		}
		sum := sha256.Sum256(data)
		m.SHA256[item.name] = hex.EncodeToString(sum[:])
		if err := os.WriteFile(filepath.Join(revision, item.name), data, item.sourceMode); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Mkdir(filepath.Join(base, "releases"), 0700); err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(m)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(base, "releases/r1.json"), data, 0600); err != nil {
		t.Fatal(err)
	}
	if err := writeLocal(filepath.Join(base, "selection.json"), selection{Current: "r1"}); err != nil {
		t.Fatal(err)
	}
	open := func(context.Context, settings) (*os.File, uint64, error) {
		file, err := os.Open(base)
		if err != nil {
			return nil, 0, err
		}
		id, err := mountID(file)
		return file, id, err
	}
	intent := request{Operation: "start"}
	version, err := stage(context.Background(), path, s, intent, open)
	if err != nil || version.release != "r1" {
		t.Fatalf("did not publish complete release: %+v %v", version, err)
	}
	if err := os.WriteFile(filepath.Join(base, "tls/t1/server.key"), []byte("changed"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := stage(context.Background(), path, s, intent, open); err == nil {
		t.Fatal("modified key passed stage")
	}
	entries, err := os.ReadDir(path)
	if err != nil || len(entries) != 1 || entries[0].Name() != filepath.Base(version.path) {
		t.Fatalf("partial or replaced runtime materials: %v %v", entries, err)
	}
}

func TestAccountConflicts(t *testing.T) {
	s := settings{UID: 12345, GID: 12346}
	user := accountName + ":x:12345:12346:" + accountMarker + ":/nonexistent:/bin/false"
	group := accountName + ":x:12346:"
	shadow := accountName + ":!:0::::::"
	if exists, err := accountState(s, user, group, shadow); err != nil || !exists {
		t.Fatalf("rejected own account: %t %v", exists, err)
	}
	if exists, err := accountState(s, "", "", ""); err != nil || exists {
		t.Fatalf("incorrect absent state: %t %v", exists, err)
	}
	for _, records := range [][3]string{
		{user, "", shadow}, {"", group, ""}, {"other:x:12345:12345::/:/bin/false", "", ""},
		{"other:x:12344:12346::/:/bin/false", "", ""}, {"", "other:x:12346:", ""},
		{user, group + "\nother:x:12347:" + accountName, shadow}, {user, group, accountName + ":unlocked:"},
	} {
		if _, err := accountState(s, records[0], records[1], records[2]); err == nil {
			t.Fatal("reused conflicting account")
		}
	}
}

func TestColdRuntimeAndConcurrentEvents(t *testing.T) {
	rootFixture(t)
	if err := checkRootDirectory("/run", 0022); err != nil {
		t.Skip("no private /run parent")
	}
	var fs syscall.Statfs_t
	if syscall.Statfs("/run", &fs) != nil || fs.Type != 0x01021994 {
		t.Skip("test requires /run tmpfs")
	}
	parent, err := os.MkdirTemp("/run", "pvestorage-test-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(parent) })
	path := filepath.Join(parent, "runtime")
	if err := os.Mkdir(path, 0711); err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for range 8 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if value, err := submit(path, "mounted", ""); err != nil || value.Serial != 1 || !value.Run {
				t.Errorf("duplicate mount: %+v %v", value, err)
			}
		}()
	}
	wg.Wait()
	lock, err := acquire(filepath.Join(path, "request.lock"))
	if err != nil {
		t.Fatal(err)
	}
	start := time.Now()
	_, err = submit(path, "unmounting", "")
	lock.Close()
	if err == nil || time.Since(start) > time.Second {
		t.Fatal("contended hook did not return promptly")
	}
	for range 2 {
		value, err := submit(path, "unmounting", "")
		if err != nil || value.Serial != 2 || value.Stop != 1 || value.Run {
			t.Fatalf("duplicate stop: %+v %v", value, err)
		}
	}
	if _, err := submit(path, "start", ""); err == nil {
		t.Fatal("start bypassed stop barrier")
	}
	value, err := submit(path, "mounted", "")
	if err != nil || value.Stop != 1 || value.Serial != 3 || !value.Run {
		t.Fatalf("remount lost stop barrier: %+v %v", value, err)
	}
}

func TestProcessSignalAfterReapAndInheritedLease(t *testing.T) {
	path := rootFixture(t)
	lockPath := filepath.Join(path, "instance.lock")
	lease, err := acquire(lockPath)
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command("/bin/sh", "-c", "exec sleep 30")
	cmd.ExtraFiles = []*os.File{lease}
	if err := cmd.Start(); err != nil {
		lease.Close()
		t.Fatal(err)
	}
	defer cmd.Process.Kill()
	lease.Close()
	if duplicate, err := acquire(lockPath); !errors.Is(err, syscall.EWOULDBLOCK) {
		if duplicate != nil {
			duplicate.Close()
		}
		t.Fatalf("original worker lease was not retained: %v", err)
	}
	child := &process{child: cmd.Process, done: make(chan struct{})}
	child.stop(time.Now())
	_ = cmd.Wait()
	close(child.done)
	if err := child.child.Signal(syscall.SIGTERM); !errors.Is(err, os.ErrProcessDone) {
		t.Fatalf("reaped process handle still signalable: %v", err)
	}
	if next, err := acquire(lockPath); err != nil {
		t.Fatal(err)
	} else {
		next.Close()
	}
}

func TestLifecycleUpgradeAndFailedRollback(t *testing.T) {
	path := rootFixture(t)
	snapshot := filepath.Join(path, "snapshot")
	if err := initSnapshot(snapshot, 12346); err != nil {
		t.Fatal(err)
	}
	stagePath := func() string {
		p, err := os.MkdirTemp(path, "version-")
		if err != nil {
			t.Fatal(err)
		}
		return p
	}
	base := staged{path: stagePath(), release: "old", before: selection{Current: "old"}}
	for _, broken := range []bool{true, false} {
		name := "new"
		candidate := staged{path: stagePath(), release: name, before: base.before}
		rolledBack := 0
		commits := make(chan staged, 1)
		intent := request{Serial: 2, Mounted: true, Run: true, Operation: "upgrade", Release: name}
		if err := writeLocal(filepath.Join(path, "request.json"), intent); err != nil {
			t.Fatal(err)
		}
		now := time.Now().UTC().Truncate(time.Second)
		s := supervisor{path: path, snapshot: snapshot, settings: settings{GID: 12346}, phase: "running", active: base, applied: 2, intent: intent,
			commit: func(_ context.Context, _ settings, v staged) error { commits <- v; return nil },
			spawnWorker: func(path string, _ settings, collector bool, _, _ *os.File) (*process, error) {
				if !collector && path == candidate.path && broken {
					return nil, errors.New("synthetic bind failure")
				}
				if path == base.path {
					rolledBack++
				}
				if collector && path == candidate.path {
					writeCandidateSnapshot(t, snapshot, "ready", now)
				}
				p := &process{done: make(chan struct{}), ready: make(chan bool, 1), listens: true, started: now}
				return p, nil
			},
		}
		// Cutover normally signals an owned process. Use completed fake
		// children in the test and simulate reaping upon candidate failure.
		s.finishStage(stageResult{version: candidate})
		for step := 0; step < 12 && s.phase != "running" && s.phase != "committing"; step++ {
			if s.phase == "rollback" && s.collector.child.alive() {
				close(s.collector.child.done)
			}
			s.tick(now.Add(time.Duration(step)*time.Second), intent)
		}
		if broken {
			if s.phase != "running" || s.active.release != "old" || rolledBack != 2 || s.result != "candidate_start_failed_rolled_back" {
				t.Fatalf("failed rollback: %s %s %s (%d)", s.phase, s.active.release, s.result, rolledBack)
			}
			continue
		}
		select {
		case version := <-commits:
			if version.release != "new" {
				t.Fatal("committed wrong release")
			}
		case <-time.After(time.Second):
			t.Fatal("healthy candidate was not committed")
		}
	}
}

func writeCandidateSnapshot(t *testing.T, path, state string, started time.Time) {
	t.Helper()
	targets := []worker.StorageStatus{}
	failure := ""
	switch state {
	case "ready":
		protected, online := true, true
		identity := "synthetic-active"
		capacity := uint64(100)
		targets = append(targets, worker.StorageStatus{StorageID: "active", Online: &online, Mounted: &online,
			ReadOnly: &protected, Maintenance: &protected, MountIdentity: &identity,
			TotalBytes: &capacity, FreeBytes: &capacity, ObservedAt: started})
	case "failed":
		failure = "mount_inventory_failed"
	}
	data, err := json.Marshal(map[string]any{"snapshot_version": 1, "started_at": started,
		"state": state, "failure": failure, "targets": targets, "diagnostics": []worker.Diagnostic{}})
	if err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(path, "snapshot.json")
	if err := os.WriteFile(file, data, 0640); err != nil {
		t.Fatal(err)
	}
	if err := os.Chown(file, 0, 12346); err != nil {
		t.Fatal(err)
	}
}

func TestCandidateHealthGate(t *testing.T) {
	now := time.Now().UTC().Truncate(time.Second)
	for _, test := range []struct {
		name, state string
		observed    time.Time
		listening   bool
	}{
		{"pending", "pending", now, true},
		{"failed", "failed", now, true},
		{"invalid", "invalid", now, true},
		{"stale", "ready", now.Add(-snapshotMaxAge - time.Second), true},
		{"previous_collector", "ready", now.Add(-time.Second), true},
		{"https_not_listening", "ready", now, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			path := rootFixture(t)
			snapshot := filepath.Join(path, "snapshot")
			if err := initSnapshot(snapshot, 12346); err != nil {
				t.Fatal(err)
			}
			writeCandidateSnapshot(t, snapshot, test.state, test.observed)
			intent := request{Serial: 2, Run: true}
			s := supervisor{path: path, snapshot: snapshot, settings: settings{GID: 12346},
				phase: "starting", intent: intent, applied: intent.Serial,
				active:    staged{path: filepath.Join(path, "new"), release: "new", before: selection{Current: "old"}},
				old:       staged{path: filepath.Join(path, "old"), release: "old", before: selection{Current: "old"}},
				collector: serviceProcess{child: &process{done: make(chan struct{}), listens: true, started: now}},
				https:     serviceProcess{child: &process{done: make(chan struct{}), listens: test.listening, started: now}},
			}
			s.tick(now, intent)
			s.tick(now.Add(time.Second), intent)
			if s.committing != nil || s.phase != "starting" {
				t.Fatalf("unhealthy candidate advanced to %s", s.phase)
			}
			s.tick(now.Add(candidateHealthLimit), intent)
			if s.phase != "rollback" || s.result != "candidate_health_timeout" {
				t.Fatalf("health deadline did not trigger rollback: %s %s", s.phase, s.result)
			}
			// Simulate reaping and ensure the same request restores the old version.
			close(s.collector.child.done)
			close(s.https.child.done)
			s.tick(now.Add(candidateHealthLimit+time.Second), intent)
			if s.active.release != "old" || s.phase != "starting" {
				t.Fatalf("did not restore prior runtime release: %s %s", s.active.release, s.phase)
			}
		})
	}
}

func TestSelectionCommitFailureWithoutPriorRuntime(t *testing.T) {
	path := rootFixture(t)
	candidate, err := os.MkdirTemp(path, "version-")
	if err != nil {
		t.Fatal(err)
	}
	intent := request{Serial: 2, Run: true}
	selectionPath := filepath.Join(path, "selection.json")
	want := selection{Current: "old", Previous: "older"}
	if err := writeLocal(selectionPath, want); err != nil {
		t.Fatal(err)
	}
	result := make(chan error, 1)
	result <- errors.New("synthetic selection write failure")
	s := supervisor{path: path, phase: "committing", applied: intent.Serial, intent: intent, committing: result,
		active: staged{path: candidate, release: "new", before: selection{Current: "old"}},
	}
	now := time.Now()
	for step := range 3 {
		s.tick(now.Add(time.Duration(step)*time.Second), intent)
		if s.phase != "failed" || s.result != "selection_commit_failed" || s.active.path != "" || s.staging != nil {
			t.Fatalf("failed commit did not stay terminal: %s %s %q", s.phase, s.result, s.active.path)
		}
	}
	if _, err := os.Stat(candidate); !os.IsNotExist(err) {
		t.Fatalf("failed candidate was not removed: %v", err)
	}
	var persisted selection
	if err := readLocal(selectionPath, &persisted); err != nil || persisted != want {
		t.Fatalf("persistent selection changed: %+v %v", persisted, err)
	}
}

func TestBlockedCollectorNeverReplacedDuringStop(t *testing.T) {
	path := t.TempDir()
	now := time.Now()
	p := &process{done: make(chan struct{}), stopping: now.Add(-7 * time.Second), collector: true}
	intent := request{Serial: 2, Stop: 1, Mounted: false}
	s := supervisor{path: path, phase: "running", collector: serviceProcess{child: p}}
	s.tick(now, intent)
	if s.phase != "stop_timeout" || s.collector.child != p || s.result != "worker_not_reaped" {
		t.Fatalf("blocked collector lost: %s %s", s.phase, s.result)
	}
	s.tick(now.Add(time.Second), intent)
	if s.phase != "stop_timeout" || s.collector.child != p {
		t.Fatal("explicit stop allowed replacement")
	}
	close(p.done)
	s.tick(now.Add(2*time.Second), intent)
	if s.phase != "stopped" || s.collector.child != nil {
		t.Fatal("stop did not finish after collector reaped")
	}
}
