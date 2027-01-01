package worker

import (
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type observeFunc func(context.Context) ObservationReport

func (observe observeFunc) Observe(ctx context.Context) ObservationReport { return observe(ctx) }

func fixtureStore(t *testing.T) snapshotStore {
	t.Helper()
	path := t.TempDir()
	if err := os.Chmod(path, 0750); err != nil {
		t.Fatal(err)
	}
	return snapshotStore{path: path, uid: os.Geteuid(), gid: os.Getegid()}
}

func healthyRecord(now time.Time) snapshotRecord {
	return snapshotRecord{Version: snapshotVersion, StartedAt: now, State: "ready",
		Targets: mockStatus(now), Diagnostics: []Diagnostic{}}
}

func TestObservationSnapshotLifecycle(t *testing.T) {
	entered := make(chan int, 8)
	replies := make(chan ObservationReport)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var calls atomic.Int32
	store := fixtureStore(t)
	service := &ObservationService{store: store, maxAge: time.Minute}
	observer := observeFunc(func(ctx context.Context) ObservationReport {
		entered <- int(calls.Add(1))
		select {
		case report := <-replies:
			return report
		case <-ctx.Done():
			return ObservationReport{}
		}
	})
	if _, code := store.current(time.Now(), time.Minute); code != "observation_pending" {
		t.Fatalf("absent snapshot yielded %q", code)
	}
	done := make(chan error, 1)
	go func() { done <- collect(ctx, store, observer, 5*time.Millisecond) }()
	await := func(expected int) {
		t.Helper()
		select {
		case got := <-entered:
			if got != expected {
				t.Fatalf("collection %d, expected %d", got, expected)
			}
		case <-time.After(time.Second):
			t.Fatal("collector did not enter")
		}
	}
	await(1)

	// Concurrent HTTP polls cannot start any collection while the first is blocked.
	var clients sync.WaitGroup
	for range 25 {
		clients.Add(1)
		go func() {
			defer clients.Done()
			res := httptest.NewRecorder()
			service.handle(res, httptest.NewRequest("GET", "/v1/storage/status", nil))
			if res.Code != 503 || !strings.Contains(res.Body.String(), "observation_pending") {
				t.Errorf("initial response: %d %s", res.Code, res.Body)
			}
		}()
	}
	clients.Wait()
	if calls.Load() != 1 {
		t.Fatalf("parallel observations: %d", calls.Load())
	}
	replies <- MockObserver{}.Observe(ctx)
	await(2)

	report, code := store.current(time.Now(), time.Minute)
	if code != "" || len(report.Targets) != 3 {
		t.Fatalf("fresh snapshot unavailable during refresh: %s %+v", code, report)
	}
	if _, code := store.current(time.Now().Add(2*time.Minute), time.Minute); code != "observation_stale" {
		t.Errorf("expired snapshot yielded %q", code)
	}

	failed := MockObserver{}.Observe(ctx)
	failed.Diagnostics = []Diagnostic{{StorageID: "array", Code: "array_status_timeout"}}
	replies <- failed
	await(3)
	report, code = store.current(time.Now(), time.Minute)
	if code != "observation_failed" || len(report.Targets) != 0 {
		t.Errorf("failure served old data: %s %+v", code, report)
	}
	if record, err := store.read(); err != nil || record.Failure != "array_status_timeout" {
		t.Fatalf("missing failure reason: %+v %v", record, err)
	}
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(time.Second):
		t.Fatal("collector did not exit")
	}
}

func TestObservationTLSAllowsOnlyConfiguredTrustedLeaves(t *testing.T) {
	config := makeTestTLS(t)
	rotated := config.clientCA.issue(t, 20, x509.ExtKeyUsageClientAuth)
	deniedLeaf := config.clientCA.issue(t, 21, x509.ExtKeyUsageClientAuth)
	other := createCA(t, 22).issue(t, 23, x509.ExtKeyUsageClientAuth)
	digest := func(cert tls.Certificate) string {
		sum := sha256.Sum256(cert.Certificate[0])
		return hex.EncodeToString(sum[:])
	}
	allowed, err := parseFingerprints([]string{digest(config.client), digest(rotated), digest(other)})
	if err != nil {
		t.Fatal(err)
	}

	listener, err := net.Listen("tcp", "localhost:0")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	store := fixtureStore(t)
	if err := store.publish(healthyRecord(time.Now().UTC().Truncate(time.Second))); err != nil {
		t.Fatal(err)
	}
	service := &ObservationService{store: store, maxAge: time.Minute, allowed: allowed}
	done := make(chan error, 1)
	go func() { done <- service.Serve(ctx, listener, config.server, config.clientCA.pool()) }()

	url := "https://" + listener.Addr().String() + "/v1/storage/status"
	for _, cert := range []tls.Certificate{config.client, rotated} {
		client := config.httpClient(t, []tls.Certificate{cert}, "localhost", config.serverCA.pool())
		status, _, body := readResponse(t, client, "GET", url, nil)
		if status != 200 || body.Mode != observationMode || len(body.Targets) != 3 {
			t.Fatalf("authorized observation health: %d %+v", status, body)
		}
	}
	for _, cert := range []tls.Certificate{deniedLeaf, other} {
		client := config.httpClient(t, nil, "localhost", config.serverCA.pool())
		client.Transport.(*http.Transport).TLSClientConfig.GetClientCertificate =
			func(*tls.CertificateRequestInfo) (*tls.Certificate, error) { return &cert, nil }
		res, err := client.Get(url)
		if err == nil {
			res.Body.Close()
			t.Fatal("unauthorized leaf reached HTTPS")
		}
	}
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("HTTPS shutdown did not complete")
	}

}

