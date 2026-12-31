//go:build avibe

// Modified by Avibe for the web connector.
package supervisor

import (
	"context"
	"errors"
	"net"
	"time"

	"github.com/cloudflare/cloudflared/tunnelrpc/pogs"
	"github.com/google/uuid"
)

type webSessions struct{}

var errWebOnly = errors.New("web requests only")

func (webSessions) Serve(ctx context.Context) error { <-ctx.Done(); return ctx.Err() }
func (webSessions) RegisterUdpSession(context.Context, uuid.UUID, net.IP, uint16, time.Duration, string) (*pogs.RegisterUdpSessionResponse, error) {
	return nil, errWebOnly
}
func (webSessions) UnregisterUdpSession(context.Context, uuid.UUID, string) error { return errWebOnly }
