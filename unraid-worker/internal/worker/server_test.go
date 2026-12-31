package worker

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"errors"
	"io"
	"math/big"
	"net"
	"net/http"
	"strings"
	"testing"
	"time"
)

type authority struct {
	cert *x509.Certificate
	key  *ecdsa.PrivateKey
}

func createCA(t *testing.T, serial int64) authority {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	template := x509.Certificate{
		SerialNumber: big.NewInt(serial), Subject: pkix.Name{CommonName: "Worker test authority"},
		NotBefore: time.Now().Add(-time.Minute), NotAfter: time.Now().Add(time.Hour),
		IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign,
	}
	encoded, err := x509.CreateCertificate(rand.Reader, &template, &template, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	cert, err := x509.ParseCertificate(encoded)
	if err != nil {
		t.Fatal(err)
	}
	return authority{cert, key}
}

func (ca authority) pool() *x509.CertPool {
	pool := x509.NewCertPool()
	pool.AddCert(ca.cert)
	return pool
}

func (ca authority) issue(t *testing.T, serial int64, usage x509.ExtKeyUsage) tls.Certificate {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	template := x509.Certificate{
		SerialNumber: big.NewInt(serial), Subject: pkix.Name{CommonName: "Worker test leaf"},
		NotBefore: time.Now().Add(-time.Minute), NotAfter: time.Now().Add(time.Hour),
		KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{usage},
	}
	if usage == x509.ExtKeyUsageServerAuth {
		template.DNSNames = []string{"localhost"}
	}
	encoded, err := x509.CreateCertificate(rand.Reader, &template, ca.cert, &key.PublicKey, ca.key)
	if err != nil {
		t.Fatal(err)
	}
	return tls.Certificate{Certificate: [][]byte{encoded}, PrivateKey: key}
}

type testTLS struct {
	server   tls.Certificate
	client   tls.Certificate
	serverCA authority
	clientCA authority
}

func makeTestTLS(t *testing.T) testTLS {
	serverCA, clientCA := createCA(t, 1), createCA(t, 2)
	return testTLS{
		server:   serverCA.issue(t, 3, x509.ExtKeyUsageServerAuth),
		client:   clientCA.issue(t, 4, x509.ExtKeyUsageClientAuth),
		serverCA: serverCA, clientCA: clientCA,
	}
}

func (config testTLS) httpClient(t *testing.T, certificates []tls.Certificate, serverName string,
	roots *x509.CertPool) *http.Client {
	t.Helper()
	transport := &http.Transport{
		TLSClientConfig: &tls.Config{
			RootCAs: roots, Certificates: certificates, ServerName: serverName,
			MinVersion: tls.VersionTLS13,
		},
	}
	t.Cleanup(transport.CloseIdleConnections)
	return &http.Client{Transport: transport, Timeout: 3 * time.Second}
}

func startWorker(t *testing.T, config testTLS) string {
	t.Helper()
	listener, err := net.Listen("tcp", "localhost:0")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- Serve(ctx, listener, config.server, config.clientCA.pool()) }()
	t.Cleanup(func() {
		cancel()
		select {
		case err := <-done:
			if err != nil {
				t.Error(err)
			}
		case <-time.After(6 * time.Second):
			t.Error("Worker did not exit")
		}
	})
	return "https://" + listener.Addr().String()
}

type testResponse struct {
	response
	Targets []StorageStatus `json:"targets"`
}

func readResponse(t *testing.T, client *http.Client, method, url string, body io.Reader) (int, http.Header, testResponse) {
	t.Helper()
	request, err := http.NewRequest(method, url, body)
	if err != nil {
		t.Fatal(err)
	}
	reply, err := client.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer reply.Body.Close()
	var data testResponse
	if err := json.NewDecoder(reply.Body).Decode(&data); err != nil {
		t.Fatal(err)
	}
	if data.ProtocolVersion != "v1" || reply.Header.Get("Cache-Control") != "no-store" {
		t.Fatalf("unexpected response: %+v", data)
	}
	return reply.StatusCode, reply.Header, data
}

