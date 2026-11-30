package main

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"tailscale.com/ipn/ipnstate"
	"tailscale.com/types/key"
)

func configLine(t *testing.T, replace map[string]string) []byte {
	t.Helper()
	listen, _ := key.NewNode().MarshalText()
	dial, _ := key.NewNode().MarshalText()
	fields := map[string]string{
		"listen_key": `"` + string(listen) + `"`,
		"dial_key":   `"` + string(dial) + `"`,
		"region_id":  "9",
		"api_token":  `"` + strings.Repeat("ab", 32) + `"`,
	}
	for name, value := range replace {
		fields[name] = value
	}
	parts := []string{}
	for _, name := range []string{"listen_key", "dial_key", "region_id", "api_token"} {
		if value, ok := fields[name]; ok && value != "" {
			parts = append(parts, `"`+name+`":`+value)
		}
	}
	if extra, ok := replace["extra"]; ok {
		parts = append(parts, extra)
	}
	return []byte("{" + strings.Join(parts, ",") + "}\n")
}

func TestParseConfigAcceptsCanonicalKeys(t *testing.T) {
	config, err := parseConfig(configLine(t, nil))
	if err != nil {
		t.Fatal(err)
	}
	if config.RegionID != 9 || config.ListenKey.Public() == config.DialKey.Public() {
		t.Fatalf("unexpected config %+v", config.RegionID)
	}
}

func TestParseConfigRejectsBadInput(t *testing.T) {
	same, _ := key.NewNode().MarshalText()
	cases := map[string]map[string]string{
		"unknown field":   {"extra": `"debug":true`},
		"missing token":   {"api_token": ""},
		"short token":     {"api_token": `"abcd"`},
		"upper token":     {"api_token": `"` + strings.Repeat("AB", 32) + `"`},
		"zero region":     {"region_id": "0"},
		"negative region": {"region_id": "-3"},
		"public as key":   {"listen_key": `"nodekey:` + strings.Repeat("1", 64) + `"`},
		"same keys":       {"listen_key": `"` + string(same) + `"`, "dial_key": `"` + string(same) + `"`},
		"zero key":        {"dial_key": `"privkey:` + strings.Repeat("0", 64) + `"`},
	}
	for name, replace := range cases {
		if _, err := parseConfig(configLine(t, replace)); err == nil {
			t.Errorf("%s: config accepted", name)
		}
	}
	if _, err := parseConfig([]byte(`{"a":1}{"b":2}`)); err == nil {
		t.Error("trailing JSON accepted")
	}
}

func TestParseServicesOnlyAllowsLoopbackTargets(t *testing.T) {
	services, err := parseServices(map[string]string{"7000": "127.0.0.1:8443", "7001": "[::1]:9000"})
	if err != nil || len(services) != 2 || services[7000].Port() != 8443 {
		t.Fatalf("services %v, err %v", services, err)
	}
	for name, raw := range map[string]map[string]string{
		"remote target": {"7000": "192.0.2.10:80"},
		"no port":       {"7000": "127.0.0.1"},
		"zero port":     {"0": "127.0.0.1:80"},
		"leading zero":  {"07000": "127.0.0.1:80"},
		"too large":     {"70000": "127.0.0.1:80"},
		"target port 0": {"7000": "127.0.0.1:0"},
		"hostname":      {"7000": "localhost:80"},
	} {
		if _, err := parseServices(raw); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

func TestClassifyReportsFamilyWithoutAddress(t *testing.T) {
	handshake := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)
	peer := key.NewNode().Public()
	cases := []struct {
		status ipnstate.PeerStatus
		path   string
		family string
	}{
		{ipnstate.PeerStatus{CurAddr: "203.0.113.5:41641", Relay: "sin", LastHandshake: handshake}, "direct", "ipv4"},
		{ipnstate.PeerStatus{CurAddr: "[2001:db8::5]:41641", LastHandshake: handshake}, "direct", "ipv6"},
		{ipnstate.PeerStatus{CurAddr: "[::ffff:203.0.113.5]:41641", LastHandshake: handshake}, "direct", "ipv4"},
		{ipnstate.PeerStatus{Relay: "sin", LastHandshake: handshake}, "derp", ""},
		{ipnstate.PeerStatus{Relay: "sin"}, "idle", ""},
	}
	for _, c := range cases {
		c.status.PublicKey = peer
		got := classify(&c.status)
		if got.Path != c.path || got.Family != c.family {
			t.Errorf("%+v: got %s/%s", c.status.CurAddr, got.Path, got.Family)
		}
		if strings.Contains(got.Key+got.Path+got.Family, "203.0") || strings.Contains(got.Key, "2001") {
			t.Errorf("address leaked into %+v", got)
		}
	}
}

func TestAPIRequiresBearerToken(t *testing.T) {
	api := &API{token: []byte("Bearer " + strings.Repeat("cd", 32))}
	reached := false
	handler := api.authorize(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { reached = true }))
	for _, header := range []string{"", "Bearer " + strings.Repeat("ab", 32), strings.Repeat("cd", 32)} {
		request := httptest.NewRequest(http.MethodGet, "/v1/status", nil)
		if header != "" {
			request.Header.Set("Authorization", header)
		}
		recorder := httptest.NewRecorder()
		handler.ServeHTTP(recorder, request)
		if recorder.Code != http.StatusUnauthorized || reached {
			t.Fatalf("header %q: status %d", header, recorder.Code)
		}
	}
	request := httptest.NewRequest(http.MethodGet, "/v1/status", nil)
	request.Header.Set("Authorization", "Bearer "+strings.Repeat("cd", 32))
	handler.ServeHTTP(httptest.NewRecorder(), request)
	if !reached {
		t.Fatal("valid token rejected")
	}
}

func TestFileDERPMapCacheRoundTrip(t *testing.T) {
	cache := &fileDERPMapCache{path: filepath.Join(t.TempDir(), "derpmap.json")}
	if _, _, _, ok := cache.Get("https://example.invalid/map"); ok {
		t.Fatal("empty cache returned an entry")
	}
	if err := cache.Put("https://example.invalid/map", []byte(`{"Regions":{}}`), `"v1"`); err != nil {
		t.Fatal(err)
	}
	data, etag, stored, ok := cache.Get("https://example.invalid/map")
	if !ok || string(data) != `{"Regions":{}}` || etag != `"v1"` || time.Since(stored) > time.Minute {
		t.Fatalf("got %q %q %v %v", data, etag, stored, ok)
	}
	reopened := &fileDERPMapCache{path: cache.path}
	if _, _, _, ok := reopened.Get("https://example.invalid/map"); !ok {
		t.Fatal("entry did not persist")
	}
}

func TestRunCommands(t *testing.T) {
	var stdout, stderr bytes.Buffer
	if code := run([]string{"--version"}, nil, &stdout, &stderr); code != 0 ||
		stdout.String() != "ratatoss-link version "+Version+"\n" {
		t.Fatalf("version: %d %q", code, stdout.String())
	}
	for _, args := range [][]string{{}, {"listen"}, {"serve", "extra"}} {
		if code := run(args, strings.NewReader(""), &stdout, &stderr); code != 2 {
			t.Errorf("%v: exit %d", args, code)
		}
	}
	stderr.Reset()
	if code := run([]string{"serve"}, strings.NewReader("{\"listen_key\":\"privkey:secret\"}\n"), &stdout, &stderr); code != 2 {
		t.Fatalf("bad config: exit %d", code)
	}
	if strings.Contains(stderr.String(), "secret") {
		t.Fatal("config value echoed to stderr")
	}
}
