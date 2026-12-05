package contract

import (
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

const testCommit = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

var testEngine = Engine{
	Repository: "https://github.com/klokast/klokast-box",
	Ref:        "main",
	Commit:     testCommit,
}

func TestCanonicalSingleBoxAndTwoBoxFixtures(t *testing.T) {
	for _, fixture := range []string{"single", "two"} {
		t.Run(fixture, func(t *testing.T) {
			root := prepareInstance(t, fixture, nil)
			report, err := Check(root, testEngine)
			if err != nil {
				t.Fatal(err)
			}
			if !report.Valid {
				t.Fatalf("fixture is invalid: %#v", report.Diagnostics)
			}
		})
	}
}

func TestDirtyWorktreeIsAccepted(t *testing.T) {
	root := prepareInstance(t, "single", nil)
	writeTestFile(t, filepath.Join(root, "README.md"), "dirty but permitted\n")
	report, err := Check(root, testEngine)
	if err != nil || !report.Valid {
		t.Fatalf("dirty worktree rejected: err=%v diagnostics=%#v", err, report.Diagnostics)
	}
}

// Application names never occupy the kk command position, so kk command
// names stay valid application names.
func TestKkCommandNamesAreValidApplicationNames(t *testing.T) {
	root := prepareInstance(t, "single", nil)
	content, err := os.ReadFile(filepath.Join(root, InstancePath))
	if err != nil {
		t.Fatal(err)
	}
	var value map[string]any
	if err := json.Unmarshal(content, &value); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"platform", "doctor", "air", "update", "promote", "status", "setup", "app"} {
		value["inactive-apps"] = map[string]any{name: map[string]any{}}
		if err := validateSchema("schemas/klokast-instance-v1.schema.json", value); err != nil {
			t.Fatalf("application name %s rejected: %v", name, err)
		}
	}
}

func TestStrictJSONAndAuthoritativeTracking(t *testing.T) {
	t.Run("duplicate", func(t *testing.T) {
		root := prepareInstance(t, "single", func(root string) {
			replaceInFile(t, filepath.Join(root, InstancePath), `"schema-version": 1`, `"schema-version": 1, "schema-version": 1`)
		})
		requireCode(t, root, "json.duplicate")
	})
	t.Run("unknown", func(t *testing.T) {
		root := prepareInstance(t, "single", func(root string) {
			replaceInFile(t, filepath.Join(root, InstancePath), `"apps": {}`, `"apps": {}, "datasets": {}`)
		})
		requireCode(t, root, "schema.invalid")
	})
	t.Run("removed-instance-id", func(t *testing.T) {
		root := prepareInstance(t, "single", func(root string) {
			mutateInstanceJSON(t, root, func(value map[string]any) {
				value["instance"] = map[string]any{"id": "redundant"}
			})
		})
		requireCode(t, root, "schema.invalid")
	})
	t.Run("old-tailnet-key", func(t *testing.T) {
		root := prepareInstance(t, "single", func(root string) {
			mutateInstanceJSON(t, root, func(value map[string]any) {
				value["tailnet"] = value["tailscale"]
				delete(value, "tailscale")
			})
		})
		requireCode(t, root, "schema.invalid")
	})
	t.Run("old-connectivity-key", func(t *testing.T) {
		root := prepareInstance(t, "single", func(root string) {
			mutateInstanceJSON(t, root, func(value map[string]any) {
				box := value["boxes"].(map[string]any)["boxa"].(map[string]any)
				box["connectivity-profiles"] = box["connectivity"]
				delete(box, "connectivity")
			})
		})
		requireCode(t, root, "schema.invalid")
	})
	t.Run("untracked", func(t *testing.T) {
		root := prepareInstance(t, "single", nil)
		runGit(t, root, "rm", "--cached", InstancePath)
		requireCode(t, root, "git.untracked")
	})
	t.Run("obsolete-yaml", func(t *testing.T) {
		root := prepareInstance(t, "single", func(root string) {
			writeTestFile(t, filepath.Join(root, "klokast.yml"), "contract: 1\n")
		})
		requireCode(t, root, "tracked.obsolete")
	})
}

