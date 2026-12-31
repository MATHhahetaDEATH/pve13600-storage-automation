package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"flag"
	"log"
	"net"
	"os"
	"os/signal"
	"syscall"

	"github.com/MATHhahetaDEATH/pve13600-storage-automation/unraid-worker/internal/worker"
)

func main() {
	if err := run(); err != nil {
		log.Fatal(err)
	}
}

func run() error {
	address := flag.String("listen", "localhost:9443", "HTTPS listen address")
	cert := flag.String("tls-cert", "", "PEM server certificate chain")
	key := flag.String("tls-key", "", "PEM server private key")
	clientCA := flag.String("client-ca", "", "PEM CA bundle for authorized clients")
	flag.Parse()
	if *cert == "" || *key == "" || *clientCA == "" || flag.NArg() != 0 {
		return errors.New("specify -tls-cert, -tls-key and -client-ca; positional arguments are unsupported")
	}
	certificate, err := tls.LoadX509KeyPair(*cert, *key)
	if err != nil {
		return err
	}
	pem, err := os.ReadFile(*clientCA)
	if err != nil {
		return err
	}
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(pem) {
		return errors.New("client CA bundle contained no valid certificates")
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	listener, err := net.Listen("tcp", *address)
	if err != nil {
		return err
	}
	log.Print("storage worker listening in simulation mode")
	return worker.Serve(ctx, listener, certificate, roots)
}
