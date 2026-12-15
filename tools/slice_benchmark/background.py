"""Background iperf options, timing and receiver output."""
from decimal import Decimal
import math
import re
import time

URLLC_FILE = 'iperf-urllc-client.json'


def urllc_options(cfg, rate, start=None, seconds=None):
    duration = cfg['duration_s']
    if rate is None:
        if start is not None or seconds is not None:
            raise ValueError('--urllc-start / --urllc-seconds 需要搭配 --urllc，例如 --urllc 100K')
        return None
    bps = Decimal(str(cfg['urllc_bitrate_kbps'])) * 1000
    if bps != bps.to_integral_value() or bps < 1:
        raise ValueError('urllc_bitrate_kbps must resolve to positive integer bps')
    if rate is not True:
        match = re.fullmatch(r'(\d+(?:\.\d+)?)([KM]?)', rate.upper())
        if not match or Decimal(match[1]) * {'': 1, 'K': 1_000, 'M': 1_000_000}[match[2]] != bps:
            raise ValueError('請在 experiment.json 設定 urllc_bitrate_kbps，再使用 --urllc')
    for value, key in ((start, 'urllc_start_s'), (seconds, 'urllc_duration_s')):
        if value is not None and value != cfg[key]:
            raise ValueError(f'請在 experiment.json 設定 {key}')
    start, seconds = cfg['urllc_start_s'], cfg['urllc_duration_s']
    if not math.isfinite(start) or start < 0 or seconds <= 0 or start + seconds > duration:
        raise ValueError('URLLC 開始秒數須 ≥ 0，持續秒數須 > 0，且兩者相加不能超過正式量測時間')
    return {'bitrate_bps': int(bps), 'start_s': start, 'duration_s': seconds}


def urllc_command(cfg, direction, options, source):
    argv = ['ip', 'netns', 'exec', 'ue2', 'iperf3', '-B', source, '-c', cfg['mec'],
            '-p', str(cfg['urllc_iperf_port']), '-u', '-b', str(options['bitrate_bps']),
            '-l', str(cfg['urllc_iperf_payload_bytes']), '-t', str(options['duration_s']),
            '-i', str(cfg['iperf_interval_s']), '-J', '--get-server-output']
    if direction == 'dl':
        argv.append('-R')
    return argv


def receiver_summary(data):
    end = data.get('end', {})
    received = end.get('sum_received')
    if received is None and end.get('sum', {}).get('sender') is False:
        received = end['sum']
    return received


def receiver_delivery(data):
    """Use the receiver's summary for both normal and reverse iperf."""
    received = receiver_summary(data)
    if not received:
        return None
    return {'received_mbps': received.get('bits_per_second', 0) / 1e6,
            'lost_percent': received.get('lost_percent'), 'jitter_ms': received.get('jitter_ms'),
            'tcp_retransmits': data.get('end', {}).get('sum_sent', {}).get('retransmits'),
            'note': 'iperf 全負載區間的接收端統計，與探測正式區間分開呈現'}


def receiver_table(data, direction):
    """Format the receiver's native UDP intervals in iperf's column order."""
    receiver = (data.get('server_output_json') or {}) if direction == 'ul' else data
    error = data.get('error') or receiver.get('error')
    rows = []
    for interval in receiver.get('intervals', []):
        row = interval.get('sum', {})
        if row.get('sender') is False and not row.get('omitted'):
            streams = interval.get('streams') or [{}]
            rows.append((streams[0].get('socket', 'SUM'), row))
    total = receiver_summary(data)
    if not rows and (error or not total):
        return []

    def format_row(stream_id, row):
        start, end = row['start'], row['end']
        interval = f'{start:.2f}-{end:.2f} sec'
        transfer = f'{row["bytes"] / 1024:.2f} KBytes'
        bitrate = f'{row["bits_per_second"] / 1000:.2f} Kbits/sec'
        jitter = f'{row["jitter_ms"]:.3f} ms' if row.get('jitter_ms') is not None else '—'
        lost = row.get('lost_packets')
        total = row.get('packets')
        percentage = row.get('lost_percent')
        loss = f'{lost}/{total} ({percentage:.2f}%)' if None not in (lost, total, percentage) else '—'
        return f'[{stream_id:>3}]  {interval:<19} {transfer:>14} {bitrate:>17} {jitter:>11} {loss:>22}'

    heading = (f'[ ID]  {"Interval":<19} {"Transfer":>14} {"Bitrate":>17} {"Jitter":>11} '
               f'{"Lost/Total Datagrams":>22}')
    lines = [heading]
    lines.extend(format_row(stream_id, row) for stream_id, row in rows)
    if not error and total and total.get('sender') is not True:
        stream_id = rows[0][0] if rows else total.get('socket', 'SUM')
        lines.extend(['-' * len(heading), format_row(stream_id, total) + '  receiver'])
    return lines


def urllc_timing(data, anchor, requested, launched, measure_start, measure_end, seconds):
    """Bracket the first packet using the launch time and iperf's second-resolution clock."""
    offset = anchor['wall_ns'] - anchor['mono_ns']
    current_offset = time.time_ns() - time.monotonic_ns()
    if abs(offset - current_offset) >= 1_000_000_000:
        raise ValueError('URLLC iperf 期間時鐘跳變，無法對齊探測')
    try:
        start = data['start']['timestamp']['timesecs'] * 1_000_000_000
        duration = data['end']['sum_sent']['seconds']
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError('缺少 URLLC iperf 發送時間或區間') from exc
    earliest = max(launched, start - max(offset, current_offset) - 1_000_000)
    latest = start + 1_001_000_000 - min(offset, current_offset)
    if not math.isfinite(duration) or duration < seconds - 0.1 or latest < earliest:
        raise ValueError('URLLC iperf 未完成指定時間，或時間資訊無效')
    if earliest + round(duration * 1e9) > measure_end:
        raise ValueError('URLLC iperf 實際傳送超出正式量測時間；請提早啟動或縮短持續時間')
    overlap_start = max(latest, measure_start)
    overlap_end = min(earliest + round(duration * 1e9), measure_end)
    if overlap_end <= overlap_start:
        raise ValueError('URLLC iperf 與正式探測沒有可確認的重疊區間')
    return {'requested_start_mono_ns': requested, 'launch_mono_ns': launched,
            'earliest_start_mono_ns': earliest, 'latest_start_mono_ns': latest,
            'duration_s': duration, 'overlap_start_mono_ns': overlap_start,
            'overlap_end_mono_ns': overlap_end}
