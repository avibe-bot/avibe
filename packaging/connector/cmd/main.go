// A smaller connector of our own, built from the same source.
package main

import (
	"context"
	"crypto/tls"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/netip"
	"os"
	"os/signal"
	"runtime"
	"strings"
	"syscall"
	"time"

	"github.com/cloudflare/cloudflared/client"
	"github.com/cloudflare/cloudflared/connection"
	"github.com/cloudflare/cloudflared/edgediscovery/allregions"
	"github.com/cloudflare/cloudflared/features"
	"github.com/cloudflare/cloudflared/metrics"
	cfsignal "github.com/cloudflare/cloudflared/signal"
	"github.com/cloudflare/cloudflared/supervisor"
	"github.com/cloudflare/cloudflared/tlsconfig"
	"github.com/cloudflare/cloudflared/tunnelstate"
	"github.com/google/uuid"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"github.com/rs/zerolog"
)

var version = "development"
var badSettings = errors.New("invalid connector settings")

type webFeatures struct{}

func (webFeatures) Snapshot() features.FeatureSnapshot {
	return features.FeatureSnapshot{FeaturesList: []string{
		features.FeatureAllowRemoteConfig, features.FeatureSerializedHeaders, features.FeatureQUICSupportEOF,
	}, PostQuantum: features.PostQuantumPrefer}
}

func localEndpoint(value string) (netip.AddrPort, bool) {
	addr, err := netip.ParseAddrPort(value)
	ip := addr.Addr()
	return addr, err == nil && ip.IsLoopback() && !ip.Is4In6() && ip.Zone() == "" && addr.Port() > 0 && addr.String() == value
}

func launch(args []string, getenv func(string) string, log *zerolog.Logger) (netip.AddrPort, netip.AddrPort, *supervisor.TunnelConfig, error) {
	var zero netip.AddrPort
	if len(args) != 5 || args[0] != "tunnel" || args[1] != "--metrics" || args[3] != "--no-autoupdate" || args[4] != "run" {
		return zero, zero, nil, badSettings
	}
	addr, err := netip.ParseAddrPort(args[2])
	if err != nil || addr.String() != args[2] || addr.Addr() != netip.MustParseAddr("127.0.0.1") || addr.Port() == 0 {
		return zero, zero, nil, badSettings
	}
	origin, ok := localEndpoint(getenv("AVIBE_CONNECTOR_ORIGIN"))
	if !ok || origin.Port() == addr.Port() {
		return zero, zero, nil, badSettings
	}
	raw, err := base64.StdEncoding.DecodeString(getenv("TUNNEL_TOKEN"))
	var token connection.TunnelToken
	if err != nil || json.Unmarshal(raw, &token) != nil || token.TunnelID == uuid.Nil || strings.TrimSpace(token.AccountTag) == "" || len(token.TunnelSecret) == 0 || token.Endpoint != "" {
		return zero, zero, nil, badSettings
	}
	protocol := getenv("TUNNEL_TRANSPORT_PROTOCOL")
	if protocol == "" {
		protocol = connection.AutoSelectFlag
	}
	proto, err := connection.NewProtocolSelector(protocol, log)
	if err != nil {
		return zero, zero, nil, badSettings
	}
	family := allregions.Auto
	switch getenv("TUNNEL_EDGE_IP_VERSION") {
	case "auto", "":
	case "4":
		family = allregions.IPv4Only
	case "6":
		family = allregions.IPv6Only
	default:
		return zero, zero, nil, badSettings
	}
	var bind net.IP
	if local := getenv("TUNNEL_EDGE_BIND_ADDRESS"); local != "" {
		bind = net.ParseIP(local)
		if bind == nil {
			return zero, zero, nil, badSettings
		}
		if bind.To4() != nil {
			family = allregions.IPv4Only
		} else {
			family = allregions.IPv6Only
		}
	}
	registration, err := client.NewConfig(version, runtime.GOOS+"_"+runtime.GOARCH, webFeatures{})
	if err != nil {
		return zero, zero, nil, badSettings
	}
	tlsConfigs := make(map[connection.Protocol]*tls.Config)
	for _, p := range connection.ProtocolList {
		settings := p.TLSSettings()
		if settings == nil {
			return zero, zero, nil, badSettings
		}
		cfg, err := tlsconfig.CreateTunnelConfig("", settings.ServerName)
		if err != nil {
			return zero, zero, nil, badSettings
		}
		if len(settings.NextProtos) > 0 {
			cfg.NextProtos = settings.NextProtos
		}
		tlsConfigs[p] = cfg
	}
	return addr, origin, &supervisor.TunnelConfig{
		ClientConfig: registration, GracePeriod: 30 * time.Second, EdgeIPVersion: family, EdgeBindAddr: bind,
		HAConnections: 4, Log: log, ReportedVersion: version, Retries: 5, MaxEdgeAddrRetries: 8,
		NamedTunnel:      &connection.TunnelProperties{Credentials: token.Credentials()},
		ProtocolSelector: proto, EdgeTLSConfigs: tlsConfigs, RPCTimeout: 5 * time.Second,
		QUICConnectionLevelFlowControlLimit: 30 << 20, QUICStreamLevelFlowControlLimit: 6 << 20,
	}, nil
}

