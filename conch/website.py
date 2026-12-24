"""Entry point for the verified website archive, not the installed CLI."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path

from . import __version__, installation, readiness, recovery, update
from .installation import InstallError
from .launchers import _read, _save, repair_launcher

_TOOLS = ('conch', 'conch-ask', 'conch-chat', 'conch-keys', 'conch-edge', 'conch-controller',
          'conch-worker', 'conch-hostctl', 'conch-capture-host')


def _owned(path):
    """Only publish into a private user's tree, never a system prefix or shared link."""
    home = Path.home().resolve()
    if (not path.is_absolute() or '..' in path.parts or home not in path.resolve().parents
            or any(c in str(path) for c in '\n\r:')):
        raise InstallError(f'Unsafe installer destination: {path}. Use a dedicated directory under HOME.')
    for parent in (path, *path.parents):
        if parent == Path.home() or parent == home:
            break
        if parent.is_symlink() or (parent.exists() and (
                not parent.is_dir() or parent.stat().st_uid != os.getuid() or parent.stat().st_mode & 0o022)):
            raise InstallError(f'Unsafe or shared directory: {parent}. Repair its ownership and permissions.')


def _existing(target, method):
    """Prove ownership without starting an old interpreter (including its .pth files)."""
    matches = list(target.glob('lib/python*/site-packages/conch_shell-*.dist-info'))
    if len(matches) != 1 or matches[0].resolve() != matches[0]:
        raise InstallError('Cannot identify a unique conch-shell distribution. Repair it with its original installer.')
    for name in ('METADATA', 'RECORD', 'entry_points.txt', 'direct_url.json'):
        path = matches[0] / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise InstallError('Unsafe distribution metadata. Repair it with its original installer.')
    dist = metadata.Distribution.at(matches[0])
    if (not any(ep.group == 'console_scripts' and ep.name == 'conch' and ep.value == 'conch.app:main'
                for ep in dist.entry_points)
            or not any(Path(dist.locate_file(item)).resolve() == target / 'bin/conch' for item in dist.files or ())):
        raise InstallError('The existing launcher does not belong to conch-shell. Use the original installer.')
    direct = json.loads(dist.read_text('direct_url.json') or '{}')
    if not isinstance(direct, dict) or direct.get('dir_info') is not None:
        raise InstallError('Editable installation: run ./install.sh in the original checkout instead.')
    for manager, name in (('uv', 'uv-receipt.toml'), ('pipx', 'pipx_metadata.json')):
        path = target / name
        if path.is_symlink() or path.is_file() != (method == manager):
            raise InstallError('Conflicting manager receipts. Use the original manager to repair this installation.')
    if method == 'pipx':
        receipt = json.loads((target / 'pipx_metadata.json').read_bytes())
        package = receipt['main_package']
        if (package['package'] != 'conch-shell' or package.get('pinned') or receipt.get('injected_packages')
                or package.get('include_dependencies') or package.get('suffix')):
            raise InstallError('Custom or pinned pipx tool. Preserve its options using its original manager.')
    if method == 'uv':
        receipt = (target / 'uv-receipt.toml').read_text()
        requirements = receipt.split('entrypoints', 1)[0]
        if re.findall(r'\bname\s*=\s*"([^"]+)"', requirements) != ['conch-shell']:
            raise InstallError('Custom uv tool requirements. Preserve its options using its original manager.')


def _destinations(target, directory):
    for name in _TOOLS:
        path = directory / name
        if os.path.lexists(path) and (not path.is_symlink() or path.resolve() != target / 'bin' / name):
            raise InstallError(f'Conflicting launcher: {path}. Move or repair that installation before retrying.')


def _prefix(path):
    # A generated TOML basic string uses the same escaping as JSON for paths.
    return json.dumps(str(path) + '/', ensure_ascii=False)[:-1]


