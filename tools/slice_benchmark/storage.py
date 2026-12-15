"""Small persistent results; raw run data is opt-in and otherwise temporary."""
import os
from pathlib import Path
import shutil


def discard(run):
    """Delete only a new, stopped temporary run, never historical experiment data."""
    if not run.state.get('temporary'):
        return
    if run.state.get('processes'):
        raise RuntimeError('temporary run still owns processes; retained for safe cleanup')
    directory = run.directory
    if directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError('refusing to remove a symlink runtime')
    if directory.stat().st_uid != os.geteuid():
        raise ValueError('temporary run owner mismatch')
    shutil.rmtree(directory.parent)


def source_config(path):
    """Resolve validated diagnostic-only copies without invalidating capacity C."""
    import json
    from .common import sha256
    path = Path(path)
    metadata = path.with_suffix('.source.json')
    if not metadata.exists():
        return path
    record = json.loads(metadata.read_text())
    source = Path(record['source'])
    if sha256(path) != record['effective_sha256'] or sha256(source) != record['source_sha256']:
        raise ValueError('radio configuration changed after launch; restart and prepare again')
    return source


def write_du(source, target, du, policy):
    import json
    import yaml
    from .common import sha256
    from .policies import apply_policy
    apply_policy(du, policy)
    target.write_text(yaml.safe_dump(du, sort_keys=False))
    target.with_suffix('.source.json').write_text(json.dumps({
        'source': str(source.resolve()), 'source_sha256': sha256(source),
        'effective_sha256': sha256(target)}))


def quiet_radio_configs(repo, destination, policy, settings):
    """Change capture/logging only; leave source configs and network settings intact."""
    import configparser
    import yaml
    repo, destination = Path(repo), Path(destination)
    destination.mkdir()
    for name in ('cu_cp.yml', 'cu_up.yml', 'du_zmq.yml'):
        source = (repo / 'benchmark/policies' / policy if name == 'du_zmq.yml'
                  else repo / 'multi-ue') / name
        cfg = yaml.safe_load(source.read_text())
        cfg.setdefault('log', {}).update(filename=os.devnull, all_level='warning')
        for key in cfg.get('pcap', {}):
            if key.endswith('_enable'):
                cfg['pcap'][key] = False
            elif key.endswith('_filename'):
                cfg['pcap'][key] = os.devnull
        if 'metrics' in cfg:
            cfg['metrics'].update(autostart_stdout_metrics=False, enable_log=False,
                                  enable_verbose=False)
        target = destination / name
        if name == 'du_zmq.yml':
            write_du(source, target, cfg, settings)
        else:
            target.write_text(yaml.safe_dump(cfg, sort_keys=False))
    for name in ('ue.conf', 'ue2.conf'):
        cfg = configparser.ConfigParser(inline_comment_prefixes=('#', ';'))
        cfg.read(repo / 'multi-ue' / name)
        cfg['log']['filename'] = os.devnull
        for key in cfg['log']:
            if key.endswith('_level'):
                cfg['log'][key] = 'none'
        cfg['pcap']['enable'] = 'none'
        for key in cfg['pcap']:
            if key.endswith('_filename'):
                cfg['pcap'][key] = os.devnull
        with (destination / name).open('w') as stream:
            cfg.write(stream)
    shutil.copyfile(repo / 'multi-ue/multi_ue_scenario.grc', destination / 'multi_ue_scenario.grc')
    return destination
