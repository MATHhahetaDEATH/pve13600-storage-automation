package worker

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"path/filepath"
	"regexp"
	"strings"
)

const maxConfigBytes = 64 << 10

var storageID = regexp.MustCompile(`^[a-z][a-z0-9_-]{0,63}$`)
var filesystemUUID = regexp.MustCompile(`(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

type mountConfig struct {
	MountPoint string `json:"mount_point"`
	Filesystem string `json:"filesystem"`
	UUID       string `json:"uuid"`
}

type dataDisk struct {
	Slot *int `json:"slot"`
	mountConfig
}

type targetConfig struct {
	StorageID   string       `json:"storage_id"`
	Maintenance bool         `json:"maintenance"`
	Array       *arrayConfig `json:"array"`
	Mount       *mountConfig `json:"mount"`
}

type arrayConfig struct {
	DataDisks   []dataDisk `json:"data_disks"`
	ParitySlots []*int     `json:"parity_slots"`
}

type observerConfig struct {
	Targets                   []targetConfig `json:"targets"`
	AllowedClientFingerprints []string       `json:"allowed_client_fingerprints"`
}

func readObserverConfig(input io.Reader) (observerConfig, error) {
	var config observerConfig
	data, err := io.ReadAll(io.LimitReader(input, maxConfigBytes+1))
	if err != nil || len(data) > maxConfigBytes {
		return config, errors.New("could not read bounded observer configuration")
	}
	decoder := json.NewDecoder(strings.NewReader(string(data)))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&config); err != nil || decoder.Decode(new(any)) != io.EOF {
		return config, errors.New("invalid observer configuration JSON")
	}
	return config, config.validate()
}

func (config observerConfig) validate() error {
	if config.Targets == nil || len(config.Targets) > 32 {
		return errors.New("targets must be an array of at most 32 entries")
	}
	ids, paths, identities := map[string]bool{}, map[string]bool{}, map[string]bool{}
	recordMount := func(mount mountConfig) error {
		if !filepath.IsAbs(mount.MountPoint) || filepath.Clean(mount.MountPoint) != mount.MountPoint ||
			mount.MountPoint == "/" || strings.ContainsAny(mount.MountPoint, "\x00\r\n") ||
			!filesystemUUID.MatchString(mount.UUID) {
			return errors.New("each mount needs an absolute non-root path and filesystem UUID")
		}
		switch mount.Filesystem {
		case "xfs", "btrfs", "f2fs":
		default:
			return errors.New("supported filesystem types are xfs, btrfs and f2fs")
		}
		identity := strings.ToLower(mount.UUID)
		if paths[mount.MountPoint] || identities[identity] {
			return errors.New("duplicate mount point or filesystem UUID")
		}
		paths[mount.MountPoint], identities[identity] = true, true
		return nil
	}
	arraySeen := false
	for i, target := range config.Targets {
		if !storageID.MatchString(target.StorageID) || ids[target.StorageID] ||
			(target.Mount == nil) == (target.Array == nil) {
			return fmt.Errorf("invalid or duplicate target at index %d; specify either array or mount", i)
		}
		ids[target.StorageID] = true
		if target.Mount != nil {
			if err := recordMount(*target.Mount); err != nil {
				return err
			}
			continue
		}
		if arraySeen || len(target.Array.DataDisks) == 0 || target.Array.ParitySlots == nil ||
			len(target.Array.DataDisks)+len(target.Array.ParitySlots) > 32 || len(target.Array.ParitySlots) > 2 {
			return errors.New("configure one array with data disks and an explicit parity slot list")
		}
		arraySeen = true
		slots := map[int]bool{}
		addSlot := func(slot int) bool {
			if slot < 0 || slot > 255 || slots[slot] {
				return false
			}
			slots[slot] = true
			return true
		}
		for _, disk := range target.Array.DataDisks {
			if disk.Slot == nil || !addSlot(*disk.Slot) {
				return errors.New("missing, duplicate or invalid array slot")
			}
			if err := recordMount(disk.mountConfig); err != nil {
				return err
			}
		}
		for _, slot := range target.Array.ParitySlots {
			if slot == nil || !addSlot(*slot) {
				return errors.New("duplicate or invalid parity slot")
			}
		}
	}
	return nil
}
