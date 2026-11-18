#!/usr/bin/env bash
set -euo pipefail
ns=${1:?namespace ue1 or ue2 required}
destination=${2:?destination required}
[[ $ns == ue1 || $ns == ue2 ]] || { echo "Expected ue1 or ue2" >&2; exit 1; }
source_ip=$(ip -n "$ns" -4 -o addr show dev tun_srsue |
  awk '{split($4,a,"/");print a[1];exit}')
[[ -n $source_ip ]] || { echo "$ns/tun_srsue has no PDU IPv4" >&2; exit 1; }
ip -n "$ns" -4 route get "$destination" from "$source_ip"
exec ip netns exec "$ns" ping -n -I "$source_ip" -c 4 "$destination"
