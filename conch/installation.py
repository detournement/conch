"""Shared checkout installer and self-update transaction. No provider requests."""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import __version__, config, readiness, recovery
from .keys import identity
from .launchers import repair_launcher


class InstallError(RuntimeError):
    pass


def recovery_dir(target, root=None, *, manager=None):
    if root is not None and (root / '.git').exists():
        from .update import _git_path
        return _git_path(root, 'conch-environment').absolute()
    # Both managers enumerate *every* subdirectory of the tool root. A
    # journal there breaks `uv tool list` and looks like a broken pipx tool.
    # Fresh installs tell us the owner; subsequent updates/rollback have a
    # receipt. Do not move an ordinary venv's lock based on its name alone.
    if manager is None:
        if (target / 'uv-receipt.toml').is_file():
            manager = 'uv'
        elif (target / 'pipx_metadata.json').is_file():
            manager = 'pipx'
    if manager in ('uv', 'pipx'):
        key = hashlib.sha256(os.fsencode(target.resolve())).hexdigest()[:16]
        return target.parent.parent / f'.conch-{manager}-{key}-recovery'
    return target.parent / ('.' + target.name.lstrip('.') + '-conch-recovery')


def preflight(target, launcher, *, root=None, fresh=False, manager=None):
    """Static only: never execute another PATH entry, shell startup file or daemon."""
    if sys.version_info < (3, 9):
        raise InstallError('Python 3.9 or newer is required.')
    print(f'Python: {sys.executable}\nEnvironment: {target}\nLauncher: {launcher}')
    print(f'Conch {__version__} | Config: {Path(config.get_config_path()).parent}')
    owner = manager or ('checkout' if root else 'pipx' if (target / 'pipx_metadata.json').is_file()
                        else 'uv tool' if (target / 'uv-receipt.toml').is_file() else 'venv')
    print(f'Installation owner: {owner}')
    paths = identity.binaries_on_path()
    for i, path in enumerate(paths):
        print(('PATH selects: ' if i == 0 else 'Other copy: ') + str(path))
    if not target.is_absolute() or target.is_symlink() or target == Path(sys.base_prefix):
        raise InstallError('Refusing a shared system Python or symlinked environment. Use an isolated Conch installation.')
    if not target.parent.is_dir() or not os.access(target.parent, os.W_OK | os.X_OK):
        raise InstallError('Environment parent is not writable. Repair ownership; do not use sudo.')
    if not fresh or target.exists():
        if (not target.is_dir() or target.stat().st_uid != os.getuid()
                or not (target / 'pyvenv.cfg').is_file() or not (target / 'bin/python').is_file()):
            raise InstallError('Not a user-owned virtual environment. Use the original installer for this copy.')
        for part in ('pyvenv.cfg', 'bin', 'lib'):
            if (target / part).is_symlink():
                raise InstallError(f'Unsafe environment link: {part}. Repair it before updating.')
        if re.search(r'(?im)^\s*include-system-site-packages\s*=\s*true\s*$',
                     (target / 'pyvenv.cfg').read_text()):
            raise InstallError('System site packages are enabled. Use a dedicated Conch environment.')
        for packages in (target / 'lib').glob('python*/site-packages'):
            if packages.is_symlink() or packages.parent.is_symlink():
                raise InstallError('Shared site-packages cannot be updated safely.')
            if fresh and root is not None:
                import json
                from urllib.parse import unquote, urlsplit

                for dist in packages.glob('conch_shell-*.dist-info'):
                    direct = dist / 'direct_url.json'
                    if not direct.is_file() or direct.is_symlink():
                        raise InstallError('Existing Conch has no safe checkout provenance. Use its original installer.')
                    source = json.loads(direct.read_bytes())
                    if (not isinstance(source, dict) or not isinstance(source.get('url'), str)
                            or urlsplit(source['url']).scheme != 'file'
                            or Path(unquote(urlsplit(source['url']).path)).resolve() != root):
                        raise InstallError('Existing environment belongs to another Conch source. Use its original installer.')
    if root is not None and fresh:
        shell = Path(os.environ.get('SHELL', '/bin/zsh')).name
        if shell in ('bash', 'zsh'):
            profile = (Path(os.environ.get('ZDOTDIR') or Path.home()) / '.zshrc'
                       if shell == 'zsh' else Path.home() / '.bashrc')
            if profile.is_symlink() or Path.home().resolve() not in profile.resolve().parents:
                raise InstallError('Unsafe shell profile destination. Install the widget manually.')
    if root is not None and target != root / '.venv':
        raise InstallError('Checkout launcher and Python disagree. Run ./install.sh in the intended checkout.')
    if not fresh and paths and paths[0].resolve() not in {launcher.resolve(), (target / 'bin/conch').resolve()}:
        raise InstallError('PATH selects a different Conch. Select the intended environment before updating.')
    if launcher.is_file():
        report = repair_launcher(launcher, check=True)
        if report.conflicts:
            raise InstallError('Launcher conflict: ' + '\n'.join(report.conflicts))
        if report.pending:
            print('Shell startup needs repair; no profile has been changed.')
    elif not fresh:
        raise InstallError('Cannot identify the selected launcher. Repair it with the original installer.')
    directory = recovery_dir(target, root, manager=manager)
    if directory.is_symlink():
        raise InstallError('Refusing a linked recovery directory.')
    if directory.parent.stat().st_dev != target.parent.stat().st_dev:
        raise InstallError('Recovery storage and environment must be on the same filesystem.')
    if directory.exists():
        if directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
            raise InstallError('Unsafe recovery directory ownership or permissions.')
        with recovery.locked(directory):
            record = recovery._read(directory)
        if record and record['state'] == 'prepared':
            raise InstallError('Interrupted activation. Run: ' + recovery.command(directory))
    required = 32 * 1024 * 1024
    if target.is_dir():
        for base, _, files in os.walk(target):
            required += sum((Path(base) / name).lstat().st_size for name in files)
    if shutil.disk_usage(target.parent).free < required:
        raise InstallError('Not enough free space for a staged environment. Free space and retry.')
    print(readiness.report())
    readiness.fingerprint()  # --check must also refuse unreadable or linked state
    return directory


