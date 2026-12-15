"""Human-readable results from local records; never changes original measurements."""
from collections import Counter
import csv
import io
import json
import math
import random
from pathlib import Path, PurePosixPath
import shutil
import tarfile
from tempfile import TemporaryFile
import zipfile

from .common import atomic_json
from .background import URLLC_FILE, receiver_delivery

NEEDED = ('manifest.json', 'probe-embb.jsonl', 'probe-urllc.jsonl', 'http-status.jsonl',
          'monitor.jsonl', 'state.json', 'iperf-client.json', URLLC_FILE)


def percentile(values, q):
    if not values:
        return None
    values = sorted(values)
    rank = (len(values) - 1) * q
    low, high = math.floor(rank), math.ceil(rank)
    return values[low] + (values[high] - values[low]) * (rank - low)


def exceedance_metrics(thresholds, values, outcomes, sent):
    result = []
    for threshold in thresholds:
        reply = sum(x > threshold for x in values)
        timeout = sum(r['outcome'] == 'timeout' and r.get('deadline_ms', 0) > threshold for r in outcomes)
        error = sum(r['outcome'] == 'error' and r.get('elapsed_ms', 0) > threshold for r in outcomes)
        known = reply + timeout + error
        result.append({'threshold_ms': threshold, 'known_exceeded': known, 'per_sent': known / sent if sent else None,
                       'reply_exceeded': reply, 'timeout_exceeded': timeout, 'error_exceeded': error})
    return result


def overlap_probe(rows, timing, thresholds):
    lo, hi = timing['overlap_start_mono_ns'], timing['overlap_end_mono_ns']
    sent = {r['seq'] for r in rows if r['event'] == 'sent' and r.get('phase') == 'measure'
            and lo <= r['send_mono_ns'] < hi}
    outcomes = [r for r in rows if r['event'] == 'sample' and r['seq'] in sent]
    values = [r['rtt_ms'] for r in outcomes if r['outcome'] == 'reply'
              and math.isfinite(r['rtt_ms']) and r['rtt_ms'] >= 0]
    return {'sent': len(sent), 'reply': len(values), 'timeout': sum(r['outcome'] == 'timeout' for r in outcomes),
            'successful_rtt_ms': {k: percentile(values, q) for k, q in (('p50', .5), ('p95', .95), ('p99', .99))},
            'thresholds': exceedance_metrics(thresholds, values, outcomes, len(sent))}


def _load_files(paths):
    found = {}
    def add(name, data):
        parts = PurePosixPath(name).parts
        if len(parts) < 3 or parts[-1] not in NEEDED:
            return
        run, role = parts[0], parts[1]
        key = (run, role, parts[-1])
        if key in found and found[key] != data:
            raise ValueError(f'conflicting records for {run}/{role}/{parts[-1]}')
        found[key] = data
    def read_tar(stream):
        with tarfile.open(fileobj=stream, mode='r:*') as archive:
            for item in archive:
                if item.isfile() and PurePosixPath(item.name).name in NEEDED:
                    if item.size > 128 * 1024 * 1024:
                        raise ValueError('measurement file exceeds 128 MiB')
                    add(item.name, archive.extractfile(item).read())
    for source in paths:
        path = Path(source)
        if path.is_dir():
            # Either a role directory or a root containing run/role directories.
            candidates = [path] if (path / 'state.json').exists() else list(path.glob('*/*'))
            for directory in candidates:
                for name in NEEDED:
                    file = directory / name
                    if file.is_file():
                        add(f'{directory.parent.name}/{directory.name}/{name}', file.read_bytes())
        elif zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                for item in archive.infolist():
                    if item.filename.endswith('.tar.gz'):
                        read_tar(io.BytesIO(archive.read(item)))
        else:
            with path.open('rb') as stream:
                read_tar(stream)
    return found


