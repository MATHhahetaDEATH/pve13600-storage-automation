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
	once := flag.Bool("observe-once", false, "print one read-only Linux observation and exit")
	config := flag.String("config", "", "private observer JSON configuration")
	clientCA := flag.String("client-ca", "", "PEM CA bundle for authorized clients")
	flag.Parse()
	if flag.NArg() != 0 {
		return errors.New("positional arguments are unsupported")
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if *once {
		explicitListen := false
		flag.Visit(func(value *flag.Flag) { explicitListen = explicitListen || value.Name == "listen" })
		if *config == "" || explicitListen || *cert != "" || *key != "" || *clientCA != "" {
			return errors.New("use -observe-once with -config only")
		}
		file, err := os.Open(*config)
		if err != nil {
			return err
		}
		defer file.Close()
		return worker.ObserveOnce(ctx, file, os.Stdout)
	}
	if *config != "" || *cert == "" || *key == "" || *clientCA == "" {
		return errors.New("HTTPS simulation requires -tls-cert, -tls-key and -client-ca")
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
	listener, err := net.Listen("tcp", *address)
	if err != nil {
		return err
	}
	log.Print("storage worker listening in simulation mode")
	return worker.Serve(ctx, listener, certificate, roots)
}