func TestIdentityReferencesAndAirunners(t *testing.T) {
	tests := []struct {
		name string
		old  string
		new  string
		code string
	}{
		{"controller", "\"boxa\",\n    \"boxb\"\n  ]", "\"boxa\",\n    \"missing\"\n  ]", "reference.box"},
		{"controller-cardinality", "\"boxa\",\n    \"boxb\"\n  ]", "\"boxa\",\n    \"boxa\"\n  ]", "schema.invalid"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			root := prepareInstance(t, "two", func(root string) {
				replaceInFile(t, filepath.Join(root, InstancePath), test.old, test.new)
			})
			requireCode(t, root, test.code)
		})
	}
}

func TestInlineSiteMetadata(t *testing.T) {
	t.Run("top-level-sites", func(t *testing.T) {
		root := prepareInstance(t, "single", func(root string) {
			mutateInstanceJSON(t, root, func(value map[string]any) {
				value["sites"] = map[string]any{
					"site-b": map[string]any{"country": "XB", "description": "Example home"},
				}
			})
		})
		requireCode(t, root, "schema.invalid")
	})
	t.Run("missing-country", func(t *testing.T) {
		root := prepareInstance(t, "single", func(root string) {
			mutateInstanceJSON(t, root, func(value map[string]any) {
				box := value["boxes"].(map[string]any)["boxa"].(map[string]any)
				delete(box, "country")
			})
		})
		requireCode(t, root, "schema.invalid")
	})
	t.Run("shared-site-metadata", func(t *testing.T) {
		root := prepareInstance(t, "two", func(root string) {
			replaceInFile(t, filepath.Join(root, InstancePath), `"site": "site-b"`, `"site": "site-a"`)
		})
		requireCode(t, root, "site.inconsistent")
	})
}

func TestAirunnerRuntimeIdentityContract(t *testing.T) {
	tests := []struct {
		name   string
		mutate func(map[string]any)
		code   string
	}{
		{"old-object", func(value map[string]any) {
			value["airunners"] = map[string]any{
				"preferred":  "boxa-ops-airunner",
				"authorized": map[string]any{"boxa-ops-airunner": map[string]any{"kind": "controller-container", "box": "boxa"}},
			}
		}, "schema.invalid"},
		{"empty", func(value map[string]any) { value["airunners"] = []any{} }, "schema.invalid"},
		{"duplicate", func(value map[string]any) {
			value["airunners"] = []any{"boxa-ops-airunner", "boxa-ops-airunner"}
		}, "schema.invalid"},
		{"unknown-provider", func(value map[string]any) {
			value["airunners"] = []any{"digitalocean-ops"}
		}, "reference.cloud-provider"},
		{"unknown-vm-box", func(value map[string]any) {
			value["airunners"] = []any{"unknown-air"}
		}, "reference.box"},
		{"duplicate-vm", func(value map[string]any) {
			value["airunners"] = []any{"boxa-air", "boxa-air"}
		}, "schema.invalid"},
		{"invalid-suffix", func(value map[string]any) {
			value["airunners"] = []any{"vultr-runner"}
		}, "identity.airunner"},
		{"removed-box-guest", func(value map[string]any) {
			value["airunners"] = []any{"boxa-airunner"}
		}, "identity.airunner"},
		{"non-controller-box", func(value map[string]any) {
			value["boxes"].(map[string]any)["k003"] = map[string]any{
				"site": "site-b", "country": "XB", "description": "", "connectivity": []any{"overlay"},
				"routing-profile": value["boxes"].(map[string]any)["boxa"].(map[string]any)["routing-profile"],
			}
			value["airunners"] = []any{"k003-ops-airunner"}
		}, "reference.controller"},
		{"box-cloud-collision", func(value map[string]any) {
			value["boxes"].(map[string]any)["vultr"] = map[string]any{
				"site": "site-b", "country": "XB", "description": "", "connectivity": []any{"overlay"},
				"routing-profile": value["boxes"].(map[string]any)["boxa"].(map[string]any)["routing-profile"],
			}
			value["airunners"] = []any{"vultr-ops"}
		}, "identity.cloud-collision"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			root := prepareInstance(t, "two", func(root string) {
				mutateInstanceJSON(t, root, test.mutate)
			})
			requireCode(t, root, test.code)
		})
	}
}

