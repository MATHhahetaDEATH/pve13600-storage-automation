package worker

import (
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"testing"
)

const healthyArray = `mdState=STARTED
mdResync=0
mdNumDisabled=1
mdNumInvalid=1
mdNumMissing=0
mdNumWrong=0
rdevStatus.0=DISK_OK
rdevStatus.1=DISK_OK
rdevStatus.2=DISK_OK
rdevName.0=synthetic-parity
rdevName.1=synthetic-data-a
rdevName.2=synthetic-data-b
rdevNumErrors.0=0
rdevNumErrors.1=0
rdevNumErrors.2=0
diskState.29=4
rdevStatus.29=DISK_NP_DSBL
rdevName.29=
`

const exampleObserverConfig = `{"targets":[
	{"storage_id":"array","array":{"parity_slots":[0],"data_disks":[
		{"slot":1,"mount_point":"/mock/data-a","filesystem":"xfs","uuid":"00000000-0000-4000-8000-000000000001"},
		{"slot":2,"mount_point":"/mock/data-b","filesystem":"xfs","uuid":"00000000-0000-4000-8000-000000000002"}
	]}},
	{"storage_id":"cache","mount":{"mount_point":"/mock/cache","filesystem":"btrfs","uuid":"00000000-0000-4000-8000-000000000003"}},
	{"storage_id":"active","maintenance":true,"mount":{"mount_point":"/mock/active","filesystem":"f2fs","uuid":"00000000-0000-4000-8000-000000000004"}}
]}`

const exampleMounts = `{"filesystems":[
	{"id":5,"target":"/","fstype":"rootfs","uuid":null},
	{"id":"101","target":"/mock/data-a","fstype":"xfs","uuid":"00000000-0000-4000-8000-000000000001"},
	{"id":102,"target":"/mock/data-b","fstype":"xfs","uuid":"00000000-0000-4000-8000-000000000002"},
	{"id":103,"target":"/mock/cache","fstype":"btrfs","uuid":"00000000-0000-4000-8000-000000000003"},
	{"id":104,"target":"/mock/active","fstype":"f2fs","uuid":"00000000-0000-4000-8000-000000000004"},
	{"id":105,"target":"/mock/unrelated","fstype":"xfs","uuid":"00000000-0000-4000-8000-000000000005"}
]}`

func fixture(t *testing.T, array, mounts string) (LinuxObserver, *[]string) {
	t.Helper()
	config, err := readObserverConfig(strings.NewReader(exampleObserverConfig))
	if err != nil {
		t.Fatal(err)
	}
	calls := []string{}
	observer := LinuxObserver{
		config: config,
		read: func(_ context.Context, operation readOperation) ([]byte, error) {
			if operation == readArray {
				return []byte(array), nil
			}
			return []byte(mounts), nil
		},
		stat: func(mount mountEntry) (uint64, uint64, bool, error) {
			calls = append(calls, mount.Target)
			switch mount.Target {
			case "/mock/data-a":
				return 100, 20, false, nil
			case "/mock/data-b":
				return 200, 40, false, nil
			case "/mock/cache":
				return 500, 100, false, nil
			case "/mock/active":
				return 1000, 400, true, nil
			default:
				t.Fatalf("unexpected stat of %s", mount.Target)
				return 0, 0, false, nil
			}
		},
	}
	return observer, &calls
}

func equal[T comparable](t *testing.T, field string, got *T, want T) {
	t.Helper()
	if got == nil || *got != want {
		t.Errorf("%s: expected %v, got %v", field, want, got)
	}
}

func hasDiagnostic(report ObservationReport, id, code string) bool {
	for _, diagnostic := range report.Diagnostics {
		if diagnostic.StorageID == id && diagnostic.Code == code {
			return true
		}
	}
	return false
}

func TestHealthySingleParityWithUnassignedSlot(t *testing.T) {
	observer, calls := fixture(t, healthyArray, exampleMounts)
	report := observer.Observe(context.Background())
	array, cache, active := report.Targets[0], report.Targets[1], report.Targets[2]
	equal(t, "array online", array.Online, true)
	equal(t, "array mounted", array.Mounted, true)
	equal(t, "array maintenance", array.Maintenance, false)
	equal(t, "array total excludes cache and parity", array.TotalBytes, uint64(300))
	equal(t, "array free", array.FreeBytes, uint64(60))
	equal(t, "cache total", cache.TotalBytes, uint64(500))
	equal(t, "active online", active.Online, true)
	equal(t, "active read only", active.ReadOnly, true)
	equal(t, "active operator maintenance", active.Maintenance, true)
	if array.MountIdentity == nil || !strings.HasPrefix(*array.MountIdentity, "array-") ||
		array.ObservedAt.IsZero() || !hasDiagnostic(report, "active", "configured_maintenance") {
		t.Fatalf("unexpected report: %+v", report)
	}
	if want := []string{"/mock/data-a", "/mock/data-b", "/mock/cache", "/mock/active"}; !reflect.DeepEqual(*calls, want) {
		t.Fatalf("stat calls %v, want %v", *calls, want)
	}
	observer.config.Targets[0].Array.DataDisks[0], observer.config.Targets[0].Array.DataDisks[1] =
		observer.config.Targets[0].Array.DataDisks[1], observer.config.Targets[0].Array.DataDisks[0]
	reordered := observer.Observe(context.Background())
	equal(t, "array identity is independent of order", reordered.Targets[0].MountIdentity, *array.MountIdentity)
}