def _environment(home):
    # Build backends and --version checks have no reason to inherit model
    # keys, user pip config, MCP secrets, or the live Conch state directory.
    env = {name: os.environ[name] for name in ('PATH', 'LANG', 'LC_ALL', 'SYSTEMROOT',
                                               'SSL_CERT_FILE', 'SSL_CERT_DIR')
           if name in os.environ}
    env.update(HOME=str(home), PIP_CONFIG_FILE=os.devnull, PIP_USER='0', PIP_NO_INPUT='1',
               PIP_DISABLE_PIP_VERSION_CHECK='1', UV_NO_CONFIG='1', GIT_TERMINAL_PROMPT='0',
               PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1')
    return env


def _run(command, home, action, timeout=60, *, extra_env=None):
    env = _environment(home)
    if extra_env:
        env.update(extra_env)
    if 'SSH_AUTH_SOCK' in os.environ and any(str(arg).startswith('conch-shell @ git+ssh://') for arg in command):
        env['SSH_AUTH_SOCK'] = os.environ['SSH_AUTH_SOCK']
    try:
        result = subprocess.run(command, cwd=home, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise InstallError(f'{action} timed out. Check connectivity and retry.') from None
    if result.returncode:
        # A build backend can print arbitrary values. Do not relay its output.
        raise InstallError(f'{action} failed (exit {result.returncode}). Check Python, dependencies and the source; retry.')
    return result.stdout.decode('utf-8', 'replace').strip()


def _retarget(directory, old, new):
    """Only interpreter lines of generated scripts; never touch package data."""
    source, destination = os.fsencode(old) + b'/', os.fsencode(new) + b'/'
    for path in (directory / 'bin').iterdir():
        if path.is_symlink() or not path.is_file():
            continue
        if path.name in ('activate', 'activate.csh', 'activate.fish', 'Activate.ps1'):
            content = path.read_bytes()
            if os.fsencode(old) in content:
                path.write_bytes(content.replace(os.fsencode(old), os.fsencode(new)))
            continue
        with path.open('rb') as stream:
            first = stream.readline(4096)
            if not first.startswith(b'#!'):
                continue
            header = first + stream.readline(4096) if b'/sh' in first else first
            if source not in header:
                continue
            rewritten = header.replace(source, destination) + stream.read()
        path.write_bytes(rewritten)


def _build(staged, target, spec, editable, home, uv):
    python = staged / 'bin/python'
    if target is not None and target.exists():
        # Preserve the manager's metadata and optional dependencies, not
        # hard links to files that the installer might overwrite in place.
        shutil.copytree(target, staged, dirs_exist_ok=True, symlinks=True,
                        ignore=shutil.ignore_patterns('__pycache__'))
        staged.chmod(0o700)
        _retarget(staged, target, staged)
    else:
        # Linux venv can link bin/python to the spelling used to invoke
        # Python. A temporary PATH shim must not become a runtime dependency.
        command = [Path(sys.executable).resolve(), '-I', '-m', 'venv']
        if uv:
            command.append('--without-pip')
        _run(command + [staged], home, 'Creating the candidate virtual environment')
    check = _run([python, '-I', '-c', 'import sys;print(sys.prefix)'], home, 'Checking candidate ownership')
    if Path(check).resolve() != staged:
        raise InstallError('Candidate Python resolves to another environment. No packages installed.')
    if uv:
        command = [uv, 'pip', 'install', '--python', python, '--reinstall-package', 'conch-shell']
        if not editable:
            command.append('--no-cache')
    else:
        command = [python, '-I', '-m', 'pip', 'install', '--upgrade']
        if editable:
            _run(command + ['pip>=21.3'], home, 'Preparing editable package support', 600)
        else:
            command.extend(['--force-reinstall', '--no-cache-dir'])
    if editable:
        command.append('--editable')
    _run(command + [spec], home, 'Installing the candidate package', 600)
    check = [uv, 'pip', 'check', '--python', python] if uv else [python, '-I', '-m', 'pip', 'check']
    _run(check, home, 'Dependency check')


_PROBE = '''import sys, conch, conch.app, conch.cli, prompt_toolkit, pygments
from importlib.metadata import version
from pathlib import Path
pkg = Path(conch.__file__).resolve()
expected = Path(sys.argv[1]).resolve() if sys.argv[1] else Path(sys.prefix).resolve()
if expected not in pkg.parents or conch.__version__ != version('conch-shell'):
    raise SystemExit(1)
print(conch.__version__)
'''


def _verify(prefix, home, root):
    version = _run([prefix / 'bin/python', '-I', '-c', _PROBE, str(root or '')], home, 'Import and version check')
    if not re.fullmatch(r'[0-9][a-zA-Z0-9.+_-]*', version):
        raise InstallError('Unexpected package version.')
    for name in ('conch', 'conch-ask'):
        entry = prefix / 'bin' / name
        if not entry.is_file() or entry.is_symlink():
            raise InstallError(f'Invalid {name} entry point.')
        if _run([entry, '--version'], home, name + ' --version') != f'{name} {version}':
            raise InstallError(f'{name} does not match the installed package version.')
    return version


def deploy(target, directory, spec, *, root=None, checkout=None, source=None, snapshot, launcher=None,
           helper_code=None, rebuild=False, build=None, publish=None, expected_version=None):
    """Called with the installation lock held, from outside any candidate code.

    A website tool manager builds into the same private staging area. External
    launcher and provenance writes use the same activation/rollback journal.
    """
    original = recovery._id(target)
    with recovery.candidate(directory, target) as staged, tempfile.TemporaryDirectory(dir=directory) as temp:
        home = Path(temp).resolve()
        if build is None:
            _build(staged, None if rebuild else target, spec, root is not None, home, shutil.which('uv'))
        else:
            build(staged, home)
        if source:
            recovery._write(staged / 'conch-install-source', source.encode())
        version = _verify(staged, home, root)
        if expected_version and version != expected_version:
            raise InstallError('Candidate version differs from the downloaded bootstrap.')
        _retarget(staged, staged, target)
        if recovery._id(target) != original:
            raise InstallError('Installation changed while staging. Inspect the selected launcher and retry.')
        if readiness.fingerprint() != snapshot:
            raise InstallError('Configuration or credential sources changed while staging. Retry after changes finish.')

        changes = []
        remember = recovery.startup_recorder(directory, changes)

        def verify():
            if _verify(target, home, root) != version or readiness.fingerprint() != snapshot:
                raise InstallError('Activation did not preserve package or credential identity.')
            if publish is not None:
                publish(remember)
            elif launcher is None:
                _wire_checkout(root, remember)
            else:
                report = repair_launcher(launcher, before_write=remember)
                if not report.usable:
                    raise InstallError('Shell startup needs attention: ' + '; '.join(report.conflicts))

        recovery.activate(directory, target, staged, checkout=checkout, verify=verify, startup=changes,
                          helper_code=helper_code)
        print(f'Installed Conch {version}: imports, dependencies, conch and conch-ask verified.')


def _wire_checkout(root, remember):
    """Install the optional widget without evaluating dotfiles or shell code."""
    from .launchers import _inside, _read, _save, RepairReport

    home = Path.home()
    shell = Path(os.environ.get('SHELL', '/bin/zsh')).name
    launcher = root / 'bin/conch'
    if shell in ('zsh', 'bash'):
        profile = (Path(os.environ.get('ZDOTDIR') or home) / '.zshrc'
                   if shell == 'zsh' else home / '.bashrc')
        if not _inside(profile, home) or profile.is_symlink():
            raise InstallError(f'Cannot safely modify {profile}; configure the Conch widget manually.')
        original = _read(profile)
        if original is None and profile.exists():
            raise InstallError(f'Cannot inspect {profile}; configure the Conch widget manually.')
        if 'conch-setup' not in (original or ''):
            block = ('\n# Conch interactive shell widget\nexport CONCH_DIR=' + shlex.quote(str(root))
                     + f'\nsource "${{CONCH_DIR}}/shell/conch.{shell}"\nconch-setup\n')
            report = RepairReport(launcher, before_write=remember)
            _save(profile, (original or '') + block, original, home, report)
            if report.conflicts:
                raise InstallError('; '.join(report.conflicts))
    report = repair_launcher(launcher, before_write=remember)
    if not report.usable:
        raise InstallError('; '.join(report.conflicts))


def main(argv=None):
    parser = argparse.ArgumentParser(description='Install this Conch checkout without changing provider access.')
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent.parent
    target = root / '.venv'
    try:
        directory = preflight(target, root / 'bin/conch', root=root, fresh=True)
        if not args.check:
            with recovery.locked(directory):
                deploy(target, directory, root, root=root, snapshot=readiness.fingerprint())
        return 0
    except (OSError, RuntimeError, ValueError, KeyboardInterrupt) as exc:
        print(f'Installation stopped: {exc or "interrupted"}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
