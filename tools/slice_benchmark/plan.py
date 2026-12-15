import random
from .common import POLICIES, atomic_json
from .config import load, trial_factors
from pathlib import Path
from .radio import fresh_id, require_ready_radio
from .workflow import load_calibration

def build_matrix(repetitions, seed, factors=None):
    if factors is None:
        factors = trial_factors(load())
    rng = random.Random(seed)
    rows = []
    for repeat in range(1, repetitions + 1):
        block = [{'repeat': repeat, 'policy': policy, 'direction': direction, 'factor': factor}
                 for direction in ('ul', 'dl') for factor in factors for policy in POLICIES]
        rng.shuffle(block)
        rows.extend(block)
    return rows


def matrix_plan(repo, cfg, control, seed=20261123):
    du = require_ready_radio(cfg)
    calibration = load_calibration(control, repo, cfg, du)
    name = fresh_id('matrix')
    rows = build_matrix(cfg['repetitions'], seed, trial_factors(cfg))
    for index, row in enumerate(rows, 1):
        row.update(index=index, offered_mbps=row['factor'] * calibration[f'capacity_{row["direction"]}_mbps'])
    path = Path(control) / (name + '.json')
    atomic_json(path, {'run': name, 'stage': 1, 'seed': seed, 'conditions': rows,
                      'configuration_signature': calibration['signature'], 'calibration_run': calibration['run'], 'completed': [],
                      'execution': 'manual Core/RAN restart and preparation; one condition per explicit selection'})
    atomic_json(Path(control) / 'matrix-plan.json', {'path': str(path)})
    print(f'已建立 {len(rows)} 筆隨機條件：{path}\n此步只產生清單。選 4 可逐筆量測；每次 Core／RAN 重啟與政策切換均由你操作。', flush=True)
    return path
