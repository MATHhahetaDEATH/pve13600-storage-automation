package worker

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"net"
	"net/http"
	"sync"
	"time"
)

const maxConnections = 16

// Serve owns the listener and serves only the simulated observation protocol.
func Serve(ctx context.Context, listener net.Listener, certificate tls.Certificate, clientCAs *x509.CertPool) error {
	return serveHTTPS(ctx, listener, certificate, clientCAs, handle, nil)
}

func serveHTTPS(ctx context.Context, listener net.Listener, certificate tls.Certificate, clientCAs *x509.CertPool,
	handler http.HandlerFunc, verify func(tls.ConnectionState) error) error {
	defer listener.Close()
	if len(certificate.Certificate) == 0 || certificate.PrivateKey == nil || clientCAs == nil {
		return errors.New("server certificate, private key and client CA are required")
	}
	server := &http.Server{
		Handler:           handler,
		ReadHeaderTimeout: 3 * time.Second,
		ReadTimeout:       5 * time.Second,
		WriteTimeout:      5 * time.Second,
		IdleTimeout:       10 * time.Second,
		MaxHeaderBytes:    8 << 10,
		TLSConfig: &tls.Config{
			MinVersion:       tls.VersionTLS13,
			Certificates:     []tls.Certificate{certificate},
			ClientAuth:       tls.RequireAndVerifyClientCert,
			ClientCAs:        clientCAs,
			VerifyConnection: verify,
		},
		// A bounded HTTP/1.1 connection has at most one active request.
		TLSNextProto: make(map[string]func(*http.Server, *tls.Conn, http.Handler)),
	}
	return serve(ctx, server, &limitedListener{Listener: listener, slots: make(chan struct{}, maxConnections)})
}

func serve(ctx context.Context, server *http.Server, listener net.Listener) error {
	result := make(chan error, 1)
	go func() { result <- server.ServeTLS(listener, "", "") }()
	select {
	case err := <-result:
		return err
	case <-ctx.Done():
	}
	shutdown, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	err := server.Shutdown(shutdown)
	if err != nil {
		_ = server.Close()
	}
	serveErr := <-result
	if !errors.Is(serveErr, http.ErrServerClosed) {
		return serveErr
	}
	return err
}

type limitedListener struct {
	net.Listener
	slots chan struct{}
}

func (listener *limitedListener) Accept() (net.Conn, error) {
	for {
		connection, err := listener.Listener.Accept()
		if err != nil {
			return nil, err
		}
		select {
		case listener.slots <- struct{}{}:
			return &limitedConnection{Conn: connection, slots: listener.slots}, nil
		default:
			_ = connection.Close()
		}
	}
}

type limitedConnection struct {
	net.Conn
	slots chan struct{}
	once  sync.Once
}

func (connection *limitedConnection) Close() error {
	err := connection.Conn.Close()
	connection.once.Do(func() { <-connection.slots })
	return err
}
