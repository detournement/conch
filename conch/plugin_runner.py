"""Activate enabled snapshots only. Importing Python means full host trust."""
from __future__ import annotations

import hashlib
import importlib.metadata as metadata
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import types

from . import plugins


def _entrypoint(name):
    discovered = metadata.entry_points()
    group = plugins.PLUGIN_ENTRYPOINT_GROUP
    entries = (discovered.select(group=group) if hasattr(discovered, 'select')
               else discovered.get(group, ()))
    matches = [ep for ep in entries if ep.name == name]
    if len(matches) != 1:
        raise ValueError(f'Expected exactly one installed {group} entry point named {name!r}')
    ep = matches[0]
    dist = getattr(ep, 'dist', None)
    if dist is None:  # Python 3.9
        dist = next(d for d in metadata.distributions() if ep in d.entry_points)
    digest = hashlib.sha256()
    files = dist.files
    if not files:
        raise ValueError('No installed file inventory for this plugin')
    # Looking up a dotted module imports its parent. Inspect only the top
    # level, and reject current-directory shadows before importing anything.
    top = ep.value.split(':', 1)[0].split('.', 1)[0].strip()
    spec = importlib.util.find_spec(top)
    if (not spec or not spec.origin or not any(
            Path(dist.locate_file(path)).resolve() == Path(spec.origin).resolve()
            for path in files if path.name == Path(spec.origin).name)):
        raise ValueError('Python entry point is shadowed or outside its distribution')
    for path in sorted(files, key=str):
        if path.suffix in ('.pyc', '.pyo'):
            continue
        if path.suffix in ('.pth', '.egg-link'):
            raise ValueError('Install a non-editable distribution to pin Python code')
        digest.update(str(path).encode() + b'\0')
        digest.update(hashlib.sha256(path.read_binary()).digest())
    return ep, dist.version, digest.hexdigest()


def entrypoint_source(source: str, dest: Path) -> None:
    name = source.split(':', 1)[1]
    ep, version, digest = _entrypoint(name)
    (dest / 'conch-plugin.json').write_text(json.dumps({
        'api': plugins.API_VERSION, 'name': name, 'native': 'plugin.py', 'version': version,
        'description': f'Installed Python entry point: {ep.value}',
    }))
    (dest / 'plugin.py').write_text(
        'from conch.plugin_runner import _load_entrypoint\n'
        f'def register(api):\n    _load_entrypoint(api, {ep.value!r}, {digest!r})\n')


def _load_entrypoint(api, value, digest):
    ep, _, current = _entrypoint(api.name)
    if current != digest or ep.value != value:
        raise ValueError('Python distribution changed; inspect and update before use')
    loaded = ep.load()
    register = getattr(loaded, 'register', loaded)
    if callable(register):
        register(api)


def _module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if not spec or not spec.loader:
        raise ValueError('Expected a Python source module')
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _native(record):
    import conch
    from .plugin_api import PluginAPI

    root = Path(record['root'])
    package = record.get('package') or '_plugin_' + record['digest'][:16]
    prefix = 'conch.' + package
    core = Path(__file__).parent
    if (not package.isidentifier() or hasattr(conch, package) or prefix in sys.modules
            or (core / (package + '.py')).exists()
            or ((core / package).is_dir() and not (core / package / 'conch-plugin.json').is_file())):
        raise ValueError(f'Package name already in use: {package!r}')
    try:
        init = root / '__init__.py'
        if init.is_file():
            module = _module(prefix, init)
        else:
            module = types.ModuleType(prefix)
            module.__path__ = [str(root)]
            sys.modules[prefix] = module
        setattr(conch, package, module)
        entry = root / record['native']
        if entry != init:
            child = _module(prefix + '.' + entry.stem, entry)
            setattr(module, entry.stem, child)
            module = child
        if hasattr(module, 'register'):
            module.register(PluginAPI(record))
    except BaseException:
        for key in tuple(sys.modules):
            if key == prefix or key.startswith(prefix + '.'):
                del sys.modules[key]
        if hasattr(conch, package):
            delattr(conch, package)
        raise


def _load(record):
    from .plugin_claude import activate
    activate(record)
    if record.get('native'):
        # Root can write into a 0500 snapshot even during later lazy imports.
        # Do not let CPython itself invalidate its integrity check in containers.
        if os.geteuid() == 0:
            sys.dont_write_bytecode = True
        _native(record)


def load_records(records, *, strict=False):
    failed = set()
    providers = {}
    for record in records:
        try:
            if (failed.intersection(record.get('requires', ())) or
                    failed.intersection(record.get('dependencies', ()))):
                raise ValueError('A required plugin failed to load')
            dependencies = set(record.get('dependencies', ()))
            dependencies.update(providers[cap] for cap in record.get('requires', ()))
            pins = {}
            for name in dependencies:
                parent = plugins.active_plugin(name)
                if not parent:
                    raise ValueError('A required plugin was revoked')
                pins[name] = parent['digest']
                pins.update(parent.get('dependency_digests', {}))
            if pins:
                record = dict(record, dependency_digests=pins)
            plugins._activate(record, _load)
            for cap in record.get('provides', ()):
                providers[cap] = record['name']
        except (Exception, SystemExit) as exc:
            # Never display a plugin exception body: it can contain secrets.
            name = record['name']
            problem = f'{name}: activation failed ({type(exc).__name__})'
            if strict:
                raise ValueError(problem) from None
            plugins._plugin_errors[name] = problem
            failed.add(name)
            failed.update(record.get('provides', ()))


def _validate():
    # No candidate may leak registrations or imported modules into the caller.
    records = json.load(sys.stdin)
    plugins._stamp = lambda: None
    plugins.load_builtin_plugins()
    load_records(records, strict=True)
    for name, provider in plugins.session_tool_providers():
        if plugins.plugin_owner('session_tool', name):
            if provider.tool_def()['function']['name'] != name:
                raise ValueError('Tool name does not match its definition')
    # A clean exit during an import is not a completed registration pass.
    raise SystemExit(_VALIDATED)


_VALIDATED = 73


def validate_activation(record, active):
    env = {key: os.environ[key] for key in ('HOME', 'XDG_CONFIG_HOME', 'PATH', 'LANG')
           if key in os.environ}
    try:
        result = subprocess.run([
            sys.executable, '-IB', '-c',
            'import sys;sys.path.insert(0,sys.argv[1]);from conch.plugin_runner import _validate;_validate()',
            str(Path(__file__).resolve().parent.parent),
        ], input=json.dumps(active).encode(), env=env, cwd=record['root'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    except subprocess.TimeoutExpired:
        raise ValueError('Plugin activation timed out; previous state retained') from None
    if result.returncode != _VALIDATED:
        raise ValueError('Plugin activation failed; check imports, dependencies and command conflicts. '
                         'Previous state retained.')


def busy(record):
    from .plugin_api import busy as job_busy
    if job_busy(record):
        return True
    kinds = record.get('supervises', ())
    if not kinds:
        return False
    import sqlite3
    from contextlib import closing
    from .kernel.model import BindingStatus
    from .kernel.store import default_kernel_db_path

    db = default_kernel_db_path()
    if not db.exists():
        return False
    statuses = tuple(BindingStatus.SUPERVISED)
    marks = ','.join('?' for _ in statuses)
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
            return any(conn.execute(
                f'SELECT 1 FROM resource_bindings WHERE kind=? AND status IN ({marks}) LIMIT 1',
                (kind, *statuses),
            ).fetchone() for kind in kinds)
    except sqlite3.Error as exc:
        raise ValueError('Cannot check supervised jobs in the kernel database') from exc