func TestPlatformOwnerAndAirunnerLLMs(t *testing.T) {
	root := prepareInstance(t, "two", func(root string) {
		mutateInstanceJSON(t, root, func(value map[string]any) {
			value["platform-owner"] = "boxb"
			value["airunner-llms"] = []any{"claude", "codex"}
		})
	})
	report, err := Check(root, testEngine)
	if err != nil {
		t.Fatal(err)
	}
	if !report.Valid {
		t.Fatalf("declared platform-owner and LLM clients were rejected: %#v", report.Diagnostics)
	}
	tests := []struct {
		name   string
		mutate func(map[string]any)
		code   string
	}{
		{"owner-not-controller", func(value map[string]any) {
			value["controllers"] = []any{"boxa"}
			value["platform-owner"] = "boxb"
		}, "reference.controller"},
		{"owner-unknown", func(value map[string]any) { value["platform-owner"] = "Box-A" }, "schema.invalid"},
		{"owner-missing", func(value map[string]any) { delete(value, "platform-owner") }, "schema.invalid"},
		{"llm-unknown", func(value map[string]any) { value["airunner-llms"] = []any{"gemini"} }, "schema.invalid"},
		{"llm-duplicate", func(value map[string]any) { value["airunner-llms"] = []any{"codex", "codex"} }, "schema.invalid"},
		{"llm-empty", func(value map[string]any) { value["airunner-llms"] = []any{} }, "schema.invalid"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			root := prepareInstance(t, "two", func(root string) {
				mutateInstanceJSON(t, root, test.mutate)
			})
			requireCode(t, root, test.code)
		})
	}
}

func TestEmbeddedCloudProviderCatalog(t *testing.T) {
	providers, err := loadCloudProviders()
	if err != nil {
		t.Fatal(err)
	}
	if len(providers) != 2 || providers["hetzner"].Domain != "hetzner.com" || providers["vultr"].Domain != "vultr.com" {
		t.Fatalf("unexpected embedded cloud-provider catalog: %#v", providers)
	}
	invalid := []string{
		`{"schema-version":1}`,
		`{"Hetzner":{"name":"Hetzner","domain":"hetzner.com","comment":""}}`,
		`{"hetzner":{"name":"other","domain":"hetzner.com","comment":""}}`,
		`{"hetzner":{"name":"hetzner","domain":"Hetzner.com","comment":""}}`,
		`{"hetzner":{"name":"hetzner","domain":"hetzner.com","comment":"","region":"hel1"}}`,
	}
	for index, content := range invalid {
		if _, err := validateCloudProviders([]byte(content)); err == nil {
			t.Errorf("invalid catalog %d was accepted", index)
		}
	}
}

func TestVersionOneConnectivityCapabilities(t *testing.T) {
	t.Run("accept-five-capabilities", func(t *testing.T) {
		root := prepareInstance(t, "two", func(root string) {
			mutateInstanceJSON(t, root, func(value map[string]any) {
				box := value["boxes"].(map[string]any)["boxa"].(map[string]any)
				box["connectivity"] = []any{
					"overlay", "local-ap-uplink", "direct-wan-egress",
					"edge-tunnel-ingress", "direct-wan-ingress",
				}
			})
		})
		report, err := Check(root, testEngine)
		if err != nil || !report.Valid {
			t.Fatalf("exact capability set was rejected: err=%v diagnostics=%#v", err, report.Diagnostics)
		}
	})
	t.Run("missing-overlay", func(t *testing.T) {
		root := prepareInstance(t, "two", func(root string) {
			mutateInstanceJSON(t, root, func(value map[string]any) {
				box := value["boxes"].(map[string]any)["boxa"].(map[string]any)
				box["connectivity"] = []any{"local-ap-uplink", "direct-wan-egress"}
			})
		})
		requireCode(t, root, "connectivity.overlay")
	})
	t.Run("old-profile", func(t *testing.T) {
		root := prepareInstance(t, "single", func(root string) {
			mutateInstanceJSON(t, root, func(value map[string]any) {
				box := value["boxes"].(map[string]any)["boxa"].(map[string]any)
				box["connectivity"] = []any{"tailscale"}
			})
		})
		requireCode(t, root, "schema.invalid")
	})
}

