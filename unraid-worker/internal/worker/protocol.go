package worker

import (
	"encoding/json"
	"net/http"
	"strconv"
	"time"
)

const protocolVersion = "v1"
const mode = "simulation"

// Nil fields are serialized as null, preserving uncertainty in observations.
type StorageStatus struct {
	StorageID     string    `json:"storage_id"`
	Online        *bool     `json:"online"`
	Mounted       *bool     `json:"mounted"`
	MountIdentity *string   `json:"mount_identity"`
	ReadOnly      *bool     `json:"read_only"`
	Maintenance   *bool     `json:"maintenance"`
	TotalBytes    *uint64   `json:"total_bytes"`
	FreeBytes     *uint64   `json:"free_bytes"`
	ObservedAt    time.Time `json:"observed_at"`
}

func pointer[T any](value T) *T { return &value }

func mockStatus(now time.Time) []StorageStatus {
	const gib uint64 = 1 << 30
	sample := func(id string, readOnly bool, total, free uint64) StorageStatus {
		return StorageStatus{
			StorageID: id, Online: pointer(true), Mounted: pointer(true),
			MountIdentity: pointer("mock-" + id), ReadOnly: pointer(readOnly),
			Maintenance: pointer(false), TotalBytes: pointer(total * gib),
			FreeBytes: pointer(free * gib), ObservedAt: now.UTC().Truncate(time.Second),
		}
	}
	return []StorageStatus{
		sample("array", false, 24000, 8000),
		sample("cache", true, 1000, 400),
		sample("active", false, 8000, 3000),
	}
}

type response struct {
	ProtocolVersion string         `json:"protocol_version"`
	Mode            string         `json:"mode,omitempty"`
	Status          string         `json:"status,omitempty"`
	Error           *responseError `json:"error,omitempty"`
}

type responseError struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

type statusResponse struct {
	ProtocolVersion string          `json:"protocol_version"`
	Mode            string          `json:"mode"`
	Targets         []StorageStatus `json:"targets"`
	Diagnostics     *[]Diagnostic   `json:"diagnostics,omitempty"`
}

func statusPayload(mode string, report ObservationReport) statusResponse {
	targets := report.Targets
	if targets == nil {
		targets = []StorageStatus{}
	}
	var diagnostics *[]Diagnostic
	if mode == observationMode {
		values := report.Diagnostics
		if values == nil {
			values = []Diagnostic{}
		}
		diagnostics = &values
	}
	return statusResponse{protocolVersion, mode, targets, diagnostics}
}

func writeJSON(w http.ResponseWriter, status int, body any) {
	// All response fields come from typed, local values.
	data, err := json.Marshal(body)
	if err != nil {
		status = http.StatusInternalServerError
		data = []byte(`{"protocol_version":"v1","error":{"code":"internal_error","message":"Could not encode response."}}`)
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Content-Length", strconv.Itoa(len(data)))
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_, _ = w.Write(data)
}

func reject(w http.ResponseWriter, status int, code, message string) {
	w.Header().Set("Connection", "close")
	writeJSON(w, status, response{ProtocolVersion: protocolVersion, Error: &responseError{Code: code, Message: message}})
}

func handle(w http.ResponseWriter, r *http.Request) {
	handleRequest(w, r, mode, func() (ObservationReport, string) {
		return MockObserver{}.Observe(r.Context()), ""
	})
}

func handleRequest(w http.ResponseWriter, r *http.Request, mode string, snapshot func() (ObservationReport, string)) {
	// Only canonical, fixed endpoints. No redirects, queries or request bodies.
	path := r.URL.EscapedPath()
	if path != "/v1/health" && path != "/v1/storage/status" {
		reject(w, http.StatusNotFound, "not_found", "Unknown endpoint.")
		return
	}
	if r.Method != http.MethodGet {
		w.Header().Set("Allow", http.MethodGet)
		reject(w, http.StatusMethodNotAllowed, "method_not_allowed", "Only GET is supported.")
		return
	}
	if r.URL.IsAbs() || r.URL.RawQuery != "" || r.URL.ForceQuery ||
		r.ContentLength != 0 || len(r.TransferEncoding) != 0 {
		reject(w, http.StatusBadRequest, "invalid_request", "Query and body must be empty.")
		return
	}
	if path == "/v1/health" {
		writeJSON(w, http.StatusOK, response{ProtocolVersion: protocolVersion, Mode: mode, Status: "ok"})
		return
	}
	report, unavailable := snapshot()
	if unavailable != "" {
		reject(w, http.StatusServiceUnavailable, unavailable, "No current storage observation.")
		return
	}
	writeJSON(w, http.StatusOK, statusPayload(mode, report))
}
