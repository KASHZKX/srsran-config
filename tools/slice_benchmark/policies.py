"""Generate standalone DU configurations without replacing the active config."""
import copy
import json
from pathlib import Path
import shutil

from .common import atomic_json, sha256
from .config import load


EXPECTED_SLICES = [(1, 66051), (2, 1122867)]


def is_single_slice(policy):
    return policy['embb'] is None and policy['urllc'] is None


def apply_policy(du, policy):
    slices = du['cell_cfg'].get('slicing')
    if slices is not None and [(s['sst'], s['sd']) for s in slices] != EXPECTED_SLICES:
        raise ValueError('DU 的 UE／slice 對應不符本實驗')
    if is_single_slice(policy):
        # Single slice: no RRM policy members, so OCUDU puts both UEs' DRBs in its default DRB slice.
        du['cell_cfg'].pop('slicing', None)
        return
    if slices is None:
        raise ValueError('雙切片政策需要 DU 的 cell_cfg.slicing')
    for item, kind in zip(slices, ('embb', 'urllc')):
        item['sched_cfg'] = dict(policy[kind])


def generate(base, output, cfg=None):
    import yaml
    base, output = Path(base).resolve(strict=True), Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    source = yaml.safe_load(base.read_text())
    slices = source['cell_cfg']['slicing']
    if [(s['sst'], s['sd']) for s in slices] != EXPECTED_SLICES:
        raise ValueError('base must contain exactly slice 1:010203 then 2:112233')
    shutil.copy2(base, output / 'original-du_zmq.yml')
    index = {'base': str(base), 'base_sha256': sha256(base), 'policies': {}}
    for name, policy in (load() if cfg is None else cfg)['policies'].items():
        du = copy.deepcopy(source)
        apply_policy(du, policy)
        # Observation is the same in every policy. Preserve all radio/QoS settings.
        du.setdefault('metrics', {}).update(autostart_stdout_metrics=True, enable_log=True,
                                            enable_verbose=True)
        du['metrics'].setdefault('layers', {}).update(enable_sched=True, enable_rlc=True)
        target = output / name / 'du_zmq.yml'
        target.parent.mkdir()
        target.write_text(yaml.safe_dump(du, sort_keys=False))
        index['policies'][name] = dict(path=str(target), sha256=sha256(target), policy=policy)
    atomic_json(output / 'policies.json', index)
    return index