def analyze_probe(rows, thresholds):
    issues = []
    starts = [r for r in rows if r.get('event') == 'started']
    finishes = [r for r in rows if r.get('event') == 'finished']
    if len(starts) != 1 or len(finishes) != 1:
        issues.append('缺少唯一的開始／完成紀錄；此輪不完整')
    sent = [r for r in rows if r.get('event') == 'sent']
    samples = [r for r in rows if r.get('event') == 'sample']
    if len({r['seq'] for r in sent}) != len(sent):
        issues.append('發送序號重複')
    if len({r['seq'] for r in samples}) != len(samples):
        issues.append('完成結果序號重複')
    replies = [r for r in samples if r.get('outcome') == 'reply']
    sent_ids = {s['seq'] for s in sent}
    if any(r['seq'] not in sent_ids for r in replies):
        issues.append('有回覆但沒有對應發送紀錄')
    if {r['seq'] for r in sent} != {r['seq'] for r in samples if not r.get('outcome', '').startswith('unsent_')}:
        issues.append('部分已送請求沒有唯一終態')
    phases = {}
    if starts and starts[0].get('capture_complete') is False:
        issues.append('收發擷取未完整結束')
    if starts and starts[0].get('capture_overflow',0):
        issues.append('固定記憶體紀錄容量不足；此輪無效')
    for phase in ('warmup', 'measure', 'cooldown'):
        sends = [r for r in sent if r.get('phase') == phase]
        outcomes = [r for r in samples if r.get('phase') == phase]
        counts = Counter(r['outcome'] for r in outcomes)
        successful = [r for r in outcomes if r['outcome'] == 'reply']
        values = [r['rtt_ms'] for r in successful]
        def distribution(key):
            vals = [r[key] for r in successful if r.get(key) is not None and math.isfinite(r[key])]
            return dict(n=len(vals), p50=percentile(vals,.5), p95=percentile(vals,.95),
                        p99=percentile(vals,.99), max=max(vals) if vals else None)
        if any(not math.isfinite(x) or x < 0 for x in values):
            issues.append('不合法的 RTT 值')
            values = [x for x in values if math.isfinite(x) and x >= 0]
        unsent = sum(n for kind, n in counts.items() if kind.startswith('unsent_'))
        scheduled = len(sends) + unsent
        exceedance = exceedance_metrics(thresholds, values, outcomes, len(sends))
        phases[phase] = {'scheduled': scheduled, 'sent': len(sends), 'reply': len(successful),
            'timeout': counts['timeout'], 'error': counts['error'], 'unsent': unsent,
            'outcomes': dict(counts), 'successful_rtt_ms': {
                'n': len(values), 'p50': percentile(values, .5), 'p95': percentile(values, .95),
                'p99': percentile(values, .99), 'max': max(values) if values else None},
            'schedule_lag_p95_ms': percentile([r['schedule_lag_ms'] for r in sends], .95),
            'schedule_lag_max_ms': max((r['schedule_lag_ms'] for r in sends),default=None),
            'reflector_processing_ms': distribution('remote_processing_ms'),
            'adjusted_rtt_ms': distribution('adjusted_rtt_ms'),
            'recv_call_ns': distribution('recv_call_ns'),
            'rx_record_write_ns': distribution('rx_record_write_ns'),
            'send_call_ns': {'n':sum('send_call_ns' in r for r in sends),
                'p95':percentile([r['send_call_ns'] for r in sends if 'send_call_ns' in r],.95),
                'max':max((r['send_call_ns'] for r in sends if 'send_call_ns' in r),default=None)},
            'tx_record_write_ns': {'n':sum('record_write_ns' in r for r in sends),
                'p95':percentile([r['record_write_ns'] for r in sends if 'record_write_ns' in r],.95),
                'max':max((r['record_write_ns'] for r in sends if 'record_write_ns' in r),default=None)},
            'unfinished_per_scheduled': (scheduled - len(successful)) / scheduled if scheduled else None,
            'thresholds': exceedance}
    total = {key: sum(p[key] for p in phases.values()) for key in ('scheduled', 'sent', 'reply', 'timeout', 'error', 'unsent')}
    if finishes and finishes[-1]['scheduled'] != total['scheduled']:
        issues.append('完成紀錄的排程總數與樣本不符')
    total['late'] = sum(r.get('event') == 'late' for r in rows)
    total['duplicate_or_unknown'] = sum(r.get('event') == 'duplicate_or_unknown' for r in rows)
    total['duplicate'] = sum(r.get('event') == 'duplicate_or_unknown' and r.get('duplicate',False) for r in rows)
    total['unknown'] = total['duplicate_or_unknown']-total['duplicate']
    total['reordered'] = sum(r.get('event') == 'reordered' for r in rows)
    total['invalid_reply'] = sum(r.get('event') == 'invalid_reply' for r in rows)
    expected = starts[0].get('expected_measure') if starts else None
    valid = not issues and phases['measure']['unsent']==0 and (expected is None or phases['measure']['sent']==expected)
    status = 'incomplete' if issues else ('complete' if total['scheduled'] == total['reply'] else 'complete_with_failures')
    return {'status': status, 'issues': issues, 'total': total, 'phases': phases,
            'quality': {'valid': valid, 'expected_measure_packets': expected,
                        'reason': None if valid else 'incomplete records or missing scheduled measurement sends'},
            'transport': {**{key: starts[0].get(key) for key in ('decoupled','start_mono_ns','worker_pid','receiver_pid','local_address','destination',
                            'rate_hz','duration_s','warmup_s','cooldown_s','payload_bytes','timeout_s','capture_mode','capture_overflow','capture_complete','cooldown_mode')},
                          'cooldown_mono_ns': finishes[0].get('cooldown_mono_ns') if finishes else None} if starts else {},
            'metric': starts[0].get('metric', 'udp_rtt') if starts else 'unknown'}


