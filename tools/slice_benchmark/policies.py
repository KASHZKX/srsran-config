"""Generate standalone DU configurations without replacing the active config."""
import copy
import json
from pathlib import Path
import shutil

from .common import POLICIES, atomic_json, sha256


def generate(base, output):
    import yaml
    base, output = Path(base).resolve(strict=True), Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    source = yaml.safe_load(base.read_text())
    slices = source['cell_cfg']['slicing']
    if [(s['sst'], s['sd']) for s in slices] != [(1, 66051), (2, 1122867)]:
        raise ValueError('base must contain exactly slice 1:010203 then 2:112233')
    shutil.copy2(base, output / 'original-du_zmq.yml')
    index = {'base': str(base), 'base_sha256': sha256(base), 'policies': {}}
    for name, policy in POLICIES.items():
        cfg = copy.deepcopy(source)
        for item, kind in zip(cfg['cell_cfg']['slicing'], ('embb', 'urllc')):
            item['sched_cfg'] = dict(zip(('min_prb_policy_ratio', 'max_prb_policy_ratio', 'priority'),
                                        policy[kind]))
        # Observation is the same in every policy. Preserve all radio/QoS settings.
        cfg.setdefault('metrics', {}).update(autostart_stdout_metrics=True, enable_log=True,
                                            enable_verbose=True)
        cfg['metrics'].setdefault('layers', {}).update(enable_sched=True, enable_rlc=True)
        target = output / name / 'du_zmq.yml'
        target.parent.mkdir()
        target.write_text(yaml.safe_dump(cfg, sort_keys=False))
        index['policies'][name] = dict(path=str(target), sha256=sha256(target), policy=policy)
    atomic_json(output / 'policies.json', index)
    return index
