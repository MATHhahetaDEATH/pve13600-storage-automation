//go:build linux

package main

import (
	"context"
	"io"
	"os"
	"syscall"
	"time"
)

const startupLimit = 4 * time.Second
const restartLimit = 3

type process struct {
	child     *os.Process
	done      chan struct{}
	ready     chan bool
	started   time.Time
	stopping  time.Time
	forced    bool
	listens   bool
	collector bool
}

func spawn(path string, s settings, collector bool, lease, parent *os.File) (*process, error) {
	reader, writer, err := os.Pipe()
	if err != nil {
		return nil, err
	}
	defer writer.Close()
	cmd := workerCommand(context.Background(), path, s, collector, "-managed")
	cmd.ExtraFiles = []*os.File{writer, lease, parent}
	started := time.Now()
	if err := cmd.Start(); err != nil {
		reader.Close()
		return nil, err
	}
	p := &process{child: cmd.Process, done: make(chan struct{}), ready: make(chan bool, 1), started: started, collector: collector}
	go func() {
		defer reader.Close()
		var value [1]byte
		_, err := io.ReadFull(reader, value[:])
		p.ready <- err == nil && value[0] == 1
	}()
	go func() {
		_ = cmd.Wait()
		close(p.done)
	}()
	return p, nil
}

func (p *process) alive() bool {
	if p == nil {
		return false
	}
	select {
	case <-p.done:
		return false
	default:
		return true
	}
}

func (p *process) readiness(now time.Time) (ready, failed bool) {
	if !p.alive() {
		return false, true
	}
	select {
	case ready := <-p.ready:
		p.listens = ready
		return ready, !ready
	default:
		return p.listens, !p.listens && now.Sub(p.started) >= startupLimit
	}
}

func (p *process) stop(now time.Time) {
	if !p.alive() {
		return
	}
	if p.stopping.IsZero() {
		// Use the original exec-owned os.Process handle. Go synchronizes
		// Signal with Wait, including on kernels without pidfd support.
		_ = p.child.Signal(syscall.SIGTERM)
		p.stopping = now
	} else if !p.collector && !p.forced && p.overdue(now) {
		_ = p.child.Kill()
		p.forced = true
	}
}

func (p *process) overdue(now time.Time) bool {
	return p.alive() && !p.stopping.IsZero() && now.Sub(p.stopping) >= 6*time.Second
}

type serviceProcess struct {
	child    *process
	failures int
	retryAt  time.Time
}

func (p *serviceProcess) failed(now time.Time) {
	p.failures++
	p.retryAt = now.Add(time.Second << min(p.failures-1, 2))
}