func TestMTLSAndMockStatus(t *testing.T) {
	config := makeTestTLS(t)
	url := startWorker(t, config)
	client := config.httpClient(t, []tls.Certificate{config.client}, "localhost", config.serverCA.pool())
	status, _, data := readResponse(t, client, "GET", url+"/v1/health", nil)
	if status != 200 || data.Status != "ok" || data.Mode != "simulation" {
		t.Fatalf("unexpected health response: %d %+v", status, data)
	}
	status, _, data = readResponse(t, client, "GET", url+"/v1/storage/status", nil)
	if status != 200 || data.Mode != "simulation" || len(data.Targets) != 3 {
		t.Fatalf("unexpected storage response: %d %+v", status, data)
	}
	for i, id := range []string{"array", "cache", "active"} {
		got := data.Targets[i]
		if got.StorageID != id || got.Online == nil || !*got.Online || got.Mounted == nil || !*got.Mounted ||
			got.MountIdentity == nil || *got.MountIdentity != "mock-"+id ||
			got.ReadOnly == nil || *got.ReadOnly != (id == "cache") || got.Maintenance == nil || *got.Maintenance ||
			got.TotalBytes == nil || got.FreeBytes == nil || *got.FreeBytes > *got.TotalBytes ||
			*got.TotalBytes > 1<<53-1 || got.ObservedAt.IsZero() ||
			got.ObservedAt.Location() != time.UTC || got.ObservedAt.Nanosecond() != 0 {
			t.Errorf("unexpected observation: %+v", got)
		}
	}
}

func TestTLSRejectsUnauthorizedPeers(t *testing.T) {
	config := makeTestTLS(t)
	url := startWorker(t, config)
	otherCA := createCA(t, 5)
	untrusted := otherCA.issue(t, 6, x509.ExtKeyUsageClientAuth)
	wrongUsage := config.clientCA.issue(t, 7, x509.ExtKeyUsageServerAuth)
	for _, test := range []struct {
		name, hostname string
		certs          []tls.Certificate
		roots          *x509.CertPool
	}{
		{"missing client certificate", "localhost", nil, config.serverCA.pool()},
		{"untrusted client", "localhost", []tls.Certificate{untrusted}, config.serverCA.pool()},
		{"wrong client usage", "localhost", []tls.Certificate{wrongUsage}, config.serverCA.pool()},
		{"untrusted server", "localhost", []tls.Certificate{config.client}, otherCA.pool()},
		{"wrong server identity", "wrong.invalid", []tls.Certificate{config.client}, config.serverCA.pool()},
	} {
		t.Run(test.name, func(t *testing.T) {
			client := config.httpClient(t, test.certs, test.hostname, test.roots)
			// Force the presented client leaf so the server exercises certificate
			// verification even when the issuer is absent from CertificateRequest.
			if len(test.certs) > 0 {
				client.Transport.(*http.Transport).TLSClientConfig.GetClientCertificate =
					func(*tls.CertificateRequestInfo) (*tls.Certificate, error) { return &test.certs[0], nil }
			}
			reply, err := client.Get(url + "/v1/health")
			if err == nil {
				reply.Body.Close()
				t.Fatal("unauthorized TLS request succeeded")
			}
			if test.name == "wrong server identity" {
				var hostnameError x509.HostnameError
				if !errors.As(err, &hostnameError) {
					t.Fatalf("expected hostname error, got %v", err)
				}
			}
		})
	}
}

func TestRequestBoundaries(t *testing.T) {
	config := makeTestTLS(t)
	url := startWorker(t, config)
	client := config.httpClient(t, []tls.Certificate{config.client}, "localhost", config.serverCA.pool())
	for _, test := range []struct {
		method, path, code string
		body               io.Reader
		status             int
	}{
		{"GET", "/v1/health?x=1", "invalid_request", nil, 400},
		{"GET", "/v1/storage/status", "invalid_request", strings.NewReader("payload"), 400},
		{"GET", "/v1/storage/status", "invalid_request", io.LimitReader(strings.NewReader("body"), 4), 400},
		{"GET", "/v1/%68ealth", "not_found", nil, 404},
		{"GET", "/v2/health", "not_found", nil, 404},
		{"POST", "/v1/storage/status", "method_not_allowed", nil, 405},
		{"DELETE", "/v1/storage/status", "method_not_allowed", nil, 405},
		{"POST", "/v1/storage/migrate", "not_found", nil, 404},
	} {
		status, headers, data := readResponse(t, client, test.method, url+test.path, test.body)
		if status != test.status || data.Error == nil || data.Error.Code != test.code {
			t.Errorf("%s %s: unexpected response %d %+v", test.method, test.path, status, data)
		}
		if status == 405 && headers.Get("Allow") != "GET" {
			t.Errorf("missing Allow header for %s", test.method)
		}
	}
}

