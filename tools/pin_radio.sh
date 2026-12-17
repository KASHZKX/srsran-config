#!/bin/bash
# Pin running RAN components to dedicated CPUs (ran VM, 8 vCPU). Run with sudo AFTER `radio` is up.
#   odu                 -> CPU 2,3
#   GNU Radio (python)  -> CPU 4
#   ocucp, ocuup, srsue -> CPU 5,6
# CPU 7 is reserved for the measurement tools: run them as
#   sudo taskset -c 7 python3 tools/slice-benchmark trial ...
# CPU 0,1 are left to the OS. Only affinity changes; nothing is restarted.
# Use `--status` to print the current affinity without changing anything.
set -u
status=0; [ "${1:-}" = "--status" ] && status=1
pin() {  # pin <cpus> <pgrep-pattern> <label>
  local cpus=$1 pat=$2 label=$3 pids
  pids=$(pgrep -f "$pat" || true)
  [ -z "$pids" ] && { echo "$label: not running"; return; }
  for p in $pids; do
    if [ $status -eq 1 ]; then
      echo "$label pid=$p: $(taskset -p -c "$p" | sed 's/.*: //')"
    else
      taskset -a -p -c "$cpus" "$p" >/dev/null && echo "$label pid=$p -> CPU $cpus"
    fi
  done
}
pin 2,3 '(^|/)odu( |$)' odu
pin 4   'multi_ue_scenario' gnuradio
pin 5,6 '(^|/)ocucp( |$)' ocucp
pin 5,6 '(^|/)ocuup( |$)' ocuup
pin 5,6 '(^|/)srsue( |$)' srsue
