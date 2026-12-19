# Browser extension connections on the local network

An instance owner can enable **Let the browser extension connect over Wi-Fi** in
**Settings → Service** on a paired instance with the account-linked browser
channel available. Avibe temporarily stores that instance's private IPv4
address and port in a lease so the owner's signed-in extension can find it.
macOS may ask the user to allow incoming connections. The switch is off by
default and does not change the Web UI's address or make other routes available
on the browser listener.

The extension tries same-computer loopback first, then up to two signed LAN
candidates visible only to the owner. It uses ordinary CORS with the exact
extension origin and verifies the instance's pinned Noise identity before
sending account credentials or browser data. It does not request new Chrome
host or site permissions. The extension CSP allows HTTP transport because it
cannot describe RFC 1918 ranges; the dialer accepts only signed, expiring
private IPv4 literals and builds the fixed connection path itself. LAN
addresses are held in memory for dialing, not saved with consent or sent to
the popup.

The listener publishes only addresses that it has bound, rechecks interfaces
and the switch every ten seconds, and renews through the existing registration
every sixty seconds. Removing an address closes only its listener and streams.
If the same instance identity is still available, the extension reconnects and
recovers the existing hold without replaying any in-flight operation. It does
not change paths on a healthy connection just because a new address appears.
Disabling the switch withdraws live LAN candidates and leaves loopback on.
On shutdown, the lease expires by itself, so an outgoing process cannot erase
its replacement's lease during a managed handover.

`local_candidate` and manifest version 1 are unchanged. Old extensions ignore
`lan_candidates`; new extensions accept manifests without it. The runtime
omits the registration field in ordinary use with LAN disabled. Deploy the
account service that accepts `lan_candidates` before allowing the switch, and
disable LAN before an account service rollback. This change does not enable
the browser channel release switch.
