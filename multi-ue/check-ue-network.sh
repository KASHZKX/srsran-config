#!/usr/bin/env bash
# Check both UE namespaces and optionally ping the supplied destinations.
set -uo pipefail
[[ $EUID == 0 ]] || { echo "Run sudo bash check-ue-network.sh [destination ...]" >&2; exit 1; }
date -Is
status=0
for ns in ue1 ue2; do
  echo "=== $ns/tun_srsue ==="
  ip -n "$ns" -4 addr show dev tun_srsue || { status=1; continue; }
  ip -n "$ns" -4 route show || status=1
  source_ip=$(ip -n "$ns" -4 -o addr show dev tun_srsue |
    awk '{split($4,a,"/");print a[1];exit}')
  [[ -n $source_ip ]] || { echo "FAIL $ns has no PDU IPv4"; status=1; continue; }
  route=$(ip -n "$ns" -4 route show default)
  if [[ $route != "default dev tun_srsue "* || $route == *" via "* ]]; then
    echo "FAIL $ns needs a direct TUN default route, got: $route"
    status=1
  fi
  ip -n "$ns" -4 route get 8.8.8.8 || status=1
  # Reachability beyond PDU setup is tested only for explicit destinations.
  for destination in "$@"; do
    ip netns exec "$ns" ping -n -I "$source_ip" -c 3 -W 2 "$destination" || status=1
  done
done
exit "$status"
