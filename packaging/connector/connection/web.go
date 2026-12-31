//go:build avibe

// Modified by Avibe: the web-only transport uses no datagram sessions.
package connection

import (
	"context"
	"github.com/cloudflare/cloudflared/tunnelrpc/pogs"
)

type DatagramSessionHandler interface {
	Serve(context.Context) error
	pogs.SessionManager
}
