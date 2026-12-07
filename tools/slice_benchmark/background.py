"""Options and timing for the optional URLLC iperf stream."""
import math
import re
import time

URLLC_PORT = 5202
URLLC_FILE = 'iperf-urllc-client.json'


def urllc_options(rate, start, seconds, duration):
    if rate is None:
        if start is not None or seconds is not None:
            raise ValueError('--urllc-start / --urllc-seconds 需要搭配 --urllc，例如 --urllc 100K')
        return None
    match = re.fullmatch(r'(\d+(?:\.\d+)?)([KM]?)', rate.upper())
    if not match:
        raise ValueError('--urllc 請用正數 bps、K 或 M，例如 100K')
    bps = float(match[1]) * {'': 1, 'K': 1_000, 'M': 1_000_000}[match[2]]
    if not math.isfinite(bps) or bps < 1 or not bps.is_integer():
        raise ValueError('--urllc 換算後必須為正整數 bps')
    start = 15 if start is None else start
    seconds = 15 if seconds is None else seconds
    if not math.isfinite(start) or start < 0 or seconds <= 0 or start + seconds > duration:
        raise ValueError('URLLC 開始秒數須 ≥ 0，持續秒數須 > 0，且兩者相加不能超過正式量測時間')
    return {'bitrate_bps': int(bps), 'start_s': start, 'duration_s': seconds}


def urllc_command(cfg, direction, options, source):
    argv = ['ip', 'netns', 'exec', 'ue2', 'iperf3', '-B', source, '-c', cfg['mec'],
            '-p', str(URLLC_PORT), '-u', '-b', str(options['bitrate_bps']),
            '-l', '1200', '-t', str(options['duration_s']), '-i', '1', '-J', '--get-server-output']
    if direction == 'dl':
        argv.append('-R')
    return argv


def receiver_delivery(data):
    """Use the receiver's summary for both normal and reverse iperf."""
    end = data.get('end', {})
    received = end.get('sum_received')
    if received is None and end.get('sum', {}).get('sender') is False:
        received = end['sum']
    if not received:
        return None
    return {'received_mbps': received.get('bits_per_second', 0) / 1e6,
            'lost_percent': received.get('lost_percent'), 'jitter_ms': received.get('jitter_ms'),
            'tcp_retransmits': end.get('sum_sent', {}).get('retransmits'),
            'note': 'iperf 全負載區間的接收端統計，與探測正式區間分開呈現'}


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
