#!/usr/bin/env python3
"""Extract per-trial metrics from one `radio --debug` directory and its trial exports.

Usage (ran):
  sudo python3 tools/extract_debug.py <radio-dir> [--exports ~/slice-benchmark/exports]
                                      [--out ~/three-group/metrics.csv] [--block LABEL]

For every trial whose run id time lies inside the DU log, writes one row per trial
(appending to --out) with:
  * probes/iperf in the analysis window (measurement 10-40 s): URLLC/eMBB RTT p50/p95/p99,
    response rate, p99 with timeouts counted as 5000 ms, receiver Mbps and loss;
  * DU log in the window (trial id time +11 to +41 s): per UE PRB/s, PRB share of used PRBs
    and of the whole cell (52 PRB x slots), grants/s, PRB per grant, B/PRB, CRC failure,
    PUSCH SINR, UL MCS, SNR and OLLA offset (METRICS), simulated-time ratio (wall s per 1000 slots);
  * the DU's UL OLLA limit (pusch olla_max_snr_offset, default 5 dB);
  * RLC anomaly counts in each UE log, in the window and over the whole radio run.
It only reads logs. Raw logs can be deleted afterwards; the CSV is what the analysis uses.
"""
import argparse
import csv
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import statistics

CELL_PRBS = 52
WINDOW = (10.0, 40.0)          # measurement seconds (probes / iperf)
DU_OFFSET = (11.0, 41.0)       # seconds after the trial id time (DU / UE logs)
PROBE_HZ = 25
TIMEOUT_MS = 5000.0
RLC_PATTERNS = {
    'invalid_length': 'invalid length',
    'outside_tx_window': 'outside the tx_window',
    'no_segment_for_nack': 'Could not find segment',
    'corrupt_retx': 'corrupt retx',
}

TS = re.compile(r'^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+)')
GRANT = re.compile(r'UL: ue=(\d+) rnti=(0x[0-9a-f]+) h_id=\d+ ss_id=\d+ rb=\[(\d+)\.\.(\d+)\) '
                   r'newtx=(true|false) rv=\d+ tbs=(\d+)')
PUSCH = re.compile(r'PUSCH: rnti=(0x[0-9a-f]+) .*?tbs=(\d+) crc=(OK|KO) .*?sinr=(-?[\d.]+)dB')
UE_METRICS = re.compile(r'Scheduler UE ue=\d+ pci=\d+ rnti=(0x[0-9a-f]+) metrics: .*?'
                        r'pusch_snr_db=(-?[\d.]+|ovl|n/a).*? ul_mcs=(\d+)')
CELL_METRICS = 'MAC cell pci=1 metrics: '
OLLA = re.compile(r' ul_olla=(-?[\d.]+)')
OLLA_DEFAULT_MAX_DB = 5.0   # OCUDU default pusch olla_max_snr_offset
GATEWAY = re.compile(r'Found F1-U default gateway for DRB\. sst: (\d+)')
F1U_UE = re.compile(r'\[DU-F1-U \] \[I\] ue=(\d+) DRB1 ')
RUN_TIME = re.compile(r'-(\d{8}T\d{6})Z-')


def ts(line):
    m = TS.match(line)
    return dt.datetime.fromisoformat(m.group(1)).timestamp() if m else None


def run_time(name):
    m = RUN_TIME.search(name)
    return dt.datetime.strptime(m.group(1), '%Y%m%dT%H%M%S').replace(
        tzinfo=dt.timezone.utc).timestamp() if m else None


def pct(values, q):
    if not values:
        return None
    values = sorted(values)
    k = (len(values) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def mean(values):
    return statistics.fmean(values) if values else None


def sd(values):
    return statistics.pstdev(values) if len(values) > 1 else None


def local_ts(epoch):
    """DU/UE logs use the VM's local time without a zone; the VM runs in UTC."""
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).replace(tzinfo=None).timestamp()


# ---------- trial exports ----------
def probes(report_dir, name):
    path = report_dir / f'rtt-{name}.csv'
    if not path.exists():
        return {f'{name}_{k}': None for k in ('rtt_p50_ms', 'rtt_p95_ms', 'rtt_p99_ms', 'probes_sent',
                                               'response_rate', 'rtt_p99_with_timeouts_ms')}
    lo, hi = (int(t * PROBE_HZ) for t in WINDOW)
    rtts, sent = [], 0
    with path.open() as f:
        for row in csv.DictReader(f):
            seq = int(row['seq'])
            if lo <= seq < hi:
                sent += 1
                if row['rtt_ms'] not in ('non', '', None):
                    rtts.append(float(row['rtt_ms']))
    with_timeouts = rtts + [TIMEOUT_MS] * (sent - len(rtts))
    return {f'{name}_rtt_p50_ms': pct(rtts, .5), f'{name}_rtt_p95_ms': pct(rtts, .95),
            f'{name}_rtt_p99_ms': pct(rtts, .99), f'{name}_probes_sent': sent,
            f'{name}_response_rate': len(rtts) / sent if sent else None,
            f'{name}_rtt_p99_with_timeouts_ms': pct(with_timeouts, .99)}


