#!/usr/bin/env bash
# Start one UE, then install its namespace's main-table TUN default route.
set -euo pipefail
binary=${1:?srsue binary required}
config=$(realpath "${2:?UE config required}")
timeout=${3:-90}
[[ $EUID == 0 ]] || { echo "Run through make ue / make ue2 (sudo)." >&2; exit 1; }
[[ $timeout =~ ^[1-9][0-9]*$ ]] || { echo "UE route timeout must be positive seconds" >&2; exit 1; }
mapfile -t gw < <(python3 - "$config" <<'PY'
import configparser, sys
c = configparser.ConfigParser(inline_comment_prefixes=('#', ';'))
with open(sys.argv[1]) as stream:
    c.read_file(stream)
print(c.get('gw', 'netns'))
print(c.get('gw', 'ip_devname'))
PY
)
[[ ${#gw[@]} == 2 ]] || exit 1
ns=${gw[0]}
tun=${gw[1]}
[[ $ns == ue1 || $ns == ue2 ]] || { echo "Expected namespace ue1 or ue2" >&2; exit 1; }
[[ $tun == tun_srsue ]] || { echo "Expected tun_srsue in the dedicated UE namespace" >&2; exit 1; }

# Serialize namespace creation and reject duplicate launchers for this UE.
exec 9>/run/lock/srsran-multi-ue-netns.lock
flock -x 9
if ! ip netns list | awk '{print $1}' | grep -Fxq "$ns"; then
  ip netns add "$ns"
fi
ip -n "$ns" link set lo up
flock -u 9
exec 9>&-
exec 8>"/run/lock/srsran-multi-ue-$ns-$tun.lock"
flock -n 8 || { echo "$ns/$tun is already managed by another UE launcher" >&2; exit 1; }
if ip -n "$ns" link show dev "$tun" >/dev/null 2>&1; then
  echo "$ns/$tun already exists. Stop its old UE before starting this one." >&2
  exit 1
fi

failure=$(mktemp /run/srsran-multi-ue-failure.XXXXXX)
trap 'rm -f "$failure"' EXIT
child=
watcher=
terminate_child() {
  kill -INT "$child" 2>/dev/null || return 0
  for ((i=0;i<30;i++)); do
    kill -0 "$child" 2>/dev/null || return 0
    sleep 0.1
  done
  kill -TERM "$child" 2>/dev/null || true
  for ((i=0;i<20;i++)); do
    kill -0 "$child" 2>/dev/null || return 0
    sleep 0.1
  done
  kill -KILL "$child" 2>/dev/null || true
}
stop_children() {
  trap - INT TERM
  [[ -z $watcher ]] || kill "$watcher" 2>/dev/null || true
  [[ -z $child ]] || terminate_child
}
trap stop_children INT TERM

# Only the UE's GW thread enters netns, keeping RF ZMQ on the host loopback.
"$binary" "$config" <&0 &
child=$!
(
  deadline=$((SECONDS + timeout))
  last_ip=
  while kill -0 "$child" 2>/dev/null; do
    current_ip=$(ip -n "$ns" -4 -o addr show dev "$tun" 2>/dev/null |
      awk '{split($4,a,"/");print a[1];exit}' || true)
    if [[ -n $current_ip && $current_ip != "$last_ip" ]]; then
      # The PDU address is this UE's local address, not a next-hop gateway.
      if ! ip -n "$ns" -4 route replace default dev "$tun" src "$current_ip"; then
        echo "Route setup failed for $ns/$tun." >&2
        echo failed >"$failure"
        terminate_child
        exit 1
      fi
      echo "UE network ready: namespace=$ns TUN=$tun PDU=$current_ip default=dev:$tun"
      last_ip=$current_ip
    elif [[ -z $current_ip ]]; then
      last_ip=
      if (( SECONDS >= deadline )); then
        echo "No PDU IPv4 after $timeout seconds in $ns/$tun. Check UE NAS, CU-CP and Core AMF/SMF logs." >&2
        echo failed >"$failure"
        terminate_child
        exit 1
      fi
    fi
    [[ -z $current_ip ]] || deadline=$((SECONDS + timeout))
    sleep 1
  done
) &
watcher=$!
status=0
wait "$child" || status=$?
if kill -0 "$watcher" 2>/dev/null; then
  kill "$watcher" 2>/dev/null || true
  wait "$watcher" 2>/dev/null || true
else
  wait "$watcher" || status=1
fi
[[ ! -s $failure ]] || status=1
exit "$status"
