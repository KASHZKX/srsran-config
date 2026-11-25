"""Human-readable results from local records; never changes original measurements."""
from collections import Counter
import io
import json
import math
import random
from pathlib import Path, PurePosixPath
import tarfile
import zipfile

from .common import atomic_json

NEEDED = ('manifest.json', 'probe-embb.jsonl', 'probe-urllc.jsonl', 'http-status.jsonl',
          'monitor.jsonl', 'state.json', 'iperf-client.json')


def percentile(values, q):
    if not values:
        return None
    values = sorted(values)
    rank = (len(values) - 1) * q
    low, high = math.floor(rank), math.ceil(rank)
    return values[low] + (values[high] - values[low]) * (rank - low)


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
    if any(r['seq'] not in {s['seq'] for s in sent} for r in replies):
        issues.append('有回覆但沒有對應發送紀錄')
    if {r['seq'] for r in sent} != {r['seq'] for r in samples if not r.get('outcome', '').startswith('unsent_')}:
        issues.append('部分已送請求沒有唯一終態')
    phases = {}
    for phase in ('warmup', 'measure', 'cooldown'):
        sends = [r for r in sent if r.get('phase') == phase]
        outcomes = [r for r in samples if r.get('phase') == phase]
        counts = Counter(r['outcome'] for r in outcomes)
        successful = [r for r in outcomes if r['outcome'] == 'reply']
        values = [r['rtt_ms'] for r in successful]
        if any(not math.isfinite(x) or x < 0 for x in values):
            issues.append('不合法的 RTT 值')
            values = [x for x in values if math.isfinite(x) and x >= 0]
        unsent = sum(n for kind, n in counts.items() if kind.startswith('unsent_'))
        scheduled = len(sends) + unsent
        exceedance = []
        for threshold in thresholds:
            reply_exceeded = sum(x > threshold for x in values)
            timeout_exceeded = sum(r['outcome'] == 'timeout' and r.get('deadline_ms', 0) > threshold for r in outcomes)
            error_exceeded = sum(r['outcome'] == 'error' and r.get('elapsed_ms', 0) > threshold for r in outcomes)
            known = reply_exceeded + timeout_exceeded + error_exceeded
            exceedance.append({'threshold_ms': threshold, 'known_exceeded': known,
                'per_sent': known / len(sends) if sends else None,
                'reply_exceeded': reply_exceeded, 'timeout_exceeded': timeout_exceeded,
                'error_exceeded': error_exceeded})
        phases[phase] = {'scheduled': scheduled, 'sent': len(sends), 'reply': len(successful),
            'timeout': counts['timeout'], 'error': counts['error'], 'unsent': unsent,
            'outcomes': dict(counts), 'successful_rtt_ms': {
                'n': len(values), 'p50': percentile(values, .5), 'p95': percentile(values, .95),
                'p99': percentile(values, .99), 'max': max(values) if values else None},
            'schedule_lag_p95_ms': percentile([r['schedule_lag_ms'] for r in sends], .95),
            'unfinished_per_scheduled': (scheduled - len(successful)) / scheduled if scheduled else None,
            'thresholds': exceedance}
    total = {key: sum(p[key] for p in phases.values()) for key in ('scheduled', 'sent', 'reply', 'timeout', 'error', 'unsent')}
    if finishes and finishes[-1]['scheduled'] != total['scheduled']:
        issues.append('完成紀錄的排程總數與樣本不符')
    total['late'] = sum(r.get('event') == 'late' for r in rows)
    total['duplicate_or_unknown'] = sum(r.get('event') == 'duplicate_or_unknown' for r in rows)
    status = 'incomplete' if issues else ('complete' if total['scheduled'] == total['reply'] else 'complete_with_failures')
    return {'status': status, 'issues': issues, 'total': total, 'phases': phases,
            'metric': starts[0].get('metric', 'udp_rtt') if starts else 'unknown'}


def analyze(paths):
    if len(paths) > 8:
        # Matrix reports stream per archive instead of retaining all JSONL in RAM.
        reports = []
        for path in paths:
            reports.extend(analyze([path])['reports'])
        return _result(reports)
    files = _load_files(paths)
    reports = []
    for (run, role, name), raw in sorted(files.items()):
        if name != 'manifest.json':
            continue
        manifest = json.loads(raw)
        thresholds = manifest.get('configuration', {}).get('thresholds_ms', [10, 20, 50, 100, 200, 500, 1000])
        probes = {}
        for key, filename in (('embb', 'probe-embb.jsonl'), ('urllc', 'probe-urllc.jsonl'), ('http', 'http-status.jsonl')):
            data = files.get((run, role, filename))
            if data is not None:
                rows = [json.loads(line) for line in data.splitlines() if line.strip()]
                probes[key] = analyze_probe(rows, thresholds)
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
        load_delivery = None
        load_raw = files.get((run, role, 'iperf-client.json'))
        if load_raw:
            load_json = json.loads(load_raw)
            end = load_json.get('end', {})
            received = end.get('sum_received')
            if received is None and end.get('sum', {}).get('sender') is False:
                received = end['sum']
            if received is not None:
                load_delivery = {'received_mbps': received.get('bits_per_second', 0) / 1e6,
                    'lost_percent': received.get('lost_percent'), 'jitter_ms': received.get('jitter_ms'),
                    'tcp_retransmits': end.get('sum_sent', {}).get('retransmits'),
                    'note': 'iperf 全負載區間的接收端統計，與探測正式區間分開呈現'}
        reports.append({'run': run, 'manifest': manifest, 'probes': probes, 'clock': clocks,
            'load_delivery': load_delivery,
            'one_way_validated': False,
            'interpretation': '單向延遲未認證。此報告的 RTT／HTTP 回應時間使用發送端單調時鐘。',
            'sample_note': '分位數只包含有效回覆；逾時、錯誤與漏送另列。單輪結果不代表政策效果，樣本少時 p99 不穩定。'})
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
        m = report['manifest']
        if m.get('stage') != 1 or m.get('policy') not in ('A', 'B', 'C', 'D'):
            continue
        for slice_name, probe in report['probes'].items():
            if slice_name not in ('embb', 'urllc'):
                continue
            context = m.get('experiment_context', {})
            # Never pair repeat=1 from different matrices, or compare changed setups.
            key = (m.get('direction'), format(m.get('offered_mbps', 0), '.12g'), slice_name,
                   context.get('configuration_signature', 'legacy-unverified'), context.get('matrix', 'manual'))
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
                'policy_summary': {}, 'contrasts': [],
                'metric': '每個獨立輪次 p95 的平均差（不是將所有封包混合後的 p95）',
                'ci_method': '5000次輪次 bootstrap，95% percentile interval；至少5個獨立輪次／完整配對區組才輸出區間'}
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
        blocks.append('\n'.join(lines))
    return '\n\n'.join(blocks)


def write_report(paths, output):
    result = analyze(paths)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    atomic_json(output / 'summary.json', result)
    (output / 'report.html').unlink(missing_ok=True)
    (output / 'report.txt').write_text(text_report(result), encoding='utf-8')
    print(text_report(result), flush=True)
    print(f'\n文字報告：{output / "report.txt"}', flush=True)
    return result
