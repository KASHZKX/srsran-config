#!/bin/bash
# Usage: sudo [env CMAIN=1.0 CBOTH=1.5 URLLC_KBPS=500 KS="..."] bash tools/run_experiment.sh <policy A|B|C|D> <main|secondary> <reps> [--debug]
#   main      : eMBB = k * C_main, URLLC = probes only             (needs CMAIN=<Mbps>)
#   secondary : eMBB = k * C_both (CBOTH, default 1.5 Mbps), URLLC background = URLLC_KBPS (default 500)
# k defaults to "0 0.25 0.5 0.75 1.0 1.25 1.5" (override with KS); rep is the outer loop.
# The radio for <policy> must already be running and pinned (radio -> prepare -> pin_radio.sh).
# Any failed trial stops the whole run: recover by restarting the whole system by hand, then rerun.
# experiment.json capacity_ul_mbps / urllc_bitrate_kbps are set here and restored on exit.
set -u
P=${1:?policy}; EXP=${2:?main|secondary}; REPS=${3:-1}; DBG=${4:-}
cd "$(dirname "$0")/.." || exit 1
CFG=tools/slice_benchmark/configs/experiment.json
KS=${KS:-"0 0.25 0.5 0.75 1.0 1.25 1.5"}
C_DEFAULT=1.5; CBOTH=${CBOTH:-$C_DEFAULT}; URLLC_KBPS=${URLLC_KBPS:-500}; URLLC_DEFAULT=500
case "$EXP" in
  main)      : "${CMAIN:?set CMAIN=<Mbps>}"; CAP=$CMAIN; EXTRA="" ;;
  secondary) CAP=$CBOTH; EXTRA="--urllc" ;;
  *) echo "experiment must be main or secondary"; exit 1 ;;
esac
setcfg() { sed -i "s/\"capacity_ul_mbps\": [0-9.]*,/\"capacity_ul_mbps\": $1,/; s/\"urllc_bitrate_kbps\": [0-9]*,/\"urllc_bitrate_kbps\": $2,/" "$CFG"; }
trap 'setcfg "$C_DEFAULT" "$URLLC_DEFAULT"; echo "config restored (C=$C_DEFAULT, urllc=${URLLC_DEFAULT}kbps)"' EXIT
setcfg "$CAP" "$URLLC_KBPS"

echo "policy=$P exp=$EXP reps=$REPS C=$CAP urllc=${URLLC_KBPS}kbps ${DBG} start $(date +%T)"
bash tools/pin_radio.sh --status | sort -u
for rep in $(seq 1 "$REPS"); do
  for k in $KS; do
    echo "=== $P $EXP rep $rep k=$k $(date +%T)"
    if ! taskset -c 7 python3 tools/slice-benchmark trial "$P" ul "$k" $EXTRA $DBG; then
      echo "TRIAL FAILED: $P $EXP rep=$rep k=$k $(date +%T). Stopped. Restart the whole system by hand."
      exit 1
    fi
  done
done
echo "done $(date +%T)"