func (c *connector) readings(id uuid.UUID, tracker *tunnelstate.ConnTracker) http.Handler {
	mux := http.NewServeMux()
	mux.Handle("GET /ready", metrics.NewReadyServer(id, tracker))
	mux.Handle("GET /metrics", promhttp.Handler())
	mux.HandleFunc("GET /origin", c.status)
	return mux
}

func run(args []string) error {
	trial, err := newTrial(os.Getenv("AVIBE_CONNECTOR_RECORD"), os.Getenv("AVIBE_CONNECTOR_TRIAL"))
	if err != nil {
		return err
	}
	if trial != nil {
		deadline := time.AfterFunc(trialLimit, func() {
			if trial.expire() {
				os.Exit(1)
			}
		})
		defer deadline.Stop()
	}
	log := zerolog.New(os.Stderr).Level(zerolog.InfoLevel).With().Timestamp().Logger()
	addr, origin, config, err := launch(args, os.Getenv, &log)
	if err != nil {
		return err
	}
	_ = os.Unsetenv("TUNNEL_TOKEN")
	listener, err := net.ListenTCP("tcp4", net.TCPAddrFromAddrPort(addr))
	if err != nil {
		return errors.New("metrics unavailable")
	}
	defer listener.Close()
	c, err := newConnector(origin, &log, prometheus.DefaultRegisterer)
	if err != nil {
		return err
	}
	c.trial = trial
	c.names.store = storeFor(os.Getenv("AVIBE_CONNECTOR_STATE"), os.Getenv("AVIBE_CONNECTOR_PAIRING"), config.NamedTunnel.Credentials.TunnelID.String())
	config.Observer = connection.NewObserver(&log)
	tracker := tunnelstate.NewConnTracker(&log)
	config.Observer.RegisterSink(tracker)
	srv := http.Server{Handler: c.readings(config.ClientConfig.ConnectorID, tracker), ReadHeaderTimeout: 5 * time.Second, IdleTimeout: 30 * time.Second, WriteTimeout: 10 * time.Second}
	defer srv.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() {
		if err := srv.Serve(listener); !errors.Is(err, http.ErrServerClosed) {
			cancel()
		}
	}()
	quit, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	go func() {
		select {
		case <-quit.Done():
		case <-ctx.Done():
			return
		}
		select {
		case <-time.After(config.GracePeriod):
			cancel()
		case <-ctx.Done():
		}
	}()
	return supervisor.StartTunnelDaemon(ctx, config, c, cfsignal.New(make(chan struct{})), quit.Done())
}

func main() {
	if len(os.Args) == 2 && os.Args[1] == "--version" {
		fmt.Printf("cloudflared version %s (Avibe)\n", version)
		return
	}
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "Connector stopped")
		os.Exit(1)
	}
}