def _manager_build(method, staged, home, target, launcher, archive, source):
    """Run the real manager with both its environment and public bin in scratch."""
    tools, public = home / 'tools', home / 'bin'
    spec = 'conch-shell @ ' + archive.as_uri()
    python = Path(sys.executable).resolve()
    if method == 'uv':
        command = ['uv', 'tool', 'install', '--python', python, spec]
        built = tools / 'conch-shell'
    else:
        command = ['pipx', 'install', '--python', python, spec]
        built = tools / 'venvs/conch-shell'
    env = dict(UV_TOOL_DIR=str(tools), UV_TOOL_BIN_DIR=str(public), UV_PYTHON_DOWNLOADS='never',
               PIPX_HOME=str(tools), PIPX_BIN_DIR=str(public))
    installation._run(command, home, f'Building {method} candidate', 600, extra_env=env)
    if built.is_symlink() or not (built / 'pyvenv.cfg').is_file():
        raise InstallError(f'{method} did not create an isolated tool; check its version.')
    if method == 'uv':
        receipt = built / 'uv-receipt.toml'
        text = receipt.read_text().replace(_prefix(public), _prefix(launcher.parent))
        requirement = 'path = ' + json.dumps(str(archive), ensure_ascii=False)
        if requirement not in text:
            raise InstallError('Unexpected uv receipt. Upgrade uv and retry.')
        receipt.write_text(text.replace(requirement, 'url = ' + json.dumps(source)))
    else:
        receipt = built / 'pipx_metadata.json'
        data = json.loads(receipt.read_bytes())
        data['main_package']['package_or_url'] = 'conch-shell @ ' + source
        receipt.write_text(json.dumps(data, ensure_ascii=False).replace(_prefix(built), _prefix(target)))
        # Older pipx shares pip via an absolute .pth. Keep this generation
        # self-contained without writing to the user's shared libraries.
        for pth in built.glob('lib/python*/site-packages/pipx_shared.pth'):
            shared = Path(pth.read_text().strip()).resolve()
            if tools / 'shared' not in shared.parents:
                raise InstallError('Unexpected pipx shared library directory; upgrade pipx and retry.')
            shared.rename(built / '.pipx-shared')
            pth.write_text(os.path.relpath(built / '.pipx-shared', pth.parent) + '\n')
    installation._retarget(built, built, staged)
    os.replace(built, staged)
    interpreter = staged / 'bin/python'
    check = (['uv', 'pip', 'check', '--python', interpreter] if shutil.which('uv') else
             [interpreter, '-I', '-m', 'pip', 'check'])
    installation._run(check, home, 'Dependency check')


def _publish(target, launcher, method, record, state, remember):
    _destinations(target, launcher.parent)
    launcher.parent.mkdir(parents=True, exist_ok=True)
    for name in _TOOLS:
        entry, link = target / 'bin' / name, launcher.parent / name
        if not entry.is_file() or entry.is_symlink() or not os.access(entry, os.X_OK):
            raise InstallError(f'Missing or unsafe console script: {name}.')
        if not link.is_symlink():
            remember(link, entry, None, None)
            link.symlink_to(entry)
    _destinations(target, launcher.parent)
    report = repair_launcher(launcher, before_write=remember)
    if not report.usable:
        raise InstallError('Shell startup needs attention: ' + '; '.join(report.conflicts))
    for name, text in [('install-method', method + '\n'), ('install-source', record)]:
        path = state / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise InstallError(f'Unsafe installation record: {path}')
        old = _read(path)
        if old != text:
            _save(path, text, old, Path.home(), report)
    if report.conflicts:
        raise InstallError('; '.join(report.conflicts))


def _checkout(target, commit):
    root = target.parent
    ref = os.environ.get('CONCH_INSTALL_REF') or 'edge'
    _, remote, upstream, _ = update._checkout_state(root)
    url = update._git(root, 'remote', 'get-url', '--', remote, read_only=True).stdout.strip()
    if (ref not in ('edge', 'main') or not commit or upstream != 'refs/heads/' + ref
            or url.rstrip('/').removesuffix('.git') not in (
                'https://github.com/detournement/conch', 'git@github.com:detournement/conch')):
        raise InstallError('Checkout upstream does not match the selected official branch. '
                           'Use ./install.sh in that checkout; no branch or launcher was redirected.')
    if target.exists() and not any(target.glob('lib/python*/site-packages/conch_shell-*.dist-info')):
        raise InstallError('Unregistered .venv in this checkout. Inspect it and run ./install.sh explicitly.')
    update.update_checkout_installation(root, expected_commit=commit)


def install(method, target, launcher, existing, archive, source, resolved, commit, digest, verified):
    """Deploy exactly the inspected archive; never start onboarding or a provider."""
    _owned(target)
    target = target.parent.resolve() / target.name
    if method == 'checkout':
        _checkout(target, commit)
    else:
        state = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'conch'
        _owned(state)
        _owned(launcher.parent)
        _destinations(target, launcher.parent)
        if target.exists() != existing:
            raise InstallError('Installation target changed or has no launcher. Repair the original installation first.')
        target.parent.mkdir(parents=True, exist_ok=True)
        directory = installation.preflight(target, launcher, fresh=not existing, manager=method)
        stamp = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
        record = (f'installed_at={stamp}\nsource={source}\nresolved={resolved}\nsha256={digest}\n'
                  f'verified={"yes" if verified else "no"}\n')
        if commit:
            record += f'commit={commit}\n'
        with recovery.locked(directory):
            original = recovery._id(target)
            if bool(original) != existing:
                raise InstallError('Installation changed. Inspect the selected launcher and retry.')
            if existing:
                _existing(target, method)

            def build(staged, home):
                _manager_build(method, staged, home, target, launcher, archive, source)

            def publish(remember):
                _publish(target, launcher, method, record, state, remember)

            installation.deploy(target, directory, archive, source=record, snapshot=readiness.fingerprint(),
                                launcher=launcher, rebuild=True, build=None if method == 'venv' else build,
                                publish=publish, expected_version=__version__)
    print(f'Selected launcher: {launcher}\nFor new shells: exec $SHELL -l; command -v conch')
    print('Installed, but setup is unverified. No login or model request was attempted.')
    print(f'For interactive setup run: {shlex.quote(str(launcher))} setup')