func TestArrayStatusesFailClosed(t *testing.T) {
	for _, test := range []struct {
		name, input, code string
		knownOffline      bool
	}{
		{"stopped", "mdState=STOPPED\n", "array_stopped", true},
		{"disabled data", strings.Replace(healthyArray, "rdevStatus.2=DISK_OK", "rdevStatus.2=DISK_DSBL", 1), "array_disk_unhealthy", true},
		{"missing assigned data", strings.Replace(healthyArray, "rdevName.2=synthetic-data-b", "rdevName.2=", 1), "array_disk_unhealthy", true},
		{"failed assigned parity", strings.Replace(healthyArray, "rdevStatus.0=DISK_OK", "rdevStatus.0=DISK_NP_DSBL", 1), "array_disk_unhealthy", true},
		{"disk errors", strings.Replace(healthyArray, "rdevNumErrors.1=0", "rdevNumErrors.1=4", 1), "array_disk_errors", true},
		{"missing error count", strings.Replace(healthyArray, "rdevNumErrors.2=0\n", "", 1), "array_disk_errors_unknown", false},
		{"missing slot", strings.Replace(healthyArray, "rdevStatus.2=DISK_OK\n", "", 1), "array_slot_unknown", false},
		{"unexpected assignment", strings.Replace(healthyArray, "rdevName.29=\n", "rdevName.29=synthetic-extra\n", 1), "unexpected_array_assignment", false},
		{"empty", "", "array_state_unknown", false},
		{"bad sync counter", strings.Replace(healthyArray, "mdResync=0", "mdResync=-1", 1), "array_sync_unknown", false},
		{"invalid line", "no assignment", "array_status_invalid", false},
	} {
		t.Run(test.name, func(t *testing.T) {
			observer, calls := fixture(t, test.input, exampleMounts)
			report := observer.Observe(context.Background())
			array := report.Targets[0]
			if test.knownOffline {
				equal(t, "array offline", array.Online, false)
			} else if array.Online != nil {
				t.Fatal("unknown array was reported online or offline")
			}
			if array.TotalBytes != nil || !hasDiagnostic(report, "array", test.code) ||
				!reflect.DeepEqual(*calls, []string{"/mock/cache", "/mock/active"}) {
				t.Fatalf("unexpected array status or stat calls: %+v %v", report, *calls)
			}
		})
	}
}

func TestParitySyncProtectsDespiteOnlineReadWriteMounts(t *testing.T) {
	observer, _ := fixture(t, strings.Replace(healthyArray, "mdResync=0", "mdResync=42", 1), exampleMounts)
	report := observer.Observe(context.Background())
	array := report.Targets[0]
	equal(t, "online", array.Online, true)
	equal(t, "real read-only flag", array.ReadOnly, false)
	equal(t, "sync maintenance", array.Maintenance, true)
	if !hasDiagnostic(report, "array", "array_sync") {
		t.Fatal("missing sync diagnostic")
	}
}

func TestMountValidationSkipsCapacity(t *testing.T) {
	for _, test := range []struct{ name, old, replacement, code string }{
		{"unmounted directory", `"/mock/active"`, `"/mock/other"`, "not_mounted"},
		{"wrong UUID", "00000000-0000-4000-8000-000000000004", "00000000-0000-4000-8000-000000000006", "mount_identity_mismatch"},
		{"wrong type", `"f2fs"`, `"xfs"`, "filesystem_type_mismatch"},
		{"missing UUID", `"00000000-0000-4000-8000-000000000004"`, "null", "mount_identity_unknown"},
	} {
		t.Run(test.name, func(t *testing.T) {
			observer, calls := fixture(t, healthyArray, strings.Replace(exampleMounts, test.old, test.replacement, 1))
			report := observer.Observe(context.Background())
			active := report.Targets[2]
			if test.code == "not_mounted" {
				equal(t, "no exact mount despite root mount present", active.Mounted, false)
			}
			if active.FreeBytes != nil || active.TotalBytes != nil || !hasDiagnostic(report, "active", test.code) ||
				!reflect.DeepEqual(*calls, []string{"/mock/data-a", "/mock/data-b", "/mock/cache"}) {
				t.Fatalf("unexpected active status or stat calls: %+v %v", report, *calls)
			}
		})
	}
}

