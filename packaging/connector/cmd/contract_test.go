package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/cloudflare/cloudflared/connection"
	"github.com/cloudflare/cloudflared/features"
	"github.com/cloudflare/cloudflared/tunnelstate"
	"github.com/google/uuid"
	"github.com/rs/zerolog"
)

// The budget starts at snapshot replacement, not at the provider's PUT.
const withdrawalBudget = time.Second

func TestProcessReadings(t *testing.T) {
	log := zerolog.Nop()
	token := connection.TunnelToken{TunnelID: uuid.New(), AccountTag: "fixture", TunnelSecret: []byte("example")}
	encoded, err := token.Encode()
	if err != nil {
		t.Fatal(err)
	}
	values := map[string]string{"TUNNEL_TOKEN": encoded, "AVIBE_CONNECTOR_ORIGIN": "127.0.0.1:5123"}
	getenv := func(key string) string { return values[key] }
	args := []string{"tunnel", "--metrics", "127.0.0.1:10001", "--no-autoupdate", "run"}
	_, origin, config, err := launch(args, getenv, &log)
	if err != nil || origin.String() != values["AVIBE_CONNECTOR_ORIGIN"] {
		t.Fatal("launch contract", err)
	}
	snapshot := config.ClientConfig.ConnectionOptionsSnapshot(nil, 0).ConnectionOptions()
	registered := config.ClientConfig.ConnectorID
	if registered == uuid.Nil || !bytes.Equal(registered[:], snapshot.Client.ClientID) || snapshot.ReplaceExisting {
		t.Fatal("wrong registration")
	}
	allowed := []string{features.FeatureAllowRemoteConfig, features.FeatureSerializedHeaders, features.FeatureQUICSupportEOF}
	if strings.Join(snapshot.Client.Features, ",") != strings.Join(allowed, ",") {
		t.Fatal("unexpected feature set")
	}
	for _, invalid := range [][]string{{"update"}, {"service", "install"}, {"tunnel", "run"}, {"tunnel", "--metrics", "0.0.0.0:10001", "--no-autoupdate", "run"}, append(args, "--config", "test.yml")} {
		if _, _, _, err := launch(invalid, getenv, &log); err == nil {
			t.Fatal("accepted unexpected argument")
		}
	}
	for _, protocol := range []string{"quic", "http2"} {
		values["TUNNEL_TRANSPORT_PROTOCOL"] = protocol
		_, _, cfg, err := launch(args, getenv, &log)
		if err != nil || cfg.ProtocolSelector.Current().String() != protocol {
			t.Fatal("wrong protocol")
		}
	}
	token.Endpoint = "test"
	values["TUNNEL_TOKEN"], _ = token.Encode()
	if _, _, _, err := launch(args, getenv, &log); err == nil {
		t.Fatal("unexpected endpoint")
	}
	c, _ := fixture(t, func(http.ResponseWriter, *http.Request) { t.Error("unexpected origin request") })
	tracker := tunnelstate.NewConnTracker(&log)
	h := c.readings(registered, tracker)
	get := func(path string, status int) string {
		t.Helper()
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest("GET", path, nil))
		if w.Code != status {
			t.Fatal(path, w.Code)
		}
		return w.Body.String()
	}
	for _, path := range []string{"/config", "/debug/pprof/", "/ping", "/host_details"} {
		get(path, 404)
	}
	if !strings.Contains(get("/metrics", 200), "cloudflared_tunnel_ha_connections ") {
		t.Fatal("missing line gauge")
	}
	for count := 0; count <= 4; count++ {
		status := 503
		if count > 0 {
			tracker.OnTunnelEvent(connection.Event{Index: uint8(count - 1), EventType: connection.Connected})
			status = 200
		}
		var data struct {
			ConnectorID uuid.UUID `json:"connectorId"`
			Ready       int       `json:"readyConnections"`
			Status      int       `json:"status"`
		}
		if json.Unmarshal([]byte(get("/ready", status)), &data) != nil || data.ConnectorID != registered || data.Ready != count || data.Status != status {
			t.Fatal("inconsistent ready state", count)
		}
	}
	for step := 0; step <= 2; step++ {
		if step == 1 {
			c.UpdateConfig(1, []byte(firstList))
		}
		if step == 2 {
			c.UpdateConfig(2, []byte(`{"ingress":[{"service":"http_status:404"}]}`))
		}
		var state struct {
			Origin         string
			Received, Open bool
		}
		raw := get("/origin?name=one.example.org", 200)
		if json.Unmarshal([]byte(raw), &state) != nil || state.Origin != "http://"+c.target || state.Received != (step != 0) || state.Open != (step == 1) || strings.Contains(raw, "example.org") {
			t.Fatal("inconsistent name state")
		}
	}
}

func TestListReadings(t *testing.T) {
	c, registry := fixture(t, func(http.ResponseWriter, *http.Request) { t.Fatal("unexpected request") })
	c.names.store = storeFor(t.TempDir(), strings.Repeat("a", 64), "fixture")
	defer c.names.stopTimer()
	check := func(received, open, unreadable, grace bool) {
		t.Helper()
		w := httptest.NewRecorder()
		c.status(w, httptest.NewRequest("GET", "/origin?name=one.example.org", nil))
		var got struct {
			Received, Open, Unreadable bool
			ValidUntil                 int64
		}
		if json.Unmarshal(w.Body.Bytes(), &got) != nil || got.Open != open || got.Received != received || got.Unreadable != unreadable || (got.ValidUntil > 0) != grace {
			t.Fatal("unexpected status", got)
		}
	}
	check(false, false, false, false)
	c.UpdateConfig(1, nil)
	check(false, false, true, false)
	c.UpdateConfig(1, []byte(firstList))
	check(true, true, false, false)
	if response := c.UpdateEnvelope(strings.NewReader(`{"version":2,"config":{}}`)); response.Err == nil || response.LastAppliedVersion != 1 {
		t.Fatal("unexpected acknowledgement")
	}
	check(false, true, true, true)
	c.UpdateConfig(2, []byte(`{"ingress":[{"service":"http_status:404"}]}`))
	check(true, false, false, false)
	series, err := registry.Gather()
	if err != nil {
		t.Fatal(err)
	}
	for _, s := range series {
		if s.GetName() == "avibe_connector_unreadable_lists_total" && s.Metric[0].Counter.GetValue() == 2 {
			return
		}
	}
	t.Fatal("missing unreadable list count")
}

