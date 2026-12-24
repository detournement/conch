"""Shared registration surface for core components and explicitly enabled plugins.

Registration must stay cheap: import adapters, tools and the mission kernel
inside callbacks, not at module scope. An owner only becomes visible after
all its registrations succeed. A changed installation revokes old callbacks;
restart the shell or daemon to pick up a new Python implementation.
"""
from __future__ import annotations

import importlib
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

API_VERSION = 1
BUILTIN_PLUGIN_MODULES = ('conch.fleet.plugin',)
PLUGIN_ENTRYPOINT_GROUP = 'conch.plugins'
_lock = threading.RLock()
_loaded = False
_loading = ''
_active: Dict[str, dict] = {}
_plugin_errors: Dict[str, str] = {}
_entries: Dict[str, Dict[str, tuple]] = {}
_generation = None


def _stamp():
    from .plugin_store import state_path

    try:
        info = state_path().stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_mtime_ns


def _check_revocations() -> None:
    global _generation
    if not _active or _loading:
        return
    try:
        stamp = _stamp()
        if stamp == _generation:
            return
        from .plugin_store import active_plugins
        records = active_plugins()
    except (OSError, ValueError):
        _active.clear()
        return
    # A dependent implementation can hold references into a replaced provider.
    # Reactivate that whole dependency chain only in a fresh interpreter.
    valid = set()
    provides = set()
    for row in records:
        name = row['name']
        if (name in _active and _active[name]['digest'] == row['digest']
                and valid.issuperset(row.get('dependencies', ()))
                and provides.issuperset(row.get('requires', ()))):
            valid.add(name)
            provides.update(row.get('provides', ()))
    for name in _active.keys() - valid:
        del _active[name]
    _generation = stamp


def active_plugin(name: str) -> Optional[dict]:
    with _lock:
        _check_revocations()
        return _active.get(name)


def plugin_owner(kind: str, name: str) -> str:
    """Keep the owner for revocation checks on previously issued clients."""
    return _entries.get(kind, {}).get(name, ('', None))[0]


def is_plugin_id(value: object) -> bool:
    """Recognize a plugin selection even when its owner is no longer enabled."""
    return isinstance(value, str) and value.strip().lower().startswith('plugin:')


def register_native(owner: str, kind: str, name: str, value: Any) -> None:
    """An API object retained after register() cannot create unowned entries."""
    with _lock:
        if not _loading or _loading != owner:
            raise ValueError('Register native extensions only inside register(api).')
        register_extension(kind, name, value)


def extension(kind: str, name: str) -> Any:
    """Look up a single live entry, including an installation change on disk."""
    with _lock:
        _check_revocations()
        owner, value = _entries.get(kind, {}).get(name, ('', None))
        return value if not owner or owner in _active else None


class ExtensionMap(Mapping):
    """Live, read-only projection for dispatch tables imported before activation."""

    def __init__(self, kind: str, project: Callable[[Any], Any]):
        self.kind = kind
        self.project = project

    def __getitem__(self, name):
        entry = extension(self.kind, name) if is_plugin_id(name) else None
        if entry is None:
            raise KeyError(name)
        return self.project(entry)

    def __iter__(self):
        return (name for name, _ in extensions(self.kind))

    def __len__(self):
        return len(extensions(self.kind))


def register_extension(kind: str, name: str, value: Any) -> None:
    with _lock:
        if _loading and kind in ('session_tool', 'mission_tool'):
            from .bgproc import PROCESS_TOOL_NAMES
            from .filetools import FILE_TOOL_NAMES

            if (name in FILE_TOOL_NAMES or name in PROCESS_TOOL_NAMES or name in {
                    'local_shell', 'interactive_terminal', 'ssh_remote', 'manage_tools',
                    'save_memory', 'conch_config', 'public_api', 'search_conversations',
                    'todo_list', 'personal_items', 'delegate_task', 'fan_out', 'code_intel',
                    'read_result', 'skill_manage', 'conch_introspect', 'web_fetch',
                    'api_layer', 'llamaidx_registry', 'mission_control',
            }):
                raise ValueError(f'Reserved tool: {name}')
            for scope in ('session_tool', 'mission_tool'):
                if name in _entries.get(scope, {}) and plugin_owner(scope, name) != _loading:
                    raise ValueError(f'Tool belongs to another plugin: {name}')
        group = _entries.setdefault(kind, {})
        if not name or name in group:
            raise ValueError(f'Duplicate or empty {kind} registration: {name!r}')
        group[name] = (_loading, value)


def extensions(kind: str) -> List[Tuple[str, Any]]:
    with _lock:
        _check_revocations()
        return [(name, value) for name, (owner, value) in _entries.get(kind, {}).items()
                if not owner or owner in _active]


def _activate(record, loader):
    global _loading
    name = record['name']
    with _lock:
        _loading = name
        try:
            loader(record)
            _active[name] = record
        except BaseException:
            for group in _entries.values():
                for key, (owner, _) in tuple(group.items()):
                    if owner == name:
                        del group[key]
            raise
        finally:
            _loading = ''


