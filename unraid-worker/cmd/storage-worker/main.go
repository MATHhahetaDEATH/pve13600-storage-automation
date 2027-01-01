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
	clientCA := flag.String("client-ca", "", "PEM CA bundle for authorized clients")
	tlsConfig := flag.String("tls-config", "", "private TLS authorization JSON")
	once := flag.Bool("observe-once", false, "print one read-only Linux observation and exit")
	config := flag.String("config", "", "private collector JSON configuration")
	mode := flag.String("mode", "simulation", "simulation, observation HTTPS, or local collector")
	snapshotDir := flag.String("snapshot-dir", "/run/pvestorage-observer", "protected snapshot directory")
	snapshotGID := flag.Int("snapshot-gid", -1, "numeric group with read-only snapshot access")
	refresh := flag.Duration("refresh-interval", 60*time.Second, "collector wait after each completed observation")
	maxAge := flag.Duration("max-observation-age", 120*time.Second, "maximum age served by observation HTTPS")
	flag.Parse()
	if flag.NArg() != 0 {
		return errors.New("positional arguments are unsupported")
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	explicit := make(map[string]bool)
	flag.Visit(func(value *flag.Flag) { explicit[value.Name] = true })
	https := explicit["listen"] || explicit["tls-cert"] || explicit["tls-key"] ||
		explicit["client-ca"] || explicit["tls-config"]
	snapshot := explicit["snapshot-dir"] || explicit["snapshot-gid"]
	if *once {
		if *config == "" || https || snapshot || explicit["mode"] ||
			explicit["refresh-interval"] || explicit["max-observation-age"] {
			return errors.New("use -observe-once with -config only")
		}
		file, err := os.Open(*config)
		if err != nil {
			return err
		}
		defer file.Close()
		return worker.ObserveOnce(ctx, file, os.Stdout)
	}
	if *mode == "collector" {
		if *config == "" || !explicit["snapshot-gid"] || https || explicit["max-observation-age"] || os.Geteuid() != 0 {
			return errors.New("root collector requires -config and -snapshot-gid, and accepts no HTTPS options")
		}
		file, err := openCollectorConfig(*config)
		if err != nil {
			return err
		}
		defer file.Close()
		return worker.Collect(ctx, file, *snapshotDir, *snapshotGID, *refresh)
	}

	if *cert == "" || *key == "" || *clientCA == "" {
		return errors.New("HTTPS requires -tls-cert, -tls-key and -client-ca")
	}
	if explicit["config"] || explicit["refresh-interval"] {
		return errors.New("HTTPS never accepts collector configuration or refresh options")
	}
	var service *worker.ObservationService
	switch *mode {
	case "simulation":
		if snapshot || explicit["tls-config"] || explicit["max-observation-age"] {
			return errors.New("snapshot options require -mode observation")
		}
	case "observation":
		if *tlsConfig == "" || !explicit["snapshot-gid"] || os.Geteuid() == 0 {
			return errors.New("non-root observation HTTPS requires -tls-config and -snapshot-gid")
		}
		file, err := openConfig(*tlsConfig, 0640)
		if err != nil {
			return err
		}
		service, err = worker.NewObservationService(file, *snapshotDir, *snapshotGID, *maxAge)
		file.Close()
		if err != nil {
			return err
		}
	default:
		return errors.New("unknown mode")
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

func openConfig(path string, allowed os.FileMode) (*os.File, error) {
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, errors.New("private configuration unavailable")
	}
	info, err := file.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Mode()&^allowed != 0 ||
		info.Sys().(*syscall.Stat_t).Uid != 0 || info.Sys().(*syscall.Stat_t).Nlink != 1 {
		file.Close()
		return nil, errors.New("unsafe private configuration file")
	}
	return file, nil
}

func openCollectorConfig(path string) (*os.File, error) {
	return openConfig(path, 0600)
}
