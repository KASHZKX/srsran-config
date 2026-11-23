"""Operator-controlled RAN startup, preparation and first-stage measurements."""
import json
import os
from pathlib import Path
import random

from .common import LOAD_FACTORS, POLICIES, atomic_json
from .radio import Radio, active_du, fresh_id, require_host, require_ready_radio
from .workflow import (calibrate, control_directory, load_calibration, prepare_iperf,
                       require_iperf_preparation, trial)


def choice(prompt, values, default=None):
    suffix = f' [{default}]' if default is not None else ''
    answer = input(prompt + suffix + '：').strip()
    if not answer and default is not None:
        answer = str(default)
    if answer not in values:
        raise ValueError('請輸入 ' + ' / '.join(values))
    return answer


def build_matrix(repetitions, seed):
    rng = random.Random(seed)
    rows = []
    for repeat in range(1, repetitions + 1):
        block = [{'repeat': repeat, 'policy': policy, 'direction': direction, 'factor': factor}
                 for direction in ('ul', 'dl') for factor in LOAD_FACTORS for policy in POLICIES]
        rng.shuffle(block)
        rows.extend(block)
    return rows


def matrix_plan(repo, cfg, control, seed=20261123):
    du = require_ready_radio(cfg)
    calibration = load_calibration(control, repo, cfg, du)
    name = fresh_id('matrix')
    rows = build_matrix(cfg['repetitions'], seed)
    for index, row in enumerate(rows, 1):
        row.update(index=index, offered_mbps=row['factor'] * calibration[f'capacity_{row["direction"]}_mbps'])
    path = Path(control) / (name + '.json')
    atomic_json(path, {'run': name, 'stage': 1, 'seed': seed, 'conditions': rows,
                      'configuration_signature': calibration['signature'], 'calibration_run': calibration['run'], 'completed': [],
                      'execution': 'manual Core/RAN restart and preparation; one condition per explicit selection'})
    atomic_json(Path(control) / 'matrix-plan.json', {'path': str(path)})
    print(f'已建立 {len(rows)} 筆隨機條件：{path}\n此步只產生清單。選 4 可逐筆量測；每次 Core／RAN 重啟與政策切換均由你操作。', flush=True)
    return path


def run_trial(repo, root, cfg, control, policy):
    pointer = Path(control) / 'matrix-plan.json'
    source = choice('條件來源 1=手動單輪，2=矩陣下一筆', ('1', '2'), '1') if pointer.exists() else '1'
    if source == '1':
        selected = choice('政策', tuple(POLICIES), policy if policy in POLICIES else 'A')
        direction = choice('方向', ('ul', 'dl'), 'ul')
        factor = float(choice('背景負載倍數', tuple(f'{value:g}' for value in LOAD_FACTORS), '0'))
        mode = choice('模式 1=10秒演練，2=300秒正式單輪', ('1', '2'), '1')
        return trial(repo, root, cfg, control, selected, direction, factor,
                     seconds=10 if mode == '1' else None, warmup=2 if mode == '1' else None)
    path = Path(json.loads(pointer.read_text())['path'])
    plan = json.loads(path.read_text())
    if {row['factor'] for row in plan['conditions']} != set(LOAD_FACTORS):
        raise ValueError('此矩陣使用舊倍率；請選 5 建立 0／0.25／0.5C 新清單，原資料保留')
    complete = {r['index'] for r in plan['completed']}
    pending = next((r for r in plan['conditions'] if r['index'] not in complete), None)
    if pending is None:
        print('這份矩陣已完成；原始檔位置保存在清單內。', flush=True)
        return
    du = require_ready_radio(cfg, pending['policy'])
    calibration = load_calibration(control, repo, cfg, du)
    if (calibration['signature'] != plan['configuration_signature'] or
            calibration['run'] != plan['calibration_run']):
        raise ValueError('校準紀錄已變更，請重新產生矩陣清單')
    print(f'矩陣第 {pending["index"]}/{len(plan["conditions"])} 筆：政策 {pending["policy"]} / {pending["direction"].upper()} / {pending["factor"]:g}C = {pending["offered_mbps"]:.3f} Mbps', flush=True)
    if choice('開始正式單輪？1=開始，0=返回', ('0', '1'), '0') == '0':
        return
    archive = trial(repo, root, cfg, control, pending['policy'], pending['direction'], pending['factor'],
                    context={'matrix': plan['run'], 'seed': plan['seed'], 'repeat': pending['repeat'],
                             'index': pending['index'], 'factor': pending['factor']})
    plan['completed'].append({'index': pending['index'], 'archive': str(archive)})
    atomic_json(path, plan)


