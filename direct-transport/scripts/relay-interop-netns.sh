#!/usr/bin/env bash
# Called under unshare --net: never install rules in the caller's network.
set -euo pipefail
[[ $(readlink /proc/self/ns/net) != "$(readlink /proc/1/ns/net)" ]]
[[ $(ip -o link show | awk -F': ' '{print $2}') = lo ]]
ip link set lo up
# PROBE ONLY, never merged: every packet on lo waits this long (one TCP round trip = twice that).
if [[ -n ${PROBE_DELAY_MS:-} && ${PROBE_DELAY_MS} != 0 ]]; then
  tc qdisc add dev lo root netem delay "${PROBE_DELAY_MS}ms" && echo "NETEM delay=${PROBE_DELAY_MS}ms on lo" || echo "NETEM UNAVAILABLE"
fi
for fw in iptables ip6tables; do
  "$fw" -N LOOKUP
  "$fw" -A LOOKUP -j DROP
  for proto in tcp udp; do "$fw" -A OUTPUT -p "$proto" --dport 53 -j LOOKUP; done
  # PROBE ONLY, never merged: the local way on lo beside the relay.
  if [[ -n ${PROBE_LO_UDP:-} ]]; then "$fw" -A OUTPUT -o lo -p udp -j ACCEPT; fi
  "$fw" -A OUTPUT -p udp -j DROP
  "$fw" -A OUTPUT -o lo -p tcp -j ACCEPT
  "$fw" -P OUTPUT DROP
done
# Only the firewall setup needs privilege. Neither the peers nor the fixture
# can change the namespace policy, and there is no external interface/route.
repo=$1; shift
# A nested sudo tries to resolve the runner hostname. Use numeric IDs so
# dropping privileges does not itself issue DNS requests inside the fixture.
[[ ${SUDO_UID:?} != 0 && ${SUDO_GID:?} != 0 ]]
setpriv --reuid="$SUDO_UID" --regid="$SUDO_GID" --clear-groups --no-new-privs \
  env -i PATH=/usr/bin:/bin HOME="$PWD" PYTHONPATH="$repo" \
  "$@" "$repo/direct-transport/tests/support/${PROBE_DRIVER:-relay_driver.py}" "$TEST_EXE" "$RELAY_EXE" ${PROBE_DRIVER:+"${PROBE_DELAY_MS:-0}" "${PROBE_LO_UDP:-}"}
for fw in iptables ip6tables; do
  counters=$("$fw" -nvxL LOOKUP)
  printf '%s lookup counters:\n%s\n' "$fw" "$counters"
  awk '$3=="DROP" { found=1; if ($1!=0) exit 1 } END { if (!found) exit 1 }' <<<"$counters"
done
