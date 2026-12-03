package main

import (
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"tailscale.com/feature"
)

func TestRejectsUnsafeInputsBeforeNetworkAccess(t *testing.T) {
	private := filepath.Join(t.TempDir(), "private")
	if err := os.Mkdir(private, 0700); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{
		"../tailscale_1.102.4_amd64.tgz",
		"tailscale_1.102.4_arm64.tgz",
		"tailscale_1.102.4_amd64.tgz.sig",
	} {
		if err := run([]string{"--archive", name, "--directory", private}, io.Discard); err == nil {
			t.Errorf("accepted unsafe archive name %q", name)
		}
	}
	public := filepath.Join(t.TempDir(), "public")
	if err := os.Mkdir(public, 0755); err != nil {
		t.Fatal(err)
	}
	if err := run([]string{"--archive", "tailscale_1.102.4_amd64.tgz", "--directory", public}, io.Discard); err == nil || !strings.Contains(err.Error(), "private directory") {
		t.Fatalf("accepted public output directory: %v", err)
	}
	if err := os.WriteFile(filepath.Join(private, "existing"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err := run([]string{"--archive", "tailscale_1.102.4_amd64.tgz", "--directory", private}, io.Discard); err == nil || !strings.Contains(err.Error(), "empty") {
		t.Fatalf("accepted nonempty output directory: %v", err)
	}
}

func TestArchiveDownloadUsesProxyVariables(t *testing.T) {
	for _, key := range []string{"HTTPS_PROXY", "https_proxy"} {
		t.Setenv(key, "http://127.0.0.1:7890")
	}
	for _, key := range []string{"NO_PROXY", "no_proxy"} {
		t.Setenv(key, "")
	}
	proxy, ok := feature.HookProxyFromEnvironment.GetOk()
	if !ok {
		t.Fatal("the distsign archive transport has no proxy function")
	}
	request, err := http.NewRequest(http.MethodGet, "https://pkgs.tailscale.com/stable/tailscale_1.102.4_amd64.tgz", nil)
	if err != nil {
		t.Fatal(err)
	}
	selected, err := proxy(request)
	if err != nil || selected == nil || selected.String() != "http://127.0.0.1:7890" {
		t.Fatalf("archive download does not use the proxy variables: %v %v", selected, err)
	}
}