def analyze(paths, on_probe=None):
    # Compact experiment results remain usable after their raw records are removed.
    saved, raw = [], []
    for source in paths:
        path = Path(source)
        summary = path / 'summary.json' if path.is_dir() else path
        if summary.is_file() and summary.name.endswith('.json'):
            result = json.loads(summary.read_text())
            if not isinstance(result, dict) or not isinstance(result.get('reports'), list):
                raise ValueError(f'{summary}: not a measurement summary')
            saved.extend(result['reports'])
        else:
            raw.append(source)
    if saved or len(raw) != len(paths):
        reports = saved + (analyze(raw, on_probe=on_probe)['reports'] if raw else [])
        unique = {}
        for report in reports:
            name = report['run']
            if name in unique and unique[name] != report:
                raise ValueError(f'conflicting summaries for {name}')
            unique[name] = report
        if not unique:
            raise ValueError('summaries contain no completed measurement statistics')
        return _result(list(unique.values()))
    if len(paths) > 8:
        # Matrix reports stream per archive instead of retaining all JSONL in RAM.
        reports = []
        for path in paths:
            reports.extend(analyze([path], on_probe=on_probe)['reports'])
        return _result(reports)
    files = _load_files(paths)
    reports = []
    for (run, role, name), raw in sorted(files.items()):
        if name != 'manifest.json':
            continue
        manifest = json.loads(raw)
        configuration = manifest.get('configuration', {})
        threshold_key = 'batch_thresholds_ms' if manifest.get('experiment_context', {}).get('batch') else 'thresholds_ms'
        thresholds = configuration.get(threshold_key, configuration.get('thresholds_ms', [10, 20, 50, 100, 200, 500, 1000]))
        overlap_thresholds = sorted(set(thresholds) | {configuration.get('urllc_overlap_threshold_ms', 100)})
        probes = {}
        timing = manifest.get('urllc_timing')
        overlap = {}
        for key, filename in (('embb', 'probe-embb.jsonl'), ('urllc', 'probe-urllc.jsonl'), ('http', 'http-status.jsonl')):
            data = files.get((run, role, filename))
            if data is not None:
                rows = [json.loads(line) for line in data.splitlines() if line.strip()]
                probes[key] = analyze_probe(rows, thresholds)
                if on_probe and key in ('embb', 'urllc'):
                    on_probe(manifest, key, rows)
                if timing and key in ('embb', 'urllc'):
                    overlap[key] = overlap_probe(rows, timing, overlap_thresholds)
        if not probes:
            continue
        clocks = {}
        from .observe import parse_tracking
        for (clock_run, clock_role, clock_file), data in files.items():
            if clock_run != run or clock_file != 'monitor.jsonl':
                continue
            records = [json.loads(line) for line in data.splitlines() if line.strip()]
            parsed = [parse_tracking(r['clock']['raw']) for r in records if 'raw' in r.get('clock', {})]
            clocks[clock_role] = {'samples': len(parsed), 'synchronized_samples': sum(c['valid'] for c in parsed),
                'max_error_bound_ms': max((c['error_bound_ms'] for c in parsed if c['valid']), default=None),
                'clock_steps': sum(bool(r.get('clock_step_suspected')) for r in records)}
        load_raw = files.get((run, role, 'iperf-client.json'))
        load_delivery = receiver_delivery(json.loads(load_raw)) if load_raw else None
        reasons = [f'{name}: sent={p["phases"]["measure"]["sent"]}, expected={p["quality"]["expected_measure_packets"]}; {p["quality"]["reason"]}'
                   for name,p in probes.items() if not p['quality']['valid']]
        urllc_delivery = None
        if manifest.get('urllc_background'):
            try:
                load_json = json.loads(files.get((run, role, URLLC_FILE)) or b'{}')
                if not load_json.get('error'):
                    urllc_delivery = receiver_delivery(load_json)
            except json.JSONDecodeError:
                pass
            if not urllc_delivery or urllc_delivery['lost_percent'] is None:
                reasons.append('missing URLLC iperf receiver statistics')
            if not {'embb', 'urllc'} <= overlap.keys() or not all(p['sent'] for p in overlap.values()):
                reasons.append('missing probes within the URLLC background overlap')
        if manifest.get('background_coverage',{}).get('valid',True) is False:
            reasons.append('background does not demonstrably cover the complete measured window')
        if manifest.get('probe_design') in ('decoupled-v1','decoupled-v2','decoupled-v3'):
            if not {'embb','urllc'} <= set(probes):
                reasons.append('missing UE probe stream')
            if not all(p['transport']['start_mono_ns']==manifest['start_mono_ns']
                       and p['transport']['worker_pid']!=p['transport']['receiver_pid']
                       and p['transport']['cooldown_mono_ns']==manifest['cooldown_mono_ns']
                       for p in probes.values()):
                reasons.append('probe workers do not have independent PIDs and common phase boundaries')
            if manifest.get('probe_design')=='decoupled-v3' and any(
                    p['phases']['warmup']['scheduled'] or p['phases']['cooldown']['scheduled'] for p in probes.values()):
                reasons.append('warmup/cooldown must not schedule new UDP probes')
            pids = [p['transport'][key] for p in probes.values() for key in ('worker_pid','receiver_pid')]
            if len(set(pids)) != 4 or None in pids:
                reasons.append('the two UE streams do not have four independent TX/RX workers')
            if not all(p['quality']['expected_measure_packets']==manifest['expected_measure_packets']
                       and all(p['transport'].get(key)==value for key,value in manifest['probe_profile'].items() if key!='design')
                       for p in probes.values()):
                reasons.append('actual probe profile differs from the requested experiment')
        reports.append({'run': run, 'manifest': manifest, 'probes': probes, 'clock': clocks,
            'valid_for_comparison': not reasons, 'invalid_reasons': reasons,
            'load_delivery': load_delivery,
            'one_way_validated': False,
            'interpretation': '單向延遲未認證。此報告的 RTT／HTTP 回應時間使用發送端單調時鐘。',
            'sample_note': '分位數只包含有效回覆；逾時、錯誤與漏送另列。單輪結果不代表政策效果，樣本少時 p99 不穩定。'})
        if manifest.get('urllc_background'):
            reports[-1].update(urllc_load_delivery=urllc_delivery, urllc_overlap=overlap)
    if not reports:
        raise ValueError('找不到 manifest 與探測紀錄；請輸入 RAN 封存檔、角色目錄或完整結果 ZIP')
    return _result(reports)