IPERF = re.compile(r'\]\s+([\d.]+)-([\d.]+)\s+sec\s+([\d.]+)\s+(\w?Bytes)\s+([\d.]+)\s+(\w?bits)/sec'
                   r'.*?(\d+)/(\d+)\s+\(')


def iperf(report_dir, name, offset):
    path = report_dir / f'iperf-{name}.txt'
    if not path.exists():
        return {f'{name}_rx_mbps': None, f'{name}_loss_pct': None, f'{name}_iperf_window_s': None}
    lo, hi = WINDOW[0] + offset, WINDOW[1] + offset
    bits = lost = total = 0
    seconds = 0.0
    scale = {'Bytes': 1, 'KBytes': 1024, 'MBytes': 1024 ** 2, 'GBytes': 1024 ** 3}
    for line in path.read_text(errors='replace').splitlines():
        m = IPERF.search(line)
        if not m or 'receiver' in line or 'sender' in line:
            continue
        start, end = float(m.group(1)), float(m.group(2))
        if end - start > 1.01 or not (lo - 0.5 <= start and end <= hi + 0.5):
            continue
        bits += float(m.group(3)) * scale.get(m.group(4), 1) * 8
        lost += int(m.group(7))
        total += int(m.group(8))
        seconds += end - start
    return {f'{name}_rx_mbps': bits / seconds / 1e6 if seconds else None,
            f'{name}_loss_pct': 100 * lost / total if total else None,
            f'{name}_iperf_window_s': seconds}


def trial_row(report_dir):
    summary = json.loads((report_dir / 'summary.json').read_text())['reports'][0]
    m = summary['manifest']
    cov = m.get('background_coverage') or {}
    embb_offset = 0.0
    if cov.get('measure_start_mono_ns') and cov.get('earliest_start_mono_ns'):
        embb_offset = (cov['measure_start_mono_ns'] - cov['earliest_start_mono_ns']) / 1e9
    timing = m.get('urllc_timing') or {}
    urllc_offset = 0.0
    if timing.get('start_mono_ns') and cov.get('measure_start_mono_ns'):
        urllc_offset = (cov['measure_start_mono_ns'] - timing['start_mono_ns']) / 1e9
    bg = m.get('urllc_background') or {}
    row = {'run': m['run'], 'policy': m['policy'], 'embb_offered_mbps': m.get('offered_mbps'),
           'urllc_bg_kbps': (bg.get('bitrate_bps') or 0) / 1000,
           'valid_for_comparison': summary.get('valid_for_comparison'),
           'embb_iperf_offset_s': round(embb_offset, 3), 'urllc_iperf_offset_s': round(urllc_offset, 3)}
    for name in ('urllc', 'embb'):
        row.update(probes(report_dir, name))
    row.update(iperf(report_dir, 'embb', embb_offset))
    row.update(iperf(report_dir, 'urllc', urllc_offset))
    return row


# ---------- DU / UE logs ----------
def slice_map(du_log):
    """DU UE index -> sst, from the F1-U setup lines (needs debug-level DU log)."""
    mapping, pending = {}, None
    with du_log.open(errors='replace') as f:
        for n, line in enumerate(f):
            g = GATEWAY.search(line)
            if g:
                pending = int(g.group(1))
                continue
            u = F1U_UE.search(line)
            if u and pending is not None:
                mapping[int(u.group(1))] = pending
                pending = None
            if len(mapping) >= 2 or n > 200000:
                break
    return mapping


