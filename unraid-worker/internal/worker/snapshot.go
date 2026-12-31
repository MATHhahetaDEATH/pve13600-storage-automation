package worker

import (
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"errors"
	"io"
	"net"
	"net/http"
	"strings"
	"sync"
	"time"
)

const observationMode = "observation"

type fingerprints map[[sha256.Size]byte]struct{}

func parseFingerprints(values []string) (fingerprints, error) {
	if len(values) == 0 || len(values) > 32 {
		return nil, errors.New("observation HTTPS requires 1 to 32 client leaf SHA-256 fingerprints")
	}
	result := make(fingerprints, len(values))
	for _, value := range values {
		raw, err := hex.DecodeString(value)
		if err != nil || len(raw) != sha256.Size {
			return nil, errors.New("client leaf fingerprint must contain 64 hexadecimal characters")
		}
		digest := [sha256.Size]byte(raw)
		if _, exists := result[digest]; exists {
			return nil, errors.New("duplicate client leaf fingerprint")
		}
		result[digest] = struct{}{}
	}
	return result, nil
}

func (allowed fingerprints) verify(connection tls.ConnectionState) error {
	if len(connection.VerifiedChains) > 0 && len(connection.PeerCertificates) > 0 {
		if _, ok := allowed[sha256.Sum256(connection.PeerCertificates[0].Raw)]; ok {
			return nil
		}
	}
	return errors.New("client certificate is not authorized for observation")
}

// ObservationService serves immutable snapshots of completed observations.
// Only its collector accesses the Observer.
type ObservationService struct {
	observer        Observer
	allowed         fingerprints
	refresh, maxAge time.Duration

	mu      sync.RWMutex
	report  ObservationReport
	started time.Time
	failed  bool
}

func NewObservationService(input io.Reader, refresh, maxAge time.Duration) (*ObservationService, error) {
	if refresh <= 0 || maxAge < refresh {
		return nil, errors.New("observation refresh must be positive and no larger than max observation age")
	}
	config, err := readObserverConfig(input)
	if err != nil {
		return nil, err
	}
	if len(config.Targets) == 0 {
		return nil, errors.New("observation HTTPS requires at least one configured target")
	}
	allowed, err := parseFingerprints(config.AllowedClientFingerprints)
	if err != nil {
		return nil, err
	}
	observer, err := systemObserver(config)
	if err != nil {
		return nil, err
	}
	return &ObservationService{observer: observer, allowed: allowed, refresh: refresh, maxAge: maxAge}, nil
}

func (service *ObservationService) Serve(ctx context.Context, listener net.Listener, certificate tls.Certificate,
	clientCAs *x509.CertPool) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	go service.collect(ctx)
	// HTTP shutdown never waits on a filesystem syscall in the collector.
	return serveHTTPS(ctx, listener, certificate, clientCAs, service.handle, service.allowed.verify)
}

func (service *ObservationService) collect(ctx context.Context) {
	for ctx.Err() == nil {
		started := time.Now()
		report := service.observer.Observe(ctx)
		if ctx.Err() != nil {
			return
		}
		service.mu.Lock()
		service.report = report
		service.started = started
		service.failed = observationFailed(report)
		service.mu.Unlock()

		// Wait after each completed collection. In particular no timeout or
		// queued tick will spawn replacement work while Observe is blocked.
		timer := time.NewTimer(service.refresh)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
	}
}

func observationFailed(report ObservationReport) bool {
	if len(report.Targets) == 0 {
		return true
	}
	for _, diagnostic := range report.Diagnostics {
		code := diagnostic.Code
		if strings.HasSuffix(code, "_timeout") || strings.HasSuffix(code, "_failed") ||
			code == "mount_inventory_invalid" || code == "array_status_invalid" {
			return true
		}
	}
	return false
}

func (service *ObservationService) snapshot(now time.Time) (ObservationReport, string) {
	service.mu.RLock()
	defer service.mu.RUnlock()
	switch {
	case service.started.IsZero():
		return ObservationReport{}, "observation_pending"
	case service.failed:
		return ObservationReport{}, "observation_failed"
	case now.Before(service.started) || now.Sub(service.started) > service.maxAge:
		return ObservationReport{}, "observation_stale"
	default:
		return service.report, ""
	}
}

func (service *ObservationService) handle(w http.ResponseWriter, r *http.Request) {
	handleRequest(w, r, observationMode, func() (ObservationReport, string) {
		return service.snapshot(time.Now())
	})
}