def _result(reports):
    return {'version': 1, 'reports': reports, 'comparisons': compare_policies(reports),
            'threshold_note': '10–1000 ms 是分析門檻，並非已訂定的機器人控制需求。超標率以實際送出為分母，含已知逾時；全部排程的未完成比例另列。',
            'quantile_method': 'linear interpolation at (n-1)*q'}


def compare_policies(reports):
    grouped = {}
    for report in reports:
        if report.get('valid_for_comparison') is False:
            continue
        m = report['manifest']
        if m.get('stage') != 1 or m.get('policy') not in ('A', 'B', 'C', 'D'):
            continue
        for slice_name, probe in report['probes'].items():
            if slice_name not in ('embb', 'urllc'):
                continue
            context = m.get('experiment_context', {})
            # Never pair repeat=1 from different matrices, or compare changed setups.
            key = (m.get('direction'), format(m.get('offered_mbps', 0), '.12g'), slice_name,
                   context.get('configuration_signature', 'legacy-unverified'), context.get('matrix', 'manual'),
                   json.dumps(m.get('probe_profile', {'design':'legacy',
                       'rate_hz':m.get('configuration',{}).get('probe_hz'),
                       'duration_s':m.get('duration_s'), 'warmup_s':m.get('warmup_s'),
                       'cooldown_s':m.get('cooldown_s')}),sort_keys=True),
                   json.dumps(m.get('urllc_background'), sort_keys=True),
                   json.dumps({key: m.get('configuration', {}).get(key) for key in
                               ('policies', 'embb_iperf_payload_bytes', 'urllc_iperf_payload_bytes',
                                'urllc_iperf_port', 'iperf_interval_s')}, sort_keys=True))
            grouped.setdefault(key, {}).setdefault(m['policy'], []).append((report, probe))
    output = []
    contrasts = [('B−A', {'B': 1, 'A': -1}), ('D−C', {'D': 1, 'C': -1}),
                 ('C−A', {'C': 1, 'A': -1}), ('D−B', {'D': 1, 'B': -1}),
                 ('交互作用 D−C−B＋A', {'D': 1, 'C': -1, 'B': -1, 'A': 1})]
    for key, policies in grouped.items():
        if len(policies) < 2:
            continue
        item = {'direction': key[0], 'offered_mbps': float(key[1]), 'slice': key[2],
                'configuration_signature': key[3], 'cohort': key[4],
                'probe_profile': json.loads(key[5]),
                'policy_summary': {}, 'contrasts': [],
                'metric': '每個獨立輪次 p95 的平均差（不是將所有封包混合後的 p95）',
                'ci_method': '5000次輪次 bootstrap，95% percentile interval；至少5個獨立輪次／完整配對區組才輸出區間'}
        if key[6] != 'null':
            item['urllc_background'] = json.loads(key[6])
        for policy, rows in policies.items():
            phases = [p['phases']['measure'] for _, p in rows]
            latencies = [p['successful_rtt_ms']['p95'] for p in phases if p['successful_rtt_ms']['p95'] is not None]
            throughputs = [r['load_delivery']['received_mbps'] for r, _ in rows if r.get('load_delivery')]
            item['policy_summary'][policy] = {'rounds': len(rows),
                'mean_round_p95_ms': sum(latencies)/len(latencies) if latencies else None,
                'mean_unfinished_fraction': sum(p['unfinished_per_scheduled'] or 0 for p in phases)/len(phases),
                'mean_received_mbps': sum(throughputs)/len(throughputs) if throughputs else None,
                'rounds_without_replies': sum(p['reply'] == 0 for p in phases)}
        for label, weights in contrasts:
            if not all(policy in policies for policy in weights):
                continue
            values = {policy: [p['phases']['measure']['successful_rtt_ms']['p95'] for _, p in policies[policy]
                       if p['phases']['measure']['successful_rtt_ms']['p95'] is not None and not p['issues']]
                      for policy in weights}
            if not all(values.values()):
                item['contrasts'].append({'label': label, 'estimate_ms': None, 'ci95_ms': None,
                    'interpretation': '存在沒有有效回覆或不完整的輪次；無法比較成功回覆 p95，請先看失敗比例'})
                continue
            paired = {}
            has_blocks = all(all('repeat' in r['manifest'].get('experiment_context', {}) for r, _ in policies[p]) for p in weights)
            if has_blocks:
                by_policy = {}
                for policy in weights:
                    rows = policies[policy]
                    repeats = [r['manifest']['experiment_context']['repeat'] for r, _ in rows]
                    if len(repeats) != len(set(repeats)):
                        raise ValueError('同一政策／條件／區組有重複輪次，請先核對資料')
                    by_policy[policy] = {r['manifest']['experiment_context']['repeat']: p['phases']['measure']['successful_rtt_ms']['p95']
                                         for r, p in rows if not p['issues']}
                shared = set.intersection(*(set(v) for v in by_policy.values()))
                paired = {i: sum(weights[p]*by_policy[p][i] for p in weights) for i in shared
                          if all(by_policy[p][i] is not None for p in weights)}
            estimate = sum(w * sum(values[p])/len(values[p]) for p, w in weights.items())
            ci = None
            rng = random.Random(20261123)
            verified_setup = key[3] != 'legacy-unverified'
            if verified_setup and has_blocks and len(paired) >= 5:
                diffs = list(paired.values())
                estimate = sum(diffs)/len(diffs)
                samples = [sum(rng.choices(diffs, k=len(diffs)))/len(diffs) for _ in range(5000)]
                ci = [percentile(samples, .025), percentile(samples, .975)]
            elif verified_setup and not has_blocks and all(len(v) >= 5 for v in values.values()):
                samples = [sum(weights[p]*sum(rng.choices(v, k=len(v)))/len(v) for p, v in values.items()) for _ in range(5000)]
                ci = [percentile(samples, .025), percentile(samples, .975)]
            if not verified_setup:
                interpretation = '舊資料缺少配置fingerprint；僅列描述差值，不作政策效果判定'
            elif ci is None:
                interpretation = '輪次不足5個；僅列描述差值，不判定政策效果'
            elif ci[0] <= 0 <= ci[1]:
                interpretation = '區間跨0，這組資料無法辨識差異方向'
            elif label.startswith('交互作用'):
                interpretation = '交互作用估計區間未跨0；需連同兩個因素的主效果分析'
            else:
                interpretation = '前者的輪次 p95 較低；仍需同看失敗、eMBB吞吐量與資源狀態' if ci[1] < 0 else '前者的輪次 p95 較高；仍需同看失敗、eMBB吞吐量與資源狀態'
            item['contrasts'].append({'label': label, 'estimate_ms': estimate, 'ci95_ms': ci,
                'rounds': {p: len(v) for p, v in values.items()}, 'paired_blocks': len(paired) if has_blocks else None,
                'interpretation': interpretation})
        output.append(item)
    return output