func TestAppLifecycleAndDataRules(t *testing.T) {
	t.Run("absent-needs-data", func(t *testing.T) {
		root := prepareInstance(t, "two", func(root string) {
			path := filepath.Join(root, InstancePath)
			var value map[string]any
			if err := json.Unmarshal([]byte(readTestFile(t, path)), &value); err != nil {
				t.Fatal(err)
			}
			music := value["apps"].(map[string]any)["music"].(map[string]any)
			delete(music, "data")
			content, err := json.MarshalIndent(value, "", "  ")
			if err != nil {
				t.Fatal(err)
			}
			writeTestFile(t, path, string(content)+"\n")
		})
		requireCode(t, root, "schema.invalid")
	})
	t.Run("unknown-data", func(t *testing.T) {
		root := prepareInstance(t, "two", func(root string) {
			replaceInFile(t, filepath.Join(root, InstancePath), `"library": {`, `"unknown": {`)
		})
		requireCode(t, root, "data.unknown")
	})
	t.Run("data-box", func(t *testing.T) {
		root := prepareInstance(t, "two", func(root string) {
			replaceInFile(t, filepath.Join(root, InstancePath), `"box": "boxb",`, `"box": "missing",`)
		})
		requireCode(t, root, "reference.box")
	})
}

func TestSemanticPublicIngressFeature(t *testing.T) {
	base := func(value map[string]any) map[string]any {
		value["apps"].(map[string]any)["nextcloud"] = map[string]any{
			"desired-state": "present",
			"placement":     map[string]any{"mode": "active-passive", "active": "boxa", "passive": "boxb"},
			"features":      map[string]any{"public-ingress": "cloudflare-tunnel"},
		}
		return value
	}
	t.Run("valid-provider", func(t *testing.T) {
		root := prepareInstance(t, "two", func(root string) {
			mutateInstanceJSON(t, root, func(value map[string]any) {
				base(value)
				for _, rawBox := range value["boxes"].(map[string]any) {
					box := rawBox.(map[string]any)
					box["connectivity"] = append(box["connectivity"].([]any), "edge-tunnel-ingress")
				}
			})
		})
		report, err := Check(root, testEngine)
		if err != nil || !report.Valid {
			t.Fatalf("semantic public ingress was rejected: err=%v diagnostics=%#v", err, report.Diagnostics)
		}
	})
	t.Run("missing-placement-capability", func(t *testing.T) {
		root := prepareInstance(t, "two", func(root string) {
			mutateInstanceJSON(t, root, func(value map[string]any) { base(value) })
		})
		requireCode(t, root, "resource.capability")
	})
	t.Run("unknown-provider", func(t *testing.T) {
		root := prepareInstance(t, "two", func(root string) {
			mutateInstanceJSON(t, root, func(value map[string]any) {
				base(value)["apps"].(map[string]any)["nextcloud"].(map[string]any)["features"].(map[string]any)["public-ingress"] = "unknown"
			})
		})
		requireCode(t, root, "feature.value")
	})
	t.Run("required-static-ingress", func(t *testing.T) {
		root := prepareInstance(t, "two", func(root string) {
			mutateInstanceJSON(t, root, func(value map[string]any) {
				value["apps"].(map[string]any)["static-site"] = map[string]any{
					"desired-state": "present",
					"placement":     map[string]any{"mode": "single-box", "box": "boxa"},
				}
			})
		})
		requireCode(t, root, "resource.capability")
	})
}

