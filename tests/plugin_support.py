"""Opt integration fixtures into source plugins without touching a user's plugin store."""
import importlib
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from conch import plugins


@contextmanager
def enabled(*names):
    plugins.load_builtin_plugins()
    entries = {kind: dict(group) for kind, group in plugins._entries.items()}
    records = dict(plugins._active)
    # Registration modules import only other registration modules at module scope.
    # Leave product implementations alone so fixtures can patch classes normally.
    def register(record):
        prefix = 'conch.' + record['package'] + '.'
        for module in tuple(sys.modules):
            if module == prefix + 'plugin' or (module.startswith(prefix) and module.endswith('_plugin')):
                del sys.modules[module]
                package, _, child = module.rpartition('.')
                if hasattr(sys.modules[package], child):
                    delattr(sys.modules[package], child)
        importlib.import_module(prefix + 'plugin')

    with patch.object(plugins, '_entries', entries), patch.object(plugins, '_active', records), \
            patch.object(plugins, '_check_revocations', lambda: None):
        for name in names:
            if name in records:
                continue
            root = Path(plugins.__file__).parent / ('capitol' if name == 'works' else name)
            record = json.loads((root / 'conch-plugin.json').read_text())
            record.update(root=str(root), enabled=True, digest=('a' if name == 'works' else 'b') * 64)
            plugins._activate(record, register)
        yield