def _number(value):
    return '—' if value is None else f'{value:.2f}'


def _rate(value):
    return f'{value * 100:.1f}%'


def text_report(result):
    blocks = []
    for report in result['reports']:
        m = report['manifest']
        lines = [f'{report["run"]} | 政策 {m.get("policy")} | {m.get("direction", "").upper()} | 負載 {m.get("offered_mbps", 0):g} Mbps']
        for name, probe in report['probes'].items():
            measure = probe['phases']['measure']
            rtt = measure['successful_rtt_ms']
            lines.append(f'{name}: {measure["reply"]}/{measure["sent"]}；RTT p50={_number(rtt["p50"])} ms，p95={_number(rtt["p95"])} ms，max={_number(rtt["max"])} ms')
            over = [f'{r["threshold_ms"]:g}ms: {_rate(r["per_sent"])}' for r in measure['thresholds'] if r['per_sent'] is not None]
            lines.append('超標率（以已送為分母） ' + ' / '.join(over))
        if m.get('urllc_background'):
            load = report.get('urllc_load_delivery')
            if load:
                lines.append(f'URLLC 背景接收：{_number(load["received_mbps"] * 1000)} kbps，'
                             f'掉包 {_number(load["lost_percent"])}%')
            timing = m.get('urllc_timing')
            overlap = report.get('urllc_overlap', {})
            if timing and overlap:
                start = (timing['overlap_start_mono_ns'] - m['start_mono_ns']) / 1e9
                end = (timing['overlap_end_mono_ns'] - m['start_mono_ns']) / 1e9
                rtt = ' / '.join(f'{name} {_number(stat["successful_rtt_ms"]["p95"])} ms'
                                 for name, stat in overlap.items())
                lines.append(f'URLLC 背景重疊區間 {start:.2f}–{end:.2f}s 的 RTT p95：{rtt}')
        blocks.append('\n'.join(lines))
    return '\n\n'.join(blocks)