func TestGracefulShutdownFinishesInFlightRequest(t *testing.T) {
	config := makeTestTLS(t)
	listener, err := net.Listen("tcp", "localhost:0")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	started, release := make(chan struct{}), make(chan struct{})
	defer func() {
		select {
		case <-release:
		default:
			close(release)
		}
	}()
	server := &http.Server{
		TLSConfig: &tls.Config{
			Certificates: []tls.Certificate{config.server}, MinVersion: tls.VersionTLS13,
			ClientAuth: tls.RequireAndVerifyClientCert, ClientCAs: config.clientCA.pool(),
		},
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			close(started)
			<-release
			handle(w, r)
		}),
	}
	done := make(chan error, 1)
	go func() { done <- serve(ctx, server, listener) }()
	client := config.httpClient(t, []tls.Certificate{config.client}, "localhost", config.serverCA.pool())
	requestDone := make(chan error, 1)
	go func() {
		res, err := client.Get("https://" + listener.Addr().String() + "/v1/health")
		if err == nil {
			_, err = io.Copy(io.Discard, res.Body)
			res.Body.Close()
		}
		requestDone <- err
	}()
	select {
	case <-started:
	case err := <-requestDone:
		t.Fatalf("request failed early: %v", err)
	case <-time.After(3 * time.Second):
		t.Fatal("request did not start")
	}
	cancel()
	deadline := time.Now().Add(time.Second)
	for {
		conn, err := net.DialTimeout("tcp", listener.Addr().String(), 50*time.Millisecond)
		if err != nil {
			break
		}
		conn.Close()
		if time.Now().After(deadline) {
			t.Fatal("listener still accepts connections during shutdown")
		}
		time.Sleep(10 * time.Millisecond)
	}
	select {
	case err := <-done:
		t.Fatalf("shutdown returned before the request completed: %v", err)
	default:
	}
	close(release)
	if err := <-requestDone; err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(time.Second):
		t.Fatal("graceful shutdown did not complete")
	}
}

func TestOversizedHeadersAreRejected(t *testing.T) {
	config := makeTestTLS(t)
	url := startWorker(t, config)
	client := config.httpClient(t, []tls.Certificate{config.client}, "localhost", config.serverCA.pool())
	request, err := http.NewRequest("GET", url+"/v1/health", nil)
	if err != nil {
		t.Fatal(err)
	}
	request.Header.Set("X-Test", strings.Repeat("x", 32<<10))
	reply, err := client.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer reply.Body.Close()
	if reply.StatusCode != http.StatusRequestHeaderFieldsTooLarge {
		t.Fatalf("oversized headers got HTTP %d", reply.StatusCode)
	}
}

type pipeListener struct {
	net.Listener
	connections chan net.Conn
}

func (listener pipeListener) Accept() (net.Conn, error) {
	connection, ok := <-listener.connections
	if !ok {
		return nil, net.ErrClosed
	}
	return connection, nil
}

func TestConnectionLimitReleasesClosedSlots(t *testing.T) {
	queue := make(chan net.Conn, 2)
	defer close(queue)
	listener := &limitedListener{Listener: pipeListener{connections: queue}, slots: make(chan struct{}, 1)}
	first, peer := net.Pipe()
	defer peer.Close()
	queue <- first
	accepted, err := listener.Accept()
	if err != nil {
		t.Fatal(err)
	}
	defer accepted.Close()
	excess, excessPeer := net.Pipe()
	defer excessPeer.Close()
	queue <- excess
	next := make(chan net.Conn, 1)
	go func() {
		connection, _ := listener.Accept()
		next <- connection
	}()
	if err := excessPeer.SetReadDeadline(time.Now().Add(time.Second)); err != nil {
		t.Fatal(err)
	}
	var data [1]byte
	if _, err := excessPeer.Read(data[:]); !errors.Is(err, io.EOF) {
		t.Fatalf("excess connection was not rejected: %v", err)
	}
	_ = accepted.Close()
	_ = accepted.Close()
	replacement, replacementPeer := net.Pipe()
	defer replacementPeer.Close()
	queue <- replacement
	select {
	case connection := <-next:
		if connection == nil {
			t.Fatal("replacement connection was not accepted")
		}
		connection.Close()
	case <-time.After(time.Second):
		t.Fatal("connection slot was not released")
	}
}