def du_window(du_log, windows, ue_sst):
    """One pass over the DU log; accumulate stats for every (trial) window."""
    acc = {w: {'grants': {}, 'pusch': {}, 'metrics': {}, 'cells': []} for w in windows}
    rnti_sst = {}
    order = sorted(windows)
    with du_log.open(errors='replace') as f:
        for line in f:
            t = ts(line)
            if t is None:
                continue
            hit = None
            for w in order:
                if w[0] <= t < w[1]:
                    hit = w
                    break
            if 'UL: ue=' in line:
                for g in GRANT.finditer(line):
                    ue, rnti = int(g.group(1)), g.group(2)
                    if ue in ue_sst:
                        rnti_sst[rnti] = ue_sst[ue]
                    if hit:
                        prbs = int(g.group(4)) - int(g.group(3))
                        d = acc[hit]['grants'].setdefault(rnti, {'n': 0, 'prb': [], 'tbs': 0, 'newtx': 0,
                                                                  'new_tbs': 0})
                        d['n'] += 1
                        d['prb'].append(prbs)
                        d['tbs'] += int(g.group(6))
                        if g.group(5) == 'true':
                            d['newtx'] += 1
                            d['new_tbs'] += int(g.group(6))
            elif hit is None:
                continue
            elif 'PUSCH: rnti=' in line:
                p = PUSCH.search(line)
                if p:
                    d = acc[hit]['pusch'].setdefault(p.group(1), {'ok': 0, 'ko': 0, 'sinr': []})
                    d['ok' if p.group(3) == 'OK' else 'ko'] += 1
                    d['sinr'].append(float(p.group(4)))
            elif 'Scheduler UE' in line:
                u = UE_METRICS.search(line)
                if u:
                    d = acc[hit]['metrics'].setdefault(u.group(1), {'mcs': [], 'snr': [], 'olla': []})
                    d['mcs'].append(int(u.group(3)))
                    o = OLLA.search(line)
                    if o:
                        d['olla'].append(float(o.group(1)))
                    if u.group(2) not in ('ovl', 'n/a'):
                        d['snr'].append(float(u.group(2)))
            elif CELL_METRICS in line:
                n = re.search(r'nof_slots=(\d+)', line)
                acc[hit]['cells'].append((t, int(n.group(1)) if n else None))
    return acc, rnti_sst


def du_metrics(a, rnti_sst, seconds, olla_clamp_db):
    out = {}
    cells = a['cells']
    gaps = [(t2 - t1) / (n2 / 1000) for (t1, _), (t2, n2) in zip(cells, cells[1:]) if n2]
    ratio = mean(gaps)  # wall seconds per 1000 slots (= per simulated second)
    out['wall_s_per_1000_slots'] = ratio
    sim_seconds = seconds / ratio if ratio else None
    used_total = sum(sum(g['prb']) for g in a['grants'].values())
    roles = {}
    for rnti, sst in rnti_sst.items():
        roles[{1: 'embb', 2: 'urllc'}.get(sst, f'sst{sst}')] = rnti
    for role in ('embb', 'urllc'):
        rnti = roles.get(role)
        out[f'{role}_rnti'] = rnti
        g = a['grants'].get(rnti, {'n': 0, 'prb': [], 'tbs': 0, 'newtx': 0, 'new_tbs': 0})
        prb = sum(g['prb'])
        p = a['pusch'].get(rnti, {'ok': 0, 'ko': 0, 'sinr': []})
        mt = a['metrics'].get(rnti, {'mcs': [], 'snr': [], 'olla': []})
        out.update({
            f'{role}_prb_per_s': prb / seconds,
            f'{role}_prb_share_used': prb / used_total if used_total else None,
            f'{role}_prb_share_cell': prb / (CELL_PRBS * 1000 * sim_seconds) if sim_seconds else None,
            f'{role}_grants_per_s': g['n'] / seconds,
            f'{role}_prb_per_grant_mean': mean(g['prb']),
            f'{role}_prb_per_grant_p50': pct(g['prb'], .5),
            f'{role}_prb_per_grant_p95': pct(g['prb'], .95),
            f'{role}_newtx_ratio': g['newtx'] / g['n'] if g['n'] else None,
            f'{role}_tx_mbps_incl_retx': g['tbs'] * 8 / seconds / 1e6,
            f'{role}_newtx_mbps': g['new_tbs'] * 8 / seconds / 1e6,
            f'{role}_bytes_per_prb': g['tbs'] / prb if prb else None,
            f'{role}_crc_fail_rate': p['ko'] / (p['ok'] + p['ko']) if p['ok'] + p['ko'] else None,
            f'{role}_pusch_sinr_db_mean': mean(p['sinr']),
            f'{role}_ul_mcs_mean': mean(mt['mcs']),
            f'{role}_ul_mcs_sd': sd(mt['mcs']),
            f'{role}_pusch_snr_db_mean': mean(mt['snr']),
            f'{role}_ul_olla_db_mean': mean(mt['olla']),
            f'{role}_ul_olla_at_clamp_frac': (sum(o <= olla_clamp_db for o in mt['olla']) / len(mt['olla'])
                                              if mt['olla'] else None),
        })
    return out


def rlc_counts(ue_log, windows):
    counts = {w: {k: 0 for k in RLC_PATTERNS} for w in windows}
    total = {k: 0 for k in RLC_PATTERNS}
    if not ue_log.exists():
        return counts, total
    with ue_log.open(errors='replace') as f:
        for line in f:
            keys = [k for k, s in RLC_PATTERNS.items() if s in line]
            if not keys:
                continue
            t = ts(line)
            for k in keys:
                total[k] += 1
                for w in windows:
                    if t is not None and w[0] <= t < w[1]:
                        counts[w][k] += 1
    return counts, total