def probe_attempts(manifest, rows):
    timing = manifest.get('urllc_timing', {})
    lo, hi = timing.get('overlap_start_mono_ns'), timing.get('overlap_end_mono_ns')
    sends = {r['seq']: r for r in rows if r['event'] == 'sent' and r.get('phase') == 'measure'}
    outcomes = {r['seq']: r for r in rows if r['event'] == 'sample' and r.get('phase') == 'measure'}
    for seq in sorted(sends.keys() | outcomes.keys()):
        send = sends.get(seq, {})
        outcome = outcomes.get(seq, {})
        actual = send.get('send_mono_ns')
        scheduled = send.get('scheduled_mono_ns', outcome.get('scheduled_mono_ns', actual))
        status = outcome.get('outcome', 'unfinished')
        rtt = outcome.get('rtt_ms') if status == 'reply' else None
        if rtt is not None and (not math.isfinite(rtt) or rtt < 0):
            rtt = None
        overlap = int(lo <= actual < hi) if None not in (lo, hi, actual) else None
        yield seq, scheduled, actual, rtt, status, overlap


def rtt_rows(manifest, slice_name, rows):
    """Retain the full time axis for explicit offline archive reports."""
    origin = manifest.get('start_mono_ns')
    if origin is None:
        return
    for seq, scheduled, actual, rtt, status, overlap in probe_attempts(manifest, rows):
        yield [manifest['run'], manifest.get('policy'), slice_name, seq,
               f'{(scheduled-origin)/1e9:.9f}' if scheduled is not None else None,
               f'{(actual-origin)/1e9:.9f}' if actual is not None else None,
               f'{rtt:.6f}' if rtt is not None else None, status, overlap]


