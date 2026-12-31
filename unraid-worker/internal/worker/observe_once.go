package worker

import (
	"context"
	"encoding/json"
	"io"
)

// ObserveOnce never starts the network service. A completed snapshot can
// contain blocked or unknown targets, with diagnostic codes for the caller.
func ObserveOnce(ctx context.Context, input io.Reader, output io.Writer) error {
	config, err := readObserverConfig(input)
	if err != nil {
		return err
	}
	observer, err := systemObserver(config)
	if err != nil {
		return err
	}
	report := observer.Observe(ctx)
	if err := ctx.Err(); err != nil {
		return err
	}
	return json.NewEncoder(output).Encode(statusPayload("observation", report))
}
