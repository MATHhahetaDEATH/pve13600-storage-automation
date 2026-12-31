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
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type observeFunc func(context.Context) ObservationReport

func (observe observeFunc) Observe(ctx context.Context) ObservationReport { return observe(ctx) }

func TestObservationSnapshotLifecycle(t *testing.T) {
	entered := make(chan int, 8)
	replies := make(chan ObservationReport)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var calls atomic.Int32
	service := &ObservationService{
		refresh: 5 * time.Millisecond, maxAge: time.Second,
		observer: observeFunc(func(ctx context.Context) ObservationReport {
			entered <- int(calls.Add(1))
			select {
			case report := <-replies:
				return report
			case <-ctx.Done():
				return ObservationReport{}
			}
		}),
	}
	done := make(chan struct{})
	go func() { service.collect(ctx); close(done) }()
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

	report, code := service.snapshot(time.Now())
	if code != "" || len(report.Targets) != 3 {
		t.Fatalf("fresh snapshot unavailable during refresh: %s %+v", code, report)
	}
	if _, code := service.snapshot(time.Now().Add(2 * time.Second)); code != "observation_stale" {
		t.Errorf("expired snapshot yielded %q", code)
	}

	failed := MockObserver{}.Observe(ctx)
	failed.Diagnostics = []Diagnostic{{StorageID: "array", Code: "array_status_timeout"}}
	replies <- failed
	await(3)
	report, code = service.snapshot(time.Now())
	if code != "observation_failed" || len(report.Targets) != 0 {
		t.Errorf("failure served old data: %s %+v", code, report)
	}
	cancel()
	select {
	case <-done:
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
	started, blocked, released := make(chan struct{}), make(chan struct{}), make(chan struct{})
	defer close(blocked)
	service := &ObservationService{
		refresh: time.Second, maxAge: time.Minute, allowed: allowed,
		observer: observeFunc(func(context.Context) ObservationReport {
			close(started)
			<-blocked // Models an uninterruptible syscall that ignores context.
			close(released)
			return ObservationReport{}
		}),
	}
	done := make(chan error, 1)
	go func() { done <- service.Serve(ctx, listener, config.server, config.clientCA.pool()) }()
	select {
	case <-started:
	case <-time.After(time.Second):
		t.Fatal("collector did not start")
	}
	url := "https://" + listener.Addr().String() + "/v1/health"
	for _, cert := range []tls.Certificate{config.client, rotated} {
		client := config.httpClient(t, []tls.Certificate{cert}, "localhost", config.serverCA.pool())
		status, _, body := readResponse(t, client, "GET", url, nil)
		if status != 200 || body.Mode != observationMode {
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
		t.Fatal("HTTP shutdown waited on blocked filesystem observation")
	}
	select {
	case <-released:
		t.Fatal("blocked sample unexpectedly finished")
	default:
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
	service := &ObservationService{
		started: time.Now(), maxAge: time.Minute, report: MockObserver{}.Observe(request.Context()),
	}
	test(func() { service.handle(observation, request) }, observation, `"observation"`, true)
}

func TestObservationAuthorizationConfiguration(t *testing.T) {
	for _, values := range [][]string{nil, {"ac"}, {strings.Repeat("z", 64)}, {strings.Repeat("a", 64), strings.Repeat("A", 64)}} {
		if _, err := parseFingerprints(values); err == nil {
			t.Errorf("accepted invalid fingerprint configuration %v", values)
		}
	}
}