def write_experiment_probes(source, output):
    def collect(manifest, name, rows):
        with (output / f'rtt-{name}.csv').open('w', newline='', encoding='utf-8') as stream:
            writer = csv.writer(stream, lineterminator='\n')
            writer.writerow(('seq', 'rtt_ms', 'urllc_overlap'))
            for seq, _, _, rtt, _, overlap in probe_attempts(manifest, rows):
                writer.writerow((seq, 'non' if rtt is None else rtt, overlap or 0))

    output.mkdir(parents=True, exist_ok=True)
    return analyze([source], on_probe=collect)


def average_columns(urllc):
    slices = ('embb', 'urllc') if urllc else ('embb',)
    return ([f'{name}_rtt_{quantile}_ms' for name in ('urllc', 'embb') for quantile in ('p50', 'p95', 'p99')]
            + [f'{name}_receiver_{metric}' for name in slices for metric in ('throughput_mbps', 'loss_pct')])


def average_values(report, urllc):
    values = {}
    for name in ('urllc', 'embb'):
        rtt = report['probes'][name]['phases']['measure']['successful_rtt_ms']
        for quantile in ('p50', 'p95', 'p99'):
            values[f'{name}_rtt_{quantile}_ms'] = rtt[quantile]
    slices = {'embb': 'load_delivery'}
    expected = {'embb'} if report['manifest']['offered_mbps'] > 0 else set()
    if urllc:
        slices['urllc'] = 'urllc_load_delivery'
        expected.add('urllc')
    for name, key in slices.items():
        delivery = report.get(key) or {}
        throughput, loss = delivery.get('received_mbps'), delivery.get('lost_percent')
        if name in expected and any(value is None or not math.isfinite(value) for value in (throughput, loss)):
            raise ValueError(f'缺少 {name} 的 iperf 接收端統計')
        values[f'{name}_receiver_throughput_mbps'] = throughput
        values[f'{name}_receiver_loss_pct'] = loss
    return values