func TestSecretAndGeneratedStateDetectionDoesNotEchoValues(t *testing.T) {
	secret := "super-secret-token-value"
	root := prepareInstance(t, "single", func(root string) {
		writeTestFile(t, filepath.Join(root, "notes.json"), `{"token":"`+secret+`"}`+"\n")
		writeTestFile(t, filepath.Join(root, ".klokast/plan.json"), "{}\n")
	})
	runGit(t, root, "add", "-f", ".klokast/plan.json")
	report, err := Check(root, testEngine)
	if err != nil {
		t.Fatal(err)
	}
	if !hasCode(report, "secret.raw") || !hasCode(report, "tracked.forbidden") {
		t.Fatalf("missing tracked-content diagnostics: %#v", report.Diagnostics)
	}
	for _, diagnostic := range report.Diagnostics {
		if strings.Contains(diagnostic.Message, secret) {
			t.Fatalf("secret leaked in diagnostic: %#v", diagnostic)
		}
	}
}

func TestTrackedContentLimits(t *testing.T) {
	t.Run("binary", func(t *testing.T) {
		root := prepareInstance(t, "single", func(root string) {
			if err := os.WriteFile(filepath.Join(root, "binary.dat"), []byte{'a', 0, 'b'}, 0o644); err != nil {
				t.Fatal(err)
			}
		})
		requireCode(t, root, "tracked.binary")
	})
	t.Run("size", func(t *testing.T) {
		root := prepareInstance(t, "single", func(root string) {
			if err := os.WriteFile(filepath.Join(root, "large.txt"), []byte(strings.Repeat("a", maximumTrackedFile+1)), 0o644); err != nil {
				t.Fatal(err)
			}
		})
		requireCode(t, root, "tracked.size")
	})
}

func TestCompatibilityYAMLRequiresStringKeys(t *testing.T) {
	_, diagnostics := ParseSafeYAML([]byte("1: value\n"))
	if len(diagnostics) == 0 || diagnostics[0].Code != "yaml.key" {
		t.Fatalf("non-string YAML key was accepted: %#v", diagnostics)
	}
}

func TestSafePathsAndStandaloneRepository(t *testing.T) {
	t.Run("symlink", func(t *testing.T) {
		root := prepareInstance(t, "single", nil)
		outside := filepath.Join(t.TempDir(), "instance.json")
		writeTestFile(t, outside, "{}\n")
		if err := os.Remove(filepath.Join(root, InstancePath)); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(outside, filepath.Join(root, InstancePath)); err != nil {
			t.Fatal(err)
		}
		runGit(t, root, "add", InstancePath)
		requireCode(t, root, "path.symlink")
	})
	t.Run("nested", func(t *testing.T) {
		outer := t.TempDir()
		runGit(t, outer, "init", "-q")
		root := filepath.Join(outer, "instance")
		if err := os.Mkdir(root, 0o755); err != nil {
			t.Fatal(err)
		}
		report, err := Check(root, testEngine)
		if err != nil {
			t.Fatal(err)
		}
		if !hasCode(report, "git.repository") {
			t.Fatalf("missing git.repository: %#v", report.Diagnostics)
		}
	})
}

func TestOperationalFailureForMissingInstance(t *testing.T) {
	if _, err := Check(filepath.Join(t.TempDir(), "missing"), testEngine); err == nil {
		t.Fatal("missing instance did not produce operational failure")
	}
}

func prepareInstance(t *testing.T, fixture string, mutate func(string)) string {
	t.Helper()
	root := t.TempDir()
	for _, support := range []string{"README.md", "AGENTS.md", ".gitignore"} {
		content, err := os.ReadFile(filepath.Join(repositoryRoot(t), "templates", "instance", support))
		if err != nil {
			t.Fatal(err)
		}
		writeTestFile(t, filepath.Join(root, support), string(content))
	}
	source := filepath.Join(repositoryRoot(t), "tests", "fixtures", "contract", "init-single.json")
	if fixture == "two" {
		source = filepath.Join(repositoryRoot(t), "tests", "fixtures", "contract", "valid-two", InstancePath)
	}
	content, err := os.ReadFile(source)
	if err != nil {
		t.Fatal(err)
	}
	writeTestFile(t, filepath.Join(root, InstancePath), string(content))
	writeTestFile(t, filepath.Join(root, LockPath), fmt.Sprintf(`{
  "$schema": "https://raw.githubusercontent.com/klokast/klokast-box/%s/schemas/klokast-lock-v1.schema.json",
  "engine": {
    "commit": "%s",
    "ref": "main",
    "repository": "https://github.com/klokast/klokast-box"
  },
  "schema-version": 1
}
`, testCommit, testCommit))
	if mutate != nil {
		mutate(root)
	}
	runGit(t, root, "init", "-q")
	runGit(t, root, "add", "-A")
	return root
}