func TestSnapshotProtocolModeIsolation(t *testing.T) {
	request := httptest.NewRequest("GET", "/v1/storage/status", nil)
	test := func(service func(), recorder *httptest.ResponseRecorder, expected string, hasDiagnostics bool) {
		t.Helper()
		service()
		var payload map[string]json.RawMessage
		if err := json.NewDecoder(recorder.Body).Decode(&payload); err != nil {
			t.Fatal(err)
		}
		_, found := payload["diagnostics"]
		if recorder.Code != 200 || string(payload["mode"]) != expected || found != hasDiagnostics {
			t.Fatalf("unexpected payload: %d %v", recorder.Code, payload)
		}
	}
	simulation := httptest.NewRecorder()
	test(func() { handle(simulation, request) }, simulation, `"simulation"`, false)
	observation := httptest.NewRecorder()
	store := fixtureStore(t)
	if err := store.publish(healthyRecord(time.Now().UTC().Truncate(time.Second))); err != nil {
		t.Fatal(err)
	}
	service := &ObservationService{store: store, maxAge: time.Minute}
	test(func() { service.handle(observation, request) }, observation, `"observation"`, true)
}

func TestObservationAuthorizationConfiguration(t *testing.T) {
	for _, values := range [][]string{nil, {"ac"}, {strings.Repeat("z", 64)}, {strings.Repeat("a", 64), strings.Repeat("A", 64)}} {
		if _, err := parseFingerprints(values); err == nil {
			t.Errorf("accepted invalid fingerprint configuration %v", values)
		}
	}
}

func TestAtomicSnapshotPublication(t *testing.T) {
	store := fixtureStore(t)
	now := time.Now().UTC().Truncate(time.Second)
	publish := func(generation uint64) {
		t.Helper()
		record := healthyRecord(now)
		for i := range record.Targets {
			record.Targets[i].TotalBytes = pointer(generation)
			record.Targets[i].FreeBytes = pointer(uint64(0))
		}
		if err := store.publish(record); err != nil {
			t.Fatal(err)
		}
	}
	publish(0)
	var readers sync.WaitGroup
	for range 4 {
		readers.Add(1)
		go func() {
			defer readers.Done()
			for range 100 {
				report, code := store.current(now, time.Minute)
				if code != "" || len(report.Targets) != 3 {
					t.Errorf("reader got incomplete snapshot: %s", code)
					return
				}
				if *report.Targets[0].TotalBytes != *report.Targets[1].TotalBytes {
					t.Error("reader mixed different snapshots")
					return
				}
			}
		}()
	}
	for generation := uint64(1); generation <= 100; generation++ {
		publish(generation)
	}
	readers.Wait()
}

func TestSnapshotRejectsUntrustedFileAndDirectory(t *testing.T) {
	store := fixtureStore(t)
	now := time.Now().UTC().Truncate(time.Second)
	path := filepath.Join(store.path, snapshotName)
	reject := func() {
		t.Helper()
		if _, code := store.current(now, time.Minute); code != "observation_invalid" {
			t.Fatalf("unsafe snapshot yielded %q", code)
		}
	}
	write := func() {
		t.Helper()
		if err := store.publish(healthyRecord(now)); err != nil {
			t.Fatal(err)
		}
	}
	write()
	if err := os.Chmod(path, 0660); err != nil {
		t.Fatal(err)
	}
	reject()
	write()
	if err := os.Link(path, filepath.Join(store.path, "alias")); err != nil {
		t.Fatal(err)
	}
	reject()
	write()
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("alias", path); err != nil {
		t.Fatal(err)
	}
	reject()
	write()
	if err := os.WriteFile(path, []byte(`{"snapshot_version":99}`), 0640); err != nil {
		t.Fatal(err)
	}
	reject()
	write()
	if err := os.Truncate(path, maxSnapshotBytes+1); err != nil {
		t.Fatal(err)
	}
	reject()
	write()
	wrongOwner := store
	wrongOwner.uid++
	if _, code := wrongOwner.current(now, time.Minute); code != "observation_invalid" {
		t.Fatalf("wrong owner yielded %q", code)
	}
	if err := os.Chmod(store.path, 0770); err != nil {
		t.Fatal(err)
	}
	reject()
}

func TestBlockedCollectorHoldsLockAndCannotRefreshHTTPS(t *testing.T) {
	store := fixtureStore(t)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	entered, unblock := make(chan struct{}), make(chan struct{})
	defer func() {
		if unblock != nil {
			close(unblock)
		}
	}()
	done := make(chan error, 1)
	go func(ch <-chan struct{}) {
		done <- collect(ctx, store, observeFunc(func(context.Context) ObservationReport {
			close(entered)
			<-ch
			return ObservationReport{}
		}), time.Minute)
	}(unblock)
	select {
	case <-entered:
	case <-time.After(time.Second):
		t.Fatal("collector did not start")
	}
	if err := collect(ctx, store, observeFunc(func(context.Context) ObservationReport {
		t.Fatal("second collector ran while first was blocked")
		return ObservationReport{}
	}), time.Second); err == nil {
		t.Fatal("second collector acquired lock")
	}
	if _, code := store.current(time.Now().Add(2*time.Minute), time.Minute); code != "observation_stale" {
		t.Fatalf("blocked collector snapshot yielded %q", code)
	}
	cancel()
	close(unblock)
	unblock = nil
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(time.Second):
		t.Fatal("collector did not shut down after releasing simulated syscall")
	}
}