func TestObservationCommandFailures(t *testing.T) {
	for _, test := range []struct {
		operation    readOperation
		err          error
		target, code string
	}{
		{readArray, context.DeadlineExceeded, "array", "array_status_timeout"},
		{readArray, errors.New("exit status 1"), "array", "array_status_failed"},
		{readMounts, context.DeadlineExceeded, "cache", "mount_inventory_timeout"},
		{readMounts, errors.New("command unavailable"), "active", "mount_inventory_failed"},
	} {
		t.Run(test.code, func(t *testing.T) {
			observer, _ := fixture(t, healthyArray, exampleMounts)
			read := observer.read
			observer.read = func(ctx context.Context, operation readOperation) ([]byte, error) {
				if test.operation == operation {
					return nil, test.err
				}
				return read(ctx, operation)
			}
			report := observer.Observe(context.Background())
			if !hasDiagnostic(report, test.target, test.code) {
				t.Fatalf("missing %s", test.code)
			}
			for _, status := range report.Targets {
				if status.StorageID == test.target && (status.TotalBytes != nil || status.Online != nil) {
					t.Fatalf("failed observation published capacity or online status: %+v", status)
				}
			}
		})
	}
	for _, bad := range []string{"", `{"filesystems":null}`, strings.Replace(exampleMounts, `"id":104,`, "", 1)} {
		observer, calls := fixture(t, healthyArray, bad)
		report := observer.Observe(context.Background())
		if !hasDiagnostic(report, "active", "mount_inventory_invalid") || len(*calls) != 0 {
			t.Fatalf("unusable mount inventory reached stat: %+v %v", report, *calls)
		}
	}
}

func TestStatisticsFailureAndCapacityBounds(t *testing.T) {
	for _, test := range []struct {
		size, available uint64
		err             error
		code            string
	}{
		{0, 0, errMountChanged, "mount_changed"},
		{0, 0, errors.New("stat failed"), "filesystem_stat_failed"},
		{maxBytes, 0, nil, "capacity_invalid"}, // Sum of two disks overflows the protocol bound.
		{1, 2, nil, "capacity_invalid"},
	} {
		observer, _ := fixture(t, healthyArray, exampleMounts)
		observer.stat = func(mount mountEntry) (uint64, uint64, bool, error) {
			if mount.Target == "/mock/data-b" {
				return test.size, test.available, false, test.err
			}
			return 100, 20, false, nil
		}
		report := observer.Observe(context.Background())
		array := report.Targets[0]
		if array.TotalBytes != nil || array.Online != nil || !hasDiagnostic(report, "array", test.code) {
			t.Fatalf("invalid statistics accepted: %+v", report)
		}
	}
	if total, free, err := capacityBytes(100, 20, 4096); err != nil || total != 409600 || free != 81920 {
		t.Fatalf("unexpected bytes: %d %d %v", total, free, err)
	}
	if _, _, err := capacityBytes(1<<62, 1, 4096); !errors.Is(err, errCapacity) {
		t.Fatal("out of range multiplication accepted")
	}
}

func TestConfigValidation(t *testing.T) {
	for _, data := range []string{
		`{}`, `{"targets":null}`,
		strings.Replace(exampleObserverConfig, `"parity_slots":[0]`, `"parity_slots":[null]`, 1),
		strings.Replace(exampleObserverConfig, `"slot":2`, `"slot":1`, 1),
		strings.Replace(exampleObserverConfig, "/mock/active", "/", 1),
		strings.Replace(exampleObserverConfig, "/mock/active", "/mock/../active", 1),
		strings.Replace(exampleObserverConfig, "00000000-0000-4000-8000-000000000004", "00000000-0000-4000-8000-000000000003", 1),
		exampleObserverConfig + ` {}`,
	} {
		if _, err := readObserverConfig(strings.NewReader(data)); err == nil {
			t.Errorf("invalid configuration accepted: %s", data)
		}
	}
}

func TestEmptyTargetsAreAnArray(t *testing.T) {
	for _, mode := range []string{"simulation", "observation"} {
		raw, err := json.Marshal(statusPayload(mode, ObservationReport{}))
		if err != nil || !strings.Contains(string(raw), `"targets":[]`) {
			t.Fatalf("expected an empty targets array: %s %v", raw, err)
		}
	}
}

func TestObserveOnceEmitsOneSnapshotWithNoHTTPSConfiguration(t *testing.T) {
	calls := 0
	var output strings.Builder
	err := observeOnce(context.Background(), strings.NewReader(exampleObserverConfig), &output,
		func(config observerConfig) (Observer, error) {
			if len(config.Targets) != 3 || len(config.AllowedClientFingerprints) != 0 {
				t.Fatalf("unexpected diagnostic configuration: %+v", config)
			}
			return observeFunc(func(context.Context) ObservationReport {
				calls++
				return ObservationReport{Diagnostics: []Diagnostic{{StorageID: "array", Code: "array_stopped"}}}
			}), nil
		})
	if err != nil || calls != 1 {
		t.Fatalf("one-shot diagnostic calls=%d error=%v", calls, err)
	}
	var payload statusResponse
	if err := json.Unmarshal([]byte(output.String()), &payload); err != nil ||
		payload.Mode != observationMode || payload.ProtocolVersion != "v1" ||
		payload.Targets == nil || len(payload.Targets) != 0 || payload.Diagnostics == nil ||
		len(*payload.Diagnostics) != 1 || (*payload.Diagnostics)[0].Code != "array_stopped" {
		t.Fatalf("unexpected diagnostic output: %s (%v)", output.String(), err)
	}
}