func repositoryRoot(t *testing.T) string {
	t.Helper()
	root, err := filepath.Abs(filepath.Join("..", ".."))
	if err != nil {
		t.Fatal(err)
	}
	return root
}

func requireCode(t *testing.T, root, code string) {
	t.Helper()
	report, err := Check(root, testEngine)
	if err != nil {
		t.Fatal(err)
	}
	if !hasCode(report, code) {
		t.Fatalf("missing %s: %#v", code, report.Diagnostics)
	}
}

func hasCode(report Report, code string) bool {
	for _, diagnostic := range report.Diagnostics {
		if diagnostic.Code == code {
			return true
		}
	}
	return false
}

func replaceInFile(t *testing.T, path, old, replacement string) {
	t.Helper()
	content := readTestFile(t, path)
	if strings.Count(content, old) != 1 {
		t.Fatalf("%q does not occur exactly once in %s", old, path)
	}
	writeTestFile(t, path, strings.Replace(content, old, replacement, 1))
}

func mutateInstanceJSON(t *testing.T, root string, mutate func(map[string]any)) {
	t.Helper()
	path := filepath.Join(root, InstancePath)
	var value map[string]any
	if err := json.Unmarshal([]byte(readTestFile(t, path)), &value); err != nil {
		t.Fatal(err)
	}
	mutate(value)
	content, err := json.MarshalIndent(value, "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	writeTestFile(t, path, string(content)+"\n")
}

func readTestFile(t *testing.T, path string) string {
	t.Helper()
	content, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return string(content)
}

func writeTestFile(t *testing.T, path, content string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

func runGit(t *testing.T, root string, args ...string) {
	t.Helper()
	command := exec.Command("git", append([]string{"-C", root}, args...)...)
	command.Env = append(os.Environ(), "GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=/dev/null")
	if output, err := command.CombinedOutput(); err != nil {
		t.Fatalf("git %v: %v: %s", args, err, output)
	}
}

func TestVPNEgressDeclaration(t *testing.T) {
	// The router of the box sends the traffic of every VM to the gateway; a
	// clients list no longer exists. See doc/vpn-egress.md#router-redirection.
	for _, test := range []struct {
		name, code string
		settings   map[string]any
		capability bool
	}{
		{"declared", "", map[string]any{}, true},
		{"removed-clients-list", "schema.invalid", map[string]any{"clients": []string{"boxa-ops"}}, true},
		{"missing-capability", "vpn.configuration", map[string]any{}, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			root := prepareInstance(t, "single", func(root string) {
				mutateInstanceJSON(t, root, func(value map[string]any) {
					box := value["boxes"].(map[string]any)["boxa"].(map[string]any)
					box["vpn-egress"] = test.settings
					if test.capability {
						box["connectivity"] = append(box["connectivity"].([]any), "vpn-wan-egress")
					}
				})
			})
			if test.code != "" {
				requireCode(t, root, test.code)
				return
			}
			report, err := Check(root, testEngine)
			if err != nil || !report.Valid {
				t.Fatalf("gateway rejected: %v %#v", err, report.Diagnostics)
			}
		})
	}
}

func TestVPNEgressSubscriptionReference(t *testing.T) {
	for _, reference := range []string{"family-vpn", "../private", "https://provider/token"} {
		t.Run(reference, func(t *testing.T) {
			root := prepareInstance(t, "single", func(root string) {
				mutateInstanceJSON(t, root, func(value map[string]any) {
					box := value["boxes"].(map[string]any)["boxa"].(map[string]any)
					box["connectivity"] = append(box["connectivity"].([]any), "vpn-wan-egress")
					box["vpn-egress"] = map[string]any{"subscription-ref": reference}
				})
			})
			report, err := Check(root, testEngine)
			if err != nil || report.Valid != (reference == "family-vpn") {
				t.Fatalf("unexpected subscription validation: %v %#v", err, report.Diagnostics)
			}
		})
	}
}
