// Avibe's web-only implementation of the upstream connection interfaces.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/netip"
	"strconv"
	"strings"
	"time"

	"github.com/cloudflare/cloudflared/connection"
	"github.com/cloudflare/cloudflared/tracing"
	"github.com/cloudflare/cloudflared/tunnelrpc/pogs"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/rs/zerolog"
)

const stamp = "X-Avibe-Connector"

var webOnly = errors.New("web requests only")
var originFailed = errors.New("web request failed")

type connector struct {
	names                          nameTable
	trial                          *launchTrial
	target                         string
	transport                      *http.Transport
	log                            *zerolog.Logger
	requests, failures, unreadable prometheus.Counter
}

func newConnector(origin netip.AddrPort, log *zerolog.Logger, registry prometheus.Registerer) (*connector, error) {
	target := origin.String()
	if _, ok := localEndpoint(target); !ok {
		return nil, errors.New("missing local endpoint")
	}
	network := "tcp4"
	if origin.Addr().Is6() {
		network = "tcp6"
	}
	dialer := &net.Dialer{Timeout: 30 * time.Second, KeepAlive: 30 * time.Second}
	c := &connector{
		log: log, target: target,
		transport: &http.Transport{
			DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
				return dialer.DialContext(ctx, network, target)
			},
			DisableCompression: true, MaxIdleConnsPerHost: 100, IdleConnTimeout: 90 * time.Second,
		},
		requests:   prometheus.NewCounter(prometheus.CounterOpts{Name: "cloudflared_tunnel_total_requests", Help: "Requests handled by this process."}),
		failures:   prometheus.NewCounter(prometheus.CounterOpts{Name: "cloudflared_tunnel_request_errors", Help: "Requests that could not be completed."}),
		unreadable: prometheus.NewCounter(prometheus.CounterOpts{Name: "avibe_connector_unreadable_lists_total", Help: "Unreadable list deliveries to this process."}),
	}
	registry.MustRegister(c.requests, c.failures, c.unreadable)
	return c, nil
}

func (c *connector) GetOriginProxy() (connection.OriginProxy, error) { return c, nil }
func (*connector) GetConfigJSON() ([]byte, error)                    { return nil, webOnly }
func (*connector) ProxyTCP(context.Context, connection.ReadWriteAcker, *connection.TCPRequest) error {
	return webOnly
}

func (c *connector) UpdateConfig(version int32, raw []byte) *pogs.UpdateConfigurationResponse {
	current, err := c.names.replace(version, raw)
	if err == unsupportedService || err == extraFields {
		c.log.Warn().Int32("version", version).Msg(err.Error())
		err = nil
	} else if err != nil {
		c.unreadable.Inc()
		c.log.Warn().Int32("version", version).Msg("Unreadable name list")
	}
	return &pogs.UpdateConfigurationResponse{LastAppliedVersion: current, Err: err}
}

// HTTP/2 carries the revision and list together. QUIC passes them separately.
func (c *connector) UpdateEnvelope(body io.Reader) *pogs.UpdateConfigurationResponse {
	raw, err := io.ReadAll(io.LimitReader(body, maxDocument+1))
	if err == nil && len(raw) <= maxDocument {
		fields, err := object(raw)
		if err == nil {
			if revision, err := strconv.ParseInt(string(fields["version"]), 10, 32); err == nil && revision >= 0 {
				if len(fields) > 2 {
					c.log.Warn().Msg("Additional update fields")
				}
				return c.UpdateConfig(int32(revision), fields["config"])
			}
		}
	}
	return c.UpdateConfig(-1, nil)
}

