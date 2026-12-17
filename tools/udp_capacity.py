#!/usr/bin/env python3
"""UDP capacity ladder for UE1 -> Server (run on ran with sudo; server must run `serve`).

Offers UDP at increasing rates from netns ue1 to 192.168.56.115:5201, reads the
receiver (server) intervals, and reports goodput and loss for every step.
C_udp(knee)  = highest step whose receiver loss <= LOSS_PCT (default 1%).
C_udp(sat)   = highest median receiver goodput over all steps.
Writes JSON next to this script's output dir and prints values for experiment.json.
No radio / config changes are made.
"""
import argparse, json, statistics, subprocess, sys, time
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument('--dir', choices=('ul', 'dl'), default='ul')
p.add_argument('--rates', default='0.5,1,1.5,2,3,4,6,8', help='offered Mbps, comma separated')
p.add_argument('--seconds', type=int, default=25)
p.add_argument('--trim', type=int, default=5)
p.add_argument('--loss-pct', type=float, default=1.0)
p.add_argument('--repeat', type=int, default=2)
p.add_argument('--host', default='192.168.56.115')
p.add_argument('--port', type=int, default=5201)
p.add_argument('--payload', type=int, default=1448)
p.add_argument('--out', default=str(Path.home() / 'slice-benchmark' / 'udp-capacity'))
a = p.parse_args()

out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
stamp = time.strftime('%Y%m%dT%H%M%S')
steps = []
for rate in [float(x) for x in a.rates.split(',')]:
    runs = []
    for i in range(a.repeat):
        cmd = ['ip', 'netns', 'exec', 'ue1', 'iperf3', '-c', a.host, '-p', str(a.port), '-u',
               '-b', f'{rate}M', '-l', str(a.payload), '-t', str(a.seconds), '-i', '1', '-J', '--get-server-output']
        if a.dir == 'dl':
            cmd.append('-R')
        print(f'offer {rate} Mbps ({i+1}/{a.repeat}) ...', flush=True)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=a.seconds + 40)
        try:
            data = json.loads(r.stdout)
        except Exception:
            print('  iperf3 failed:', r.stderr.strip() or r.stdout[:200]); continue
        recv = data.get('server_output_json') if a.dir == 'ul' else data
        if not isinstance(recv, dict) or recv.get('error') or data.get('error'):
            print('  receiver error:', (recv or {}).get('error') or data.get('error')); continue
        vals, lost, pk = [], 0, 0
        for iv in recv.get('intervals', []):
            s = iv.get('sum', {})
            if s.get('start', -1) < a.trim or s.get('end', 1e9) > a.seconds - a.trim + 1e-6:
                continue
            vals.append(s.get('bits_per_second', 0) / 1e6)
            lost += s.get('lost_packets', 0); pk += s.get('packets', 0)
        if not vals:
            print('  no stable intervals'); continue
        run = {'goodput_mbps': statistics.median(vals), 'loss_pct': 100 * lost / pk if pk else None}
        runs.append(run); print(f'  -> {run["goodput_mbps"]:.3f} Mbps, loss {run["loss_pct"]:.1f}%', flush=True)
        time.sleep(5)
    if runs:
        steps.append({'offered_mbps': rate, 'goodput_mbps': statistics.median(r['goodput_mbps'] for r in runs),
                      'loss_pct': statistics.median(r['loss_pct'] for r in runs), 'runs': runs})

ok = [s for s in steps if s['loss_pct'] is not None and s['loss_pct'] <= a.loss_pct]
res = {'direction': a.dir, 'stamp': stamp, 'params': vars(a), 'steps': steps,
       'c_udp_knee_mbps': max((s['goodput_mbps'] for s in ok), default=None),
       'c_udp_sat_mbps': max((s['goodput_mbps'] for s in steps), default=None)}
f = out / f'udp-capacity-{a.dir}-{stamp}.json'
f.write_text(json.dumps(res, indent=1))
print('\noffered  goodput  loss')
for s in steps:
    print(f'{s["offered_mbps"]:7.2f}  {s["goodput_mbps"]:7.3f}  {s["loss_pct"]:5.1f}%')
print(f'\nC_udp knee (loss <= {a.loss_pct}%): {res["c_udp_knee_mbps"]}')
print(f'C_udp saturation (max goodput): {res["c_udp_sat_mbps"]}')
print('saved', f)