def load_builtin_plugins(*, refresh: bool = False) -> None:
    """Load builtins once. Never import a checkout or installed entry point by discovery."""
    global _loaded, _generation
    with _lock:
        if _loaded:
            if refresh:
                _check_revocations()
            return
        _loaded = True
        from .optional_packages import capture_status, setup_capture
        register_component(Component('capture', 'Capture', 'Local evidence capture',
                                     capture_status, setup_capture))
        for module in BUILTIN_PLUGIN_MODULES:
            try:
                importlib.import_module(module)
            except ImportError as exc:
                _plugin_errors[module] = f'ImportError: {exc}'
        try:
            _generation = _stamp()
            if _generation is not None:
                from .plugin_runner import load_records
                from .plugin_store import active_plugins
                load_records(active_plugins())
        except (OSError, ValueError) as exc:
            _plugin_errors['store'] = str(exc)


def plugin_errors() -> Dict[str, str]:
    return dict(_plugin_errors)


class SlashCommand:
    """handler(arg, config) returns None or a shell action, e.g. ('user_prompt', text)."""
    def __init__(self, name: str, spec: str, description: str,
                 handler: Callable[[str, dict], Any], help_lines: Tuple[str, ...] = ()):
        self.name = name
        self.spec = spec
        self.description = description
        self.handler = handler
        self.help_lines = help_lines


def register_slash_command(command: SlashCommand) -> None:
    if _loading:
        from .commands import BUILTIN_SLASH_COMMANDS, _LOOP_SLASH_COMMANDS, load_user_commands
        import re
        name = command.name
        if (not re.fullmatch(r'/[a-z0-9_][a-z0-9_.:-]*', name) or
                name in BUILTIN_SLASH_COMMANDS or name in _LOOP_SLASH_COMMANDS or
                name[1:] in load_user_commands()):
            raise ValueError(f'Invalid or reserved command: {name!r}')
    register_extension('command', command.name, command)


def slash_commands() -> List[SlashCommand]:
    return [value for _, value in extensions('command')]


def slash_handler(name: str) -> Optional[Callable[[str, dict], Any]]:
    with _lock:
        _check_revocations()
        owner, command = _entries.get('command', {}).get(name, ('', None))
        return command.handler if command and (not owner or owner in _active) else None


def register_session_tool_provider(name: str, provider: Any) -> None:
    """Supply build_session_client(config) and tool_def()."""
    register_extension('session_tool', name, provider)


def session_tool_providers() -> List[Tuple[str, Any]]:
    return extensions('session_tool')


def register_mission_tool_provider(name: str, provider: Any) -> None:
    """Supply build_mission_tool and attach_mission_control; deny by default."""
    register_extension('mission_tool', name, provider)


def mission_tool_providers() -> List[Tuple[str, Any]]:
    return extensions('mission_tool')


class Component:
    """An /install target. status(config) is cheap; setup(config[, args]) may prompt."""
    def __init__(self, name: str, title: str, summary: str,
                 status: Callable[[dict], str], setup: Callable[[dict], None]):
        self.name = name
        self.title = title
        self.summary = summary
        self.status = status
        self.setup = setup


def register_component(component: Component) -> None:
    if component.name == 'edge':
        raise ValueError('Reserved component: edge')
    register_extension('component', component.name, component)


def components() -> List[Component]:
    return [value for _, value in extensions('component')]


def register_skill_directory(name: str, provider: Callable[[], Path]) -> None:
    register_extension('skill_directory', name, provider)


def skill_directories() -> List[Path]:
    directories = []
    for name, provider in extensions('skill_directory'):
        try:
            directories.append(Path(provider()))
        except Exception as exc:
            _plugin_errors[f'skills:{name}'] = type(exc).__name__
    return directories


def register_folder_handler(kind: str, factory: Callable[..., Any]) -> None:
    """factory(target, store, config, log) supplies accepts, handle_drop and optional handle_verb."""
    register_extension('folder', kind, factory)


def folder_handler_factory(kind: str) -> Optional[Callable[..., Any]]:
    return dict(extensions('folder')).get(kind)


def register_daemon_service(factory: Callable[..., Any]) -> None:
    """factory(store, config, log=..., clock=...) supplies tick(stats)."""
    register_extension('daemon', str(len(_entries.get('daemon', {}))), factory)


def daemon_service_factories() -> List[Callable[..., Any]]:
    return [value for _, value in extensions('daemon')]


def register_credential_provider(provider: Any) -> None:
    """credentials(config) returns name, env_name, service, consumers, required,
    fingerprint and verify(timeout); optional setup_hint and verify_value(value,
    timeout). Return status and detail only, never secret bytes.
    """
    register_extension('credentials', str(len(_entries.get('credentials', {}))), provider)


def credential_providers() -> List[Any]:
    return [value for _, value in extensions('credentials')]
