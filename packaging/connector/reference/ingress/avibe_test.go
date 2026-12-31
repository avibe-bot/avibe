// Run with the unmodified upstream packages only.
package ingress

import (
	"net"
	"testing"
	"time"
)

func TestReferenceTCP(t *testing.T) {
	t.Parallel()
	server, err := net.ListenTCP("tcp4", &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer server.Close()
	if err := server.SetDeadline(time.Now().Add(3 * time.Second)); err != nil {
		t.Fatal(err)
	}
	raw := &rawTCPService{name: ServiceWarpRouting}
	conn, err := raw.EstablishConnection(t.Context(), server.Addr().String(), TestLogger)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	peer, err := server.Accept()
	if err != nil {
		t.Fatal(err)
	}
	peer.Close()
}