def srsue_build(ue_log):
    if not ue_log.exists():
        return None
    with ue_log.open(errors='replace') as f:
        for n, line in enumerate(f):
            m = re.search(r'Built in \w+ mode using commit (\w+) on branch (\S+)', line)
            if m:
                return f'{m.group(1)}@{m.group(2).rstrip(".")}'
            if n > 2000:
                return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('radio', type=Path)
    ap.add_argument('--exports', type=Path, default=Path('~ubuntu/slice-benchmark/exports').expanduser())
    ap.add_argument('--out', type=Path, default=Path('~ubuntu/three-group/metrics.csv').expanduser())
    ap.add_argument('--block', default='', help='label such as r1-S')
    args = ap.parse_args()
    logs = args.radio / 'logs'
    du_log = logs / 'du_zmq.log'
    with du_log.open(errors='replace') as f:
        first = next(t for t in (ts(line) for line in f) if t is not None)
    last = du_log.stat().st_mtime
    du_cfg = (args.radio / 'config' / 'du_zmq.yml').read_text()
    single = 'slicing:' not in du_cfg
    m = re.search(r'olla_max_snr_offset:\s*([\d.]+)', du_cfg)
    olla_max = float(m.group(1)) if m else OLLA_DEFAULT_MAX_DB
    olla_clamp_db = -olla_max + 0.1   # offset counted as saturated within 0.1 dB of the limit

    trials = []
    for report in sorted(args.exports.glob('trial-*-report')):
        start = run_time(report.name)
        if start is None or not (first - 5 <= local_ts(start) <= last):
            continue
        trials.append((report, local_ts(start)))
    if not trials:
        raise SystemExit('no trial export lies inside this radio run')
    windows = {(s + DU_OFFSET[0], s + DU_OFFSET[1]): r for r, s in trials}
    seconds = DU_OFFSET[1] - DU_OFFSET[0]

    ue_sst = slice_map(du_log)
    if sorted(ue_sst.values()) != [1, 2]:
        raise SystemExit(f'cannot map UEs to slices from the DU log: {ue_sst}')
    acc, rnti_sst = du_window(du_log, list(windows), ue_sst)
    rlc = {name: rlc_counts(logs / f, list(windows)) for name, f in (('embb', 'ue.log'), ('urllc', 'ue2.log'))}
    build = {name: srsue_build(logs / f) for name, f in (('embb', 'ue.log'), ('urllc', 'ue2.log'))}

    rows = []
    for w, report in sorted(windows.items()):
        row = {'block': args.block, 'radio': args.radio.name, 'du_single_slice': single,
               'olla_max_snr_offset_db': olla_max,
               'srsue_embb': build['embb'], 'srsue_urllc': build['urllc']}
        row.update(trial_row(report))
        row.update(du_metrics(acc[w], rnti_sst, seconds, olla_clamp_db))
        for name, (per_window, total) in rlc.items():
            for k in RLC_PATTERNS:
                row[f'{name}_rlc_{k}_window'] = per_window[w][k]
                row[f'{name}_rlc_{k}_radio_total'] = total[k]
        rows.append(row)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    fields = list(rows[0])
    new = not args.out.exists()
    if not new:
        with args.out.open() as f:
            header = next(csv.reader(f), None)
        if header != fields:
            raise SystemExit(f'{args.out} has a different header; write to a new file')
    with args.out.open('a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if new:
            w.writeheader()
        for row in rows:
            w.writerow({k: (f'{v:.6g}' if isinstance(v, float) else v) for k, v in row.items()})
    uid, gid = os.environ.get('SUDO_UID'), os.environ.get('SUDO_GID')
    if uid and gid:
        os.chown(args.out.parent, int(uid), int(gid))
        os.chown(args.out, int(uid), int(gid))
    for row in rows:
        print(f"{row['run']}: URLLC p50/p95/p99 {fmt(row.get('urllc_rtt_p50_ms'))}/"
              f"{fmt(row.get('urllc_rtt_p95_ms'))}/{fmt(row.get('urllc_rtt_p99_ms'))} ms "
              f"resp {fmt(row.get('urllc_response_rate'), 3)} | eMBB rx {fmt(row.get('embb_rx_mbps'), 3)} Mbps "
              f"| PRB used eMBB/URLLC {fmt(row.get('embb_prb_share_used'), 2)}/{fmt(row.get('urllc_prb_share_used'), 2)} "
              f"| wall/1000 slots {fmt(row.get('wall_s_per_1000_slots'), 3)} "
              f"| RLC eMBB/URLLC {sum(row[f'embb_rlc_{k}_window'] for k in RLC_PATTERNS)}/"
              f"{sum(row[f'urllc_rlc_{k}_window'] for k in RLC_PATTERNS)}")
    print(f'{len(rows)} trial(s) appended to {args.out}')


def fmt(v, digits=1):
    return '-' if v is None else f'{v:.{digits}f}'


if __name__ == '__main__':
    main()
