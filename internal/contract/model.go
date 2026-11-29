package contract

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
)

const (
	InstancePath = "klokast-instance.json"
	LockPath     = "klokast.lock.json"
)

// InstanceDocument is the validated Klokast Instance Specification v1 input.
type InstanceDocument struct {
	NightlyUpdateTime string `json:"nightly-update-time,omitempty"`
	Schema            string `json:"$schema"`
	SchemaVersion     int    `json:"schema-version"`
	Tailscale         struct {
		DNSName string                    `json:"tailnet-dns-name"`
		Members map[string]MemberDocument `json:"members"`
	} `json:"tailscale"`
	Boxes         map[string]BoxDocument         `json:"boxes"`
	Controllers   []string                       `json:"controllers"`
	PlatformOwner string                         `json:"platform-owner,omitempty"`
	Airunners     []string                       `json:"airunners"`
	AirunnerLLMs  []string                       `json:"airunner-llms,omitempty"`
	Apps          map[string]AppBindingDocument  `json:"apps"`
	InactiveApps  map[string]InactiveAppDocument `json:"inactive-apps,omitempty"`
}

type MemberDocument struct {
	Roles []string `json:"roles"`
}

type VPNEgressDocument struct {
	Clients         []string `json:"clients"`
	SubscriptionRef string   `json:"subscription-ref,omitempty"`
}

type RoutingProfileDocument struct {
	DomainListURL *string  `json:"domain-list-url"`
	BootstrapDNS  []string `json:"bootstrap-dns"`
	VPNDNS        []string `json:"vpn-dns"`
}

type RGLANDocument struct {
	IPv4CIDR string `json:"ipv4-cidr"`
}

type BoxDocument struct {
	RGLAN          *RGLANDocument          `json:"rg-lan,omitempty"`
	RoutingProfile *RoutingProfileDocument `json:"routing-profile,omitempty"`
	VPNEgress      *VPNEgressDocument      `json:"vpn-egress,omitempty"`
	Site           string                  `json:"site"`
	Country        string                  `json:"country"`
	Description    string                  `json:"description"`
	Connectivity   []string                `json:"connectivity"`
	Substrate      *SubstrateDocument      `json:"substrate,omitempty"`
}

type AppBindingDocument struct {
	AppVMs       map[string]map[string]VMBindingDocument     `json:"app-vms,omitempty"`
	Devices      map[string]map[string]DeviceBindingDocument `json:"devices,omitempty"`
	DesiredState string                                      `json:"desired-state"`
	Placement    *PlacementDocument                          `json:"placement,omitempty"`
	Features     map[string]any                              `json:"features,omitempty"`
	Data         map[string]DataDocument                     `json:"data,omitempty"`
}

type PlacementDocument struct {
	Mode    string   `json:"mode"`
	Box     string   `json:"box,omitempty"`
	Active  string   `json:"active,omitempty"`
	Passive string   `json:"passive,omitempty"`
	Boxes   []string `json:"boxes,omitempty"`
}

type DataDocument struct {
	Box       string `json:"box"`
	Retention string `json:"retention"`
}

// Input contains one authoritative file and its exact worktree content hash.
type Input struct {
	Path    string
	Content []byte
	SHA256  string
}

// Snapshot contains the two checked authoritative instance documents.
type Snapshot struct {
	Root     string
	Instance InstanceDocument
	Engine   Engine
	Inputs   []Input
}

// Load checks and then reads a coherent Instance Specification v1 snapshot.
func Load(instancePath string, engine Engine) (Snapshot, Report, error) {
	report, err := Check(instancePath, engine)
	if err != nil || !report.Valid {
		return Snapshot{}, report, err
	}
	root, err := filepath.Abs(instancePath)
	if err != nil {
		return Snapshot{}, Report{}, fmt.Errorf("resolve instance path: %w", err)
	}
	root, err = filepath.EvalSymlinks(root)
	if err != nil {
		return Snapshot{}, Report{}, fmt.Errorf("resolve instance path: %w", err)
	}

	contents := make(map[string][]byte, 1)
	for _, path := range []string{InstancePath} {
		content, readErr := readRegularNoSymlinks(root, path)
		if readErr != nil {
			return Snapshot{}, Report{}, fmt.Errorf("read checked authoritative input %s: %w", path, readErr)
		}
		contents[path] = content
	}
	var instance InstanceDocument
	if err := json.Unmarshal(contents[InstancePath], &instance); err != nil {
		return Snapshot{}, Report{}, fmt.Errorf("decode checked %s: %w", InstancePath, err)
	}
	inputs := make([]Input, 0, 1)
	for _, path := range []string{InstancePath} {
		digest := sha256.Sum256(contents[path])
		inputs = append(inputs, Input{Path: path, Content: contents[path], SHA256: fmt.Sprintf("%x", digest[:])})
	}
	return Snapshot{Root: root, Instance: instance, Engine: engine, Inputs: inputs}, report, nil
}

func readRegularNoSymlinks(root, path string) ([]byte, error) {
	clean := filepath.ToSlash(filepath.Clean(filepath.FromSlash(path)))
	if path == "" || strings.Contains(path, "\\") || filepath.IsAbs(path) || clean != path || clean == "." || clean == ".." || strings.HasPrefix(clean, "../") {
		return nil, fmt.Errorf("unsafe relative path")
	}
	current := root
	for _, component := range strings.Split(clean, "/") {
		current = filepath.Join(current, component)
		info, err := os.Lstat(current)
		if err != nil {
			return nil, err
		}
		if info.Mode()&os.ModeSymlink != 0 {
			return nil, fmt.Errorf("symbolic link is not permitted")
		}
	}
	info, err := os.Stat(current)
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, fmt.Errorf("path is not a regular file")
	}
	if info.Size() > maximumTrackedFile {
		return nil, fmt.Errorf("file exceeds the one-MiB limit")
	}
	content, err := os.ReadFile(current)
	if err != nil {
		return nil, err
	}
	if bytes.IndexByte(content, 0) >= 0 {
		return nil, fs.ErrInvalid
	}
	return content, nil
}