// This endpoint lives on the process's loopback metrics socket. Return one
// name's state, not the list or the original provider document.
func (c *connector) status(w http.ResponseWriter, r *http.Request) {
	name := canonicalName(r.URL.Query().Get("name"))
	if name == "" {
		w.WriteHeader(400)
		return
	}
	c.names.mu.Lock()
	c.names.reconcile()
	c.names.expire(time.Now())
	_, open := c.names.active[name]
	received, unreadable := c.names.received, c.names.unreadable
	var until int64
	if !c.names.deadline.IsZero() {
		until = c.names.last.Until
	}
	c.names.mu.Unlock()
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(struct {
		Origin     string `json:"origin"`
		Received   bool   `json:"received"`
		Open       bool   `json:"open"`
		Unreadable bool   `json:"unreadable"`
		Until      int64  `json:"validUntil,omitempty"`
		Confirmed  bool   `json:"confirmed"`
	}{"http://" + c.target, received, open, unreadable, until, c.trial.confirm()})
}

func (c *connector) ProxyHTTP(w connection.ResponseWriter, tr *tracing.TracedHTTPRequest, ws bool) (err error) {
	c.requests.Inc()
	defer func() {
		if err != nil {
			c.failures.Inc()
		}
	}()
	life, ok := c.names.lookup(tr.Host)
	if !ok || tr.Method == http.MethodConnect || tr.URL == nil || tr.URL.Opaque != "" || tr.URL.User != nil ||
		(ws && tr.Method != http.MethodGet) || tr.Header.Get(connection.InternalTCPProxySrcHeader) != "" {
		return w.WriteRespHeaders(http.StatusNotFound, make(http.Header))
	}
	ctx, cancel := context.WithCancel(tr.Context())
	defer cancel()
	stop := context.AfterFunc(life, cancel)
	defer stop()
	if life.Err() != nil {
		return w.WriteRespHeaders(http.StatusNotFound, make(http.Header))
	}
	req := tr.Clone(ctx)
	req.RequestURI = ""
	req.URL.Scheme, req.URL.Host = "http", c.target
	req.Trailer = nil
	req.TransferEncoding = nil
	req.Close = false
	for key := range req.Header {
		switch strings.ToLower(key) {
		case "host", "x-forwarded-host", "forwarded", "connection", "upgrade", "proxy-connection", "proxy-authorization", "proxy-authenticate", "keep-alive", "trailer", "transfer-encoding", "te", "cf-trace-id", "uber-trace-id", "cf-int-cloudflared-tracing", strings.ToLower(stamp):
			delete(req.Header, key)
		}
	}
	req.Header.Set(stamp, "1")
	if ws {
		req.Header.Set("Connection", "Upgrade")
		req.Header.Set("Upgrade", "websocket")
		req.Header.Set("Sec-WebSocket-Version", "13")
		req.Body = nil
		req.ContentLength = 0
	}
	resp, err := c.transport.RoundTrip(req)
	if err != nil {
		return originFailed
	}
	defer func() {
		cancel()
		_ = resp.Body.Close()
	}()
	var socket io.ReadWriteCloser
	if resp.StatusCode == http.StatusSwitchingProtocols {
		socket, ok = resp.Body.(io.ReadWriteCloser)
		if !ws || !ok || tr.Body == nil || !strings.EqualFold(resp.Header.Get("Upgrade"), "websocket") {
			return originFailed
		}
	}
	if err := w.WriteRespHeaders(resp.StatusCode, resp.Header.Clone()); err != nil {
		return originFailed
	}
	if socket != nil {
		return bridge(ctx, w, tr.Body, socket)
	}
	if _, err := io.Copy(w, resp.Body); err != nil {
		return originFailed
	}
	for key, values := range resp.Trailer {
		for _, value := range values {
			w.AddTrailer(key, value)
		}
	}
	return nil
}

// An upgraded response is no longer owned by http.Transport. Close the
// socket explicitly on withdrawal, even if neither end is writing.
func bridge(ctx context.Context, w io.Writer, body io.ReadCloser, socket io.ReadWriteCloser) error {
	go func() {
		_, _ = io.Copy(socket, body)
		_ = socket.Close()
	}()
	stop := context.AfterFunc(ctx, func() { _ = socket.Close() })
	defer stop()
	_, _ = io.Copy(w, socket)
	_ = body.Close()
	return nil
}