def latest_result(control):
    path = Path(control) / 'last-result.json'
    if not path.exists():
        print('尚無本選單完成的結果。', flush=True)
        return
    result = json.loads(path.read_text())
    if result.get('report'):
        report = Path(result['report']) / 'report.txt'
        if report.exists():
            print(report.read_text(), flush=True)
    elif result.get('calibration'):
        data = json.loads(Path(result['calibration']).read_text())
        print(f'容量 UL={data["capacity_ul_mbps"]:.3f} / DL={data["capacity_dl_mbps"]:.3f} Mbps', flush=True)
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)


def console(repo, root, cfg):
    require_host('ran')
    if os.geteuid() != 0:
        raise ValueError('請由操作者執行 sudo python3 tools/slice-benchmark console')
    control = control_directory(root)
    radio = Radio(repo, root, control, cfg)
    radio.acquire()
    try:
        while True:
            try:
                try:
                    policy = active_du()['policy']
                except ValueError:
                    policy = '未啟動'
                try:
                    calibration = load_calibration(control)
                    capacity = f'UL {calibration["capacity_ul_mbps"]:.3f} / DL {calibration["capacity_dl_mbps"]:.3f} Mbps'
                except ValueError:
                    capacity = '尚未校準'
                try:
                    du = require_ready_radio(cfg)
                    require_iperf_preparation(control, repo, cfg, du)
                    next_step = '選 3 開始 A 容量校準，或選 4 開始單輪'
                except (ValueError, RuntimeError):
                    next_step = '先由你重啟 Core，選 1 啟動 RAN，再選 2 準備 iperf' if policy == '未啟動' else '選 2 準備 iperf；若 RAN／PDU 異常，由你重啟 Core／RAN'
                print(f'\n=== 第一階段實驗選單 ===\n目前政策：{policy}｜容量：{capacity}\n建議下一步：{next_step}', flush=True)
                pointer = Path(control) / 'matrix-plan.json'
                if pointer.exists():
                    plan = json.loads(Path(json.loads(pointer.read_text())['path']).read_text())
                    if {row['factor'] for row in plan['conditions']} != set(LOAD_FACTORS):
                        print('目前矩陣使用舊倍率，請選 5 建立 0／0.25／0.5C 新清單。', flush=True)
                    completed = {r['index'] for r in plan['completed']}
                    pending = next((r for r in plan['conditions'] if r['index'] not in completed), None)
                    if pending:
                        print(f'矩陣下一筆 {pending["index"]}/{len(plan["conditions"])}：政策 {pending["policy"]} / {pending["direction"].upper()} / {pending["factor"]:g}C；先由你準備對應 Core／RAN，再選 2 → 4。', flush=True)
                print('1 啟動／重啟 RAN 六元件（cp→up→du→ue→ue2→gnu）\n2 準備 iperf（僅本機檢查，不開始流量）\n3 開始 A 容量校準（TCP 流量約6分鐘）\n4 開始單輪量測（探測與所選背景負載）\n5 產生隨機矩陣清單（不自動執行）\n6 查看最近結果\n0 結束（停止本入口建立的 RAN）', flush=True)
                action = choice('選擇', ('0', '1', '2', '3', '4', '5', '6'))
                if action == '0':
                    break
                if action == '1':
                    selected = choice('政策；請先由你完成 Core 重啟', tuple(POLICIES), 'A')
                    radio.restart(selected)
                elif action == '2':
                    prepare_iperf(repo, cfg, control)
                elif action == '3':
                    calibrate(repo, root, cfg, control)
                elif action == '4':
                    run_trial(repo, root, cfg, control, policy)
                elif action == '5':
                    seed = int(input('亂數種子 [20261123]：').strip() or '20261123')
                    matrix_plan(repo, cfg, control, seed)
                elif action == '6':
                    latest_result(control)
            except (ValueError, RuntimeError, OSError) as exc:
                print(f'\n本步尚未完成：{exc}\n原始資料保留。Core／RAN 重啟由你操作；本步不會自動重啟。', flush=True)
    except (EOFError, KeyboardInterrupt):
        print('\n離開選單。', flush=True)
    finally:
        radio.close()