// A status read after a handoff must work without another edge delivery.
func TestOriginAfterHandoff(t *testing.T) {
	c, _ := fixture(t, func(http.ResponseWriter, *http.Request) { t.Error("unexpected request") })
	c.names.store = storeFor(t.TempDir(), strings.Repeat("b", 64), "fixture")
	c.UpdateConfig(7, []byte(firstList))
	one, _ := c.names.lookup("one.example.org")
	two, _ := c.names.lookup("two.example.org")
	peer := testTable(t, c.names.store)
	peer.replace(8, []byte(strings.Replace(firstList, "one.example.org", "new.example.org", 1)))
	w := httptest.NewRecorder()
	c.status(w, httptest.NewRequest("GET", "/origin?name=one.example.org", nil))
	var status struct{ Received, Open bool }
	if w.Code != http.StatusOK || json.Unmarshal(w.Body.Bytes(), &status) != nil || !status.Received || status.Open || one.Err() == nil || two.Err() != nil {
		t.Fatal("handoff missed on status read")
	}
	if _, ok := c.names.lookup("new.example.org"); ok || c.names.applied != 7 {
		t.Fatal("adopted a list from another process")
	}
}

func TestHTTP2Updates(t *testing.T) {
	c, _ := fixture(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get(stamp) != "1" || r.Header.Get("X-Forwarded-Host") != "" {
			t.Error("headers")
		}
		fmt.Fprint(w, "web")
	})
	h := connection.NewHTTP2Connection(nil, c, nil, nil, 0, nil, c.log)
	check := func(host string, expected int) {
		t.Helper()
		r := web(host).Request
		r.Header.Set("X-Forwarded-Host", "alternate.example.org")
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != expected || (expected == 200 && w.Body.String() != "web") {
			t.Fatal(host, w.Code)
		}
	}
	check("one.example.org", 404)
	for _, doc := range []struct {
		raw    string
		status int
	}{{`{"version":1,"new-field":true,"config":` + firstList + `}`, 200}, {`{"version":2,"config":null}`, 404}, {`{"version":3,"config":` + firstList + `}`, 200}, {`{"version":4,"config":`, 404}} {
		req := httptest.NewRequest("POST", "/", strings.NewReader(doc.raw))
		req.Header.Set(connection.InternalUpgradeHeader, connection.ConfigurationUpdate)
		h.ServeHTTP(httptest.NewRecorder(), req)
		check("one.example.org", doc.status)
		check("management.argotunnel.com", 404)
	}
}

type upgradeReply struct {
	reply
	output *io.PipeWriter
}

func (r upgradeReply) Write(p []byte) (int, error) { return r.output.Write(p) }

func TestUpgradeEchoAndWithdrawal(t *testing.T) {
	closed := make(chan struct{})
	c, _ := fixture(t, func(w http.ResponseWriter, r *http.Request) {
		if strings.Join(r.Header.Values(stamp), ",") != "1" || r.Host != "one.example.org" || r.Header.Get("Upgrade") != "websocket" {
			t.Error("upgrade headers")
		}
		sock, rw, err := w.(http.Hijacker).Hijack()
		if err != nil {
			t.Error(err)
			return
		}
		defer sock.Close()
		_ = sock.SetDeadline(time.Now().Add(5 * time.Second))
		fmt.Fprint(rw, "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
		_ = rw.Flush()
		_, _ = io.Copy(sock, rw.Reader)
		close(closed)
	})
	c.UpdateConfig(1, []byte(firstList))
	req := web("one.example.org")
	input, send := io.Pipe()
	defer send.Close()
	defer input.Close()
	receive, output := io.Pipe()
	defer receive.Close()
	defer output.Close()
	req.Body = input
	w := upgradeReply{reply{httptest.NewRecorder()}, output}
	done := make(chan error, 1)
	go func() { done <- c.ProxyHTTP(w, req, true) }()
	echo := make(chan string, 1)
	go func() {
		if _, err := send.Write([]byte("hello")); err != nil {
			return
		}
		data := make([]byte, 5)
		if _, err := io.ReadFull(receive, data); err == nil {
			echo <- string(data)
		}
	}()
	select {
	case data := <-echo:
		if data != "hello" {
			t.Fatal("bad echo")
		}
	case err := <-done:
		t.Fatal("upgrade ended early", err)
	case <-time.After(3 * time.Second):
		t.Fatal("echo timed out")
	}
	c.UpdateConfig(2, []byte(strings.Replace(firstList, "http://127.0.0.1:6000", "http_status:404", 1)))
	deadline := time.After(withdrawalBudget)
	select {
	case <-closed:
	case <-deadline:
		t.Fatal("origin stayed open")
	}
	select {
	case err := <-done:
		if err != nil || w.Code != 101 {
			t.Fatal(w.Code, err)
		}
	case <-deadline:
		t.Fatal("upgrade stayed open")
	}
}