def average_line(values):
    return ','.join('NaN' if value is None else format(value, '.6f').rstrip('0').rstrip('.')
                    for value in values.values()) + '\n'


def measurement_settings(cfg, urllc):
    line = (f'主測 {cfg["duration_s"]:g} 秒｜冷卻 {cfg["cooldown_s"]:g} 秒｜'
            f'每切片探測 {cfg["probe_hz"]:g} Hz、{cfg["probe_payload_bytes"]} Bytes')
    if urllc:
        line += (f'｜URLLC 背景 {urllc["bitrate_bps"]/1000:g} kbps，'
                 f'第 {urllc["start_s"]:g} 秒起送 {urllc["duration_s"]:g} 秒')
    return line


def show_averages(values):
    for name, label in (('urllc', 'URLLC'), ('embb', 'eMBB')):
        rtt = ' / '.join(_number(values[f'{name}_rtt_{q}_ms']) for q in ('p50', 'p95', 'p99'))
        line = f'  {label} RTT p50 / p95 / p99（ms） {rtt}'
        if f'{name}_receiver_throughput_mbps' in values:
            rate = values[f'{name}_receiver_throughput_mbps']
            loss = values[f'{name}_receiver_loss_pct']
            line += '｜背景接收 —' if rate is None else f'｜背景接收 {rate:.6g} Mbps、掉包 {_number(loss)}%'
        print(line, flush=True)


def write_report(paths, output, announce=True, rtt_csv=False):
    output = Path(output)
    with TemporaryFile(mode='w+', newline='', encoding='utf-8') as series:
        writer = csv.writer(series, lineterminator='\n')
        writer.writerow(['run', 'policy', 'slice', 'seq', 'scheduled_s', 'send_s', 'rtt_ms', 'outcome',
                         'urllc_overlap'])
        header_end = series.tell()

        def collect(manifest, name, rows):
            if rtt_csv or manifest.get('urllc_background'):
                writer.writerows(rtt_rows(manifest, name, rows))

        result = analyze(paths, on_probe=collect)
        has_series = series.tell() > header_end
        if rtt_csv and not has_series:
            raise ValueError('逐封包 RTT 需要包含探測紀錄的 RAN 封存檔或原始角色目錄')
        output.mkdir(parents=True, exist_ok=True)
        if has_series:
            series.seek(0)
            with (output / 'rtt.csv').open('w', newline='', encoding='utf-8') as destination:
                shutil.copyfileobj(series, destination)
    atomic_json(output / 'summary.json', result)
    (output / 'report.html').unlink(missing_ok=True)
    (output / 'report.txt').write_text(text_report(result), encoding='utf-8')
    if announce:
        print(text_report(result), flush=True)
        print(f'\n文字報告：{output / "report.txt"}', flush=True)
        if has_series:
            print(f'逐封包 RTT：{output / "rtt.csv"}', flush=True)
    return result
