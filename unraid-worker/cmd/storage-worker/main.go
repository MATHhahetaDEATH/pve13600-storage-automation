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
	"time"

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
	mode := flag.String("mode", "simulation", "HTTPS service mode (simulation or observation)")
	refresh := flag.Duration("refresh-interval", 60*time.Second, "wait between completed observation and next collection")
	maxAge := flag.Duration("max-observation-age", 120*time.Second, "maximum age of an observation snapshot")
	clientCA := flag.String("client-ca", "", "PEM CA bundle for authorized clients")
	flag.Parse()
	if flag.NArg() != 0 {
		return errors.New("positional arguments are unsupported")
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	explicit := make(map[string]bool)
	flag.Visit(func(value *flag.Flag) { explicit[value.Name] = true })
	observationOptions := explicit["refresh-interval"] || explicit["max-observation-age"]
	if *once {
		if *config == "" || explicit["listen"] || explicit["mode"] || observationOptions || explicit["tls-cert"] || explicit["tls-key"] || explicit["client-ca"] {
			return errors.New("use -observe-once with -config only")
		}
		file, err := os.Open(*config)
		if err != nil {
			return err
		}
		defer file.Close()
		return worker.ObserveOnce(ctx, file, os.Stdout)
	}
	if *cert == "" || *key == "" || *clientCA == "" {
		return errors.New("HTTPS requires -tls-cert, -tls-key and -client-ca")
	}
	var service *worker.ObservationService
	switch *mode {
	case "simulation":
		if explicit["config"] || observationOptions {
			return errors.New("observer configuration and intervals require -mode observation")
		}
	case "observation":
		if *config == "" {
			return errors.New("observation HTTPS requires a private -config")
		}
		file, err := os.Open(*config)
		if err != nil {
			return err
		}
		service, err = worker.NewObservationService(file, *refresh, *maxAge)
		file.Close()
		if err != nil {
			return err
		}
	default:
		return errors.New("unknown HTTPS mode")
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
	log.Printf("storage worker listening in %s mode", *mode)
	if service != nil {
		return service.Serve(ctx, listener, certificate, roots)
	}
	return worker.Serve(ctx, listener, certificate, roots)
}
