"""Local plugin administration. Inspection and installation never start a model."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shlex
import sys

from . import plugin_store as store


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _show(record, *, detailed=False):
    state = 'enabled' if record.get('enabled') else 'disabled'
    print(f"{record['name']} {record['version']}  {state}")
    if detailed:
        for key in ('description', 'source', 'resolved_source', 'digest', 'provides', 'requires',
                    'dependencies', 'supervises', 'permissions', 'unsupported'):
            if record.get(key):
                print(f'  {key}: {json.dumps(record[key], ensure_ascii=True)}')
        for kind in ('commands', 'skills', 'agents'):
            names = record.get('components', {}).get(kind)
            if names:
                print(f'  {kind}: {", ".join(names)}')
        if record.get('native'):
            print('  Native Python runs with your full account permissions, not in a sandbox.')


def main(argv=None, *, config=None, state=None):
    parser = _Parser(prog='conch plugin', description=__doc__, add_help=False, allow_abbrev=False,
                     formatter_class=argparse.RawDescriptionHelpFormatter,
                     epilog='browse [QUERY] [--source MARKET]: search detournement/conch-plugins or a local/pinned index.\n'
                            'SOURCE: directory, https://host/repo.git#COMMIT[:dir], name@marketplace,\n'
                            'or python:NAME for an installed entry point. Inspect before trusting.\n'
                            'Install stages only. --trust enables code; native Python has full host access.\n'
                            'Claude prompt components only: no executable hooks, MCP servers, shell\n'
                            'expansion, tool grants or model overrides. Restart after enabling.')
    actions = ('list', 'browse', 'inspect', 'install', 'enable', 'disable', 'update', 'rollback', 'uninstall',
               'pending', 'jobs', 'approve', 'resume', 'deny')
    parser.add_argument('action', choices=actions, nargs='?', default='list')
    parser.add_argument('target', nargs='?', metavar='SOURCE|NAME|ID')
    parser.add_argument('--source', metavar='MARKET', help='browse a local directory or pinned Git marketplace')
    parser.add_argument('--trust', action='store_true', help='explicitly authorize this version and permissions')
    parser.add_argument('-h', '--help', action='store_true')
    try:
        args = parser.parse_args(argv)
        if args.help:
            parser.print_help()
            return 0
        action, target = args.action, args.target
        if args.trust and action not in ('enable', 'install', 'update', 'rollback'):
            raise ValueError(f'{action} does not accept --trust')
        if args.source is not None and (action != 'browse' or not args.source):
            raise ValueError('--source requires a marketplace and is only valid with browse')
        if action == 'browse':
            locator, rows = store.browse(target or '', args.source or '')
            if not locator.isprintable():
                raise ValueError('Invalid marketplace locator')
            print(f'Directory: {locator}')
            if not rows:
                print('No matching plugins.')
            for row in rows:
                name = row['name']
                version = row.get('version', '')
                print(f"\n{name} {version}  {row.get('description', '')}".rstrip())
                print(f"  conch plugin inspect {shlex.quote(name + '@' + locator)}")
            if rows:
                print('\nUse install with the same source to stage it. Review permissions before enabling.')
            return 0
        if action in ('list', 'pending') and target:
            raise ValueError(f'{action} takes no arguments')
        if action not in ('list', 'pending', 'jobs') and not target:
            raise ValueError(f'{action} needs a source, name or ID; see conch plugin --help')
        if action == 'list':
            rows = store.list_plugins()
            if not rows:
                print('No installed plugins. Try conch plugin browse.')
            for row in rows:
                _show(row)
            from .plugins import plugin_errors
            for name, error in plugin_errors().items():
                print(f'  {name}: {error}', file=sys.stderr)
            return 0
        if action in ('pending', 'jobs', 'approve', 'resume', 'deny'):
            from . import plugin_api
            from .plugins import load_builtin_plugins
            load_builtin_plugins()
            if config is None:
                from .config import load_config
                config = load_config()
            return plugin_api.command([action] + ([target] if target else []), config, state)
        if action == 'inspect':
            row = next((r for r in store.list_plugins() if r['name'] == target), None)
            _show(row or store.inspect_plugin(target), detailed=True)
            return 0
        if action in ('install', 'update'):
            row = store.install(target, trust=args.trust, update=action == 'update')
        elif action in ('enable', 'rollback'):
            row = getattr(store, action)(target, trust=args.trust)
        else:
            row = getattr(store, action)(target)
        if action == 'uninstall':
            print(f'Removed {target}. User data retained.')
        else:
            _show(row, detailed=True)
            if not row.get('enabled') and action != 'disable':
                print(f"Review access, then run conch plugin enable {row['name']} --trust.")
        print('Restart Conch and any running daemon to reload plugins.')
        return 0
    except (ValueError, OSError) as exc:
        print('Plugin: ' + ''.join(c if c.isprintable() else '?' for c in str(exc)), file=sys.stderr)
        return 1


def slash(arg, config, state=None):
    try:
        args = shlex.split(arg)
    except ValueError as exc:
        print(f'Plugin: {exc}', file=sys.stderr)
        return
    main(args, config=config, state=state)


def install_works(tokens, config):
    """Legacy shortcut into the same non-executing installer, not a pip fallback."""
    if tokens:
        main(['install', *tokens], config=config)
        return
    checkout = Path(__file__).parent / 'capitol'
    if (checkout / 'conch-plugin.json').is_file():
        main(['install', str(checkout)], config=config)
    else:
        print('Use /plugin inspect SOURCE and /plugin install SOURCE for the Works plugin.')
