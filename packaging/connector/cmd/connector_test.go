package main

import (
	"bufio"
	"context"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"strings"
	"testing"
	"time"

	"github.com/cloudflare/cloudflared/tracing"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/rs/zerolog"
)

type reply struct{ *httptest.ResponseRecorder }

func (r reply) WriteRespHeaders(code int, h http.Header) error { r.WriteHeader(code); return nil }
func (r reply) AddTrailer(string, string)                      {}
func (r reply) Hijack() (net.Conn, *bufio.ReadWriter, error)   { return nil, nil, webOnly }

func fixture(t *testing.T, handler http.HandlerFunc) (*connector, *prometheus.Registry) {
	t.Helper()
	server := httptest.NewServer(handler)
	t.Cleanup(server.Close)
	addr := netip.MustParseAddrPort(server.Listener.Addr().String())
	log := zerolog.Nop()
	registry := prometheus.NewRegistry()
	c, err := newConnector(addr, &log, registry)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(c.transport.CloseIdleConnections)
	return c, registry
}

func web(name string) *tracing.TracedHTTPRequest {
	r := httptest.NewRequest("GET", "https://service.example.org/demo", nil)
	r.Host = name
	r.Header.Add(stamp, "incoming")
	r.Header.Add(stamp, "second")
	r.Header.Set("Connection", stamp)
	return &tracing.TracedHTTPRequest{Request: r}
}

func TestSingleLocalAddress(t *testing.T) {
	for _, value := range []string{"127.0.0.1:5123", "127.2.4.9:1", "[::1]:65535"} {
		addr, ok := localEndpoint(value)
		if !ok || addr.String() != value {
			t.Fatal("missing local address", value)
		}
	}
	for _, value := range []string{"", "localhost:5123", "127.1:5123", "127.0.0.01:5123", "127.0.0.1:0", "127.0.0.1:005123", "127.0.0.1:65536", "[::1%en0]:5123", "[::ffff:127.0.0.1]:5123", "[::127.0.0.1]:5123", "[::]:5123", "192.0.2.5:5123", "http://127.0.0.1:5123"} {
		if _, ok := localEndpoint(value); ok {
			t.Errorf("unexpected local address: %s", value)
		}
	}
}

func TestIPv6WebRequest(t *testing.T) {
	listener, err := net.Listen("tcp6", "[::1]:0")
	if err != nil {
		t.Skip("no IPv6 loopback")
	}
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get(stamp) != "1" || r.Host != "one.example.org" {
			t.Error("unexpected origin headers")
		}
		fmt.Fprint(w, "IPv6")
	}))
	server.Listener.Close()
	server.Listener = listener
	server.Start()
	defer server.Close()
	log := zerolog.Nop()
	c, err := newConnector(netip.MustParseAddrPort(listener.Addr().String()), &log, prometheus.NewRegistry())
	if err != nil {
		t.Fatal(err)
	}
	defer c.transport.CloseIdleConnections()
	c.UpdateConfig(1, []byte(firstList))
	w := reply{httptest.NewRecorder()}
	if err := c.ProxyHTTP(w, web("one.example.org"), false); err != nil || w.Body.String() != "IPv6" {
		t.Fatal(w.Code, err)
	}
}

func TestAvibeTransport(t *testing.T) {
	t.Setenv("HTTP_PROXY", "http://127.0.0.1:1")
	c, registry := fixture(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Host != "one.example.org" || r.URL.Path != "/demo" || strings.Join(r.Header.Values(stamp), ",") != "1" {
			t.Errorf("unexpected origin request")
		}
		fmt.Fprint(w, "first")
	})
	check := func(host string, code int, body string) {
		t.Helper()
		w := reply{httptest.NewRecorder()}
		if err := c.ProxyHTTP(w, web(host), false); err != nil || w.Code != code || w.Body.String() != body {
			t.Fatal(w.Code, w.Body.String(), err)
		}
	}
	check("one.example.org", 404, "")
	if resp := c.UpdateConfig(1, []byte(firstList)); resp.Err != nil {
		t.Fatal(resp.Err)
	}
	check("one.example.org", 200, "first")
	check("missing.example.org", 404, "")
	if err := c.ProxyTCP(context.Background(), nil, nil); err == nil {
		t.Fatal("expected refusal")
	}
	if raw, err := c.GetConfigJSON(); raw != nil || err == nil {
		t.Fatal("unexpected document")
	}
	if resp := c.UpdateEnvelope(strings.NewReader(`{"version":2,"config":` + strings.Replace(firstList, "http://127.0.0.1:6000", "http_status:404", 1) + `}`)); resp.Err != nil || resp.LastAppliedVersion != 2 {
		t.Fatal(resp)
	}
	check("one.example.org", 404, "")
	c.UpdateConfig(3, []byte(firstList))
	check("one.example.org", 200, "first")
	if resp := c.UpdateEnvelope(strings.NewReader(`{"version":4,`)); resp.Err == nil {
		t.Fatal("accepted malformed envelope")
	}
	check("one.example.org", 404, "")
	totals, err := registry.Gather()
	if err != nil {
		t.Fatal(err)
	}
	for _, series := range totals {
		if series.GetName() == "cloudflared_tunnel_total_requests" && series.Metric[0].Counter.GetValue() == 6 {
			return
		}
	}
	t.Fatal("missing process counter")
}

func TestAvibeStreamWithdrawal(t *testing.T) {
	started := make(chan struct{})
	c, _ := fixture(t, func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(200)
		w.(http.Flusher).Flush()
		close(started)
		select {
		case <-r.Context().Done():
		case <-time.After(5 * time.Second):
			t.Error("origin still open")
		}
	})
	c.UpdateConfig(1, []byte(firstList))
	done := make(chan struct{})
	go func() {
		defer close(done)
		_ = c.ProxyHTTP(reply{httptest.NewRecorder()}, web("one.example.org"), false)
	}()
	select {
	case <-started:
	case <-time.After(3 * time.Second):
		t.Fatal("origin did not receive request")
	}
	c.UpdateConfig(2, []byte(strings.Replace(firstList, "http://127.0.0.1:6000", "http_status:404", 1)))
	select {
	case <-done:
	case <-time.After(withdrawalBudget):
		t.Fatal("stream still open")
	}
}
