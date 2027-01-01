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
	"time"
)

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

// ObservationService only has access to a protected snapshot and TLS authorization.
type ObservationService struct {
	store   snapshotStore
	allowed fingerprints
	maxAge  time.Duration
}

func NewObservationService(input io.Reader, path string, gid int, maxAge time.Duration) (*ObservationService, error) {
	if maxAge <= 0 {
		return nil, errors.New("max observation age must be positive")
	}
	store, err := runtimeSnapshotStore(path, gid, false)
	if err != nil {
		return nil, err
	}
	allowed, err := readAuthorization(input)
	if err != nil {
		return nil, err
	}
	return &ObservationService{store: store, allowed: allowed, maxAge: maxAge}, nil
}

// CheckAuthorization validates the HTTPS authorization configuration offline.
func CheckAuthorization(input io.Reader) error {
	_, err := readAuthorization(input)
	return err
}

func readAuthorization(input io.Reader) (fingerprints, error) {
	var config struct {
		AllowedClientFingerprints []string `json:"allowed_client_fingerprints"`
	}
	if err := decodeBounded(input, maxConfigBytes, &config); err != nil {
		return nil, errors.New("invalid observation TLS configuration")
	}
	return parseFingerprints(config.AllowedClientFingerprints)
}

func (service *ObservationService) Serve(ctx context.Context, listener net.Listener, certificate tls.Certificate,
	clientCAs *x509.CertPool) error {
	return serveHTTPS(ctx, listener, certificate, clientCAs, service.handle, service.allowed.verify)
}

func (service *ObservationService) handle(w http.ResponseWriter, r *http.Request) {
	handleRequest(w, r, observationMode, func() (ObservationReport, string) {
		return service.store.current(time.Now(), service.maxAge)
	})
}
