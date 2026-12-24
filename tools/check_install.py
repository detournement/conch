"""Exercise real checkout install, upgrade and standalone recovery in a disposable HOME.

Downloads public packaging dependencies. No provider access or native seat login.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1]
CANARY = 'isolated-install-canary-9361'


def _check_shells(run, version):
    for shell in ('bash', 'zsh', 'fish'):
        binary = shutil.which(shell)
        if not binary:
            print(f'SKIP: {shell} is not installed')
            continue
        text = run(binary, '-i', '-c', 'conch --version; conch-ask --version')
        if not {f'conch {version}', f'conch-ask {version}'}.issubset(text.splitlines()):
            raise RuntimeError(f'{shell} does not launch both commands from the selected installation: {text[-500:]}')
        print(f'PASS: {shell}, fresh startup and both commands ({version})')


@contextmanager
def _edge(home, prefix, env):
    """Own a foreground daemon, never the user's launchd/systemd service."""
    socket = Path(env['XDG_RUNTIME_DIR']) / 'conch/edge.sock'
    log = home / 'state/conch/kernel/daemon.log'
    with tempfile.TemporaryFile(dir=home) as output:
        process = subprocess.Popen([prefix / 'bin/conch-edge', 'run'], cwd=home, env=env,
                                   stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 15
            while not socket.is_socket():
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError('Private edge daemon did not start')
                time.sleep(0.05)
            yield process.pid
            if process.poll() is not None:
                raise RuntimeError('Edge daemon exited during the transaction')
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            output.seek(0)
            if CANARY.encode() in output.read() or (log.exists() and CANARY.encode() in log.read_bytes()):
                raise RuntimeError('Edge daemon exposed a credential')
        if process.returncode or socket.exists():
            raise RuntimeError('Edge daemon did not shut down cleanly')


def _git_upgrade(home, checkout, env, run, verify_access, version):
    # Change the actual package version so a restarted daemon cannot pass by
    # answering from the old environment. Keep the upstream entirely local.
    seed = home / 'upstream'
    run('git', 'init', '-q', '-b', 'main', checkout)
    run('git', '-C', checkout, 'add', 'conch/__init__.py')
    run('git', '-C', checkout, 'commit', '-qm', 'fixture')
    run('git', 'clone', '-q', checkout, seed)
    run('git', '-C', checkout, 'remote', 'add', 'origin', seed)
    run('git', '-C', checkout, 'fetch', '-q', 'origin')
    run('git', '-C', checkout, 'branch', '--set-upstream-to=origin/main', 'main')
    upgraded = version.split('+')[0] + '+continuity'
    package = seed / 'conch/__init__.py'
    package.write_text(package.read_text().replace(version, upgraded))
    run('git', '-C', seed, 'commit', '-qam', 'fixture update')

    prefix = checkout / '.venv'
    command = checkout / 'bin/conch'
    # Seed through the installed persistence API, not a guessed on-disk
    # layout. The real shell must select and export it without inference.
    question = 'Which harbor did we choose?'
    answer = 'We chose the northern harbor.'
    conversation = run(prefix / 'bin/python', '-I', '-c', '''
import sys
from conch.conversations import ConversationManager
manager = ConversationManager()
conv = manager.create(model="gpt-6-sol", provider="openai")
conv.messages = [{"role": "user", "content": sys.argv[1]},
                 {"role": "assistant", "content": sys.argv[2]}]
manager.save(conv)
manager.close()
print(conv.id)
''', question, answer).strip()

    def verify(pid, shell_version, daemon_version):
        inventory, row = verify_access(command)
        daemon = inventory['daemon']
        if (inventory['identity']['version'] != shell_version or daemon['state'] != 'ok'
                or daemon['pid'] != pid or daemon['version'] != daemon_version
                or Path(daemon['identity']['python']).parent != prefix / 'bin'
                or daemon['env_file'] != str(home / 'config/conch/env') or row['daemon'] != 'same key'):
            raise RuntimeError('Unexpected CLI/daemon version, process or credential identity')
        # A fresh shell only attaches if the daemon answers a status ping.
        text = run(prefix / 'bin/conch', '--non-interactive', input_text='/export resumed.md\n')
        if 'Edge daemon connected' not in text:
            raise RuntimeError('The shell could not attach to the edge daemon')
        export = home / 'resumed.md'
        transcript = export.read_text()
        export.unlink()
        if (CANARY in transcript or f'**ID:** `{conversation}`' not in transcript
                or not transcript.endswith(f'## You\n\n{question}\n\n## Assistant\n\n{answer}\n')):
            raise RuntimeError('The shell did not resume the same private conversation')

    old = prefix.stat().st_ino
    # macOS TMPDIR paths can exceed the AF_UNIX socket path limit.
    with tempfile.TemporaryDirectory(dir='/tmp', prefix='edge-') as runtime:
        env.update(XDG_RUNTIME_DIR=runtime, CONCH_EDGE_DAEMON='true')
        with _edge(home, prefix, env) as pid:
            verify(pid, version, version)
            run(command, 'update', '--check')
            run(command, 'update')
            if prefix.stat().st_ino == old:
                raise RuntimeError('Checkout and environment did not advance together')
            verify(pid, upgraded, version)
        with _edge(home, prefix, env) as pid:
            verify(pid, upgraded, upgraded)
            _check_shells(run, upgraded)
            run(command, 'update', '--rollback')
            if prefix.stat().st_ino != old:
                raise RuntimeError('Checkout and environment did not roll back together')
            verify(pid, version, upgraded)
        with _edge(home, prefix, env) as pid:
            verify(pid, version, version)
            _check_shells(run, version)
        env.pop('CONCH_EDGE_DAEMON')
        env.pop('XDG_RUNTIME_DIR')
    print('PASS: real CLI git upgrade and paired rollback, live daemon, restarts, keys and conversation')


def check(home, matrix=False, continuity_only=False):
    checkout = home / 'source checkout'
    checkout.mkdir()
    for folder in ('bin', 'shell', 'conch'):
        shutil.copytree(SOURCE / folder, checkout / folder, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    for file in ('install.sh', 'pyproject.toml', 'README.md', 'LICENSE', 'MANIFEST.in', 'CHANGELOG.md'):
        shutil.copy2(SOURCE / file, checkout / file)
    tools = home / 'tools'
    tools.mkdir()
    for program in ('python3', 'uv', 'git', 'fish', 'zsh'):
        binary = shutil.which(program)
        if binary:
            (tools / program).symlink_to(binary)
    env = dict(HOME=str(home), XDG_CONFIG_HOME=str(home / 'config'), XDG_STATE_HOME=str(home / 'state'),
               PATH=f'{tools}:/usr/bin:/bin', SHELL=shutil.which('bash') or '/bin/bash', TERM='dumb',
               LANG='C', PYTHONNOUSERSITE='1', OPENAI_API_KEY='stale-' + CANARY,
               GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL='file',
               GIT_AUTHOR_NAME='Fixture', GIT_AUTHOR_EMAIL='test@example.invalid',
               GIT_COMMITTER_NAME='Fixture', GIT_COMMITTER_EMAIL='test@example.invalid')
    config = home / 'config/conch'
    config.mkdir(parents=True, mode=0o700)
    (home / 'config/fish').mkdir()
    files = {
        config / 'config': ('provider=openai\nmodel=gpt-6-sol\nmodel_check=off\n'
                            'session_summary_min_turns=off\ngithub_context=off\n'),
        config / 'env': f'OPENAI_API_KEY={CANARY}\n',
        config / 'env.manifest.json': '{"keys":{"OPENAI_API_KEY":{"set_by":"test"}}}\n',
        config / 'mcp.json': '{"mcpServers":{}}\n',
        checkout / '.env': 'echo unexpected-shell-evaluation > "$HOME/ran-dotenv"\n',
    }
    for path, contents in files.items():
        path.write_text(contents)
        path.chmod(0o600)

    def run(*command, fail=False, input_text=None):
        result = subprocess.run(command, env=env, cwd=home, input=input_text,
                                stdin=subprocess.DEVNULL if input_text is None else None,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=240)
        if CANARY in result.stdout or (home / 'ran-dotenv').exists():
            raise RuntimeError('Installer exposed or executed a credential source')
        if any(path.read_text() != contents for path, contents in files.items()):
            raise RuntimeError('Installer modified an existing config or credential file')
        if (result.returncode == 0) == fail:
            raise RuntimeError(f'Unexpected exit {result.returncode}: {result.stdout[-1500:]}')
        return result.stdout

    def verify_access(command):
        inventory = json.loads(run(command, 'keys', 'list', '--json'))
        row = next(item for item in inventory['credentials'] if item['name'] == 'OPENAI_API_KEY')
        expected = 'sha256:' + hashlib.sha256(CANARY.encode()).hexdigest()[:8]
        if not row['managed'] or row['source'] != 'env file' or row['fingerprint'] != expected:
            raise RuntimeError('A stale shell export displaced the managed key')
        return inventory, row

    install = checkout / 'install.sh'
    run(install, '--check')
    if (checkout / '.venv').exists() or (home / '.bashrc').exists():
        raise RuntimeError('Preflight created a virtual environment or a startup file')
    run(install)
    prefix = checkout / '.venv'
    activated = run('bash', '--noprofile', '--norc', '-c', 'source "$1/bin/activate" && python -I -c "import sys; print(sys.prefix)"',
                    'bash', prefix)
    if Path(activated.strip()).resolve() != prefix:
        raise RuntimeError('Activation script did not follow the installed environment')
    version = run(prefix / 'bin/conch', '--version').strip().split()[-1]
    if continuity_only:
        _git_upgrade(home, checkout, env, run, verify_access, version)
        return
    verify_access(checkout / 'bin/conch')
    run(install)
    verify_access(checkout / 'bin/conch')
    _check_shells(run, version)
    # A failed build must not change either launcher, even after a prior success.
    project = checkout / 'pyproject.toml'
    original = project.read_bytes()
    project.write_bytes(b'invalid TOML [')
    inode = prefix.stat().st_ino
    run(install, fail=True)
    project.write_bytes(original)
    if prefix.stat().st_ino != inode:
        raise RuntimeError('Candidate build failure changed the active environment')
    (prefix / 'bin/conch').unlink()
    helper = checkout / '.venv-conch-recovery/rollback.py'
    run(sys.executable, '-I', helper)
    run(sys.executable, '-I', helper)
    for name in ('conch', 'conch-ask'):
        if run(prefix / 'bin' / name, '--version').strip() != name + ' ' + version:
            raise RuntimeError('Recovery did not restore ' + name)
    print('PASS: check, install, reinstall, failed build, standalone recovery, credential preservation')
    if 'unverified' not in run(prefix / 'bin/conch', 'setup', '--check', fail=True):
        raise RuntimeError('Disabled access checks must not claim verified access')
    _git_upgrade(home, checkout, env, run, verify_access, version)

    package = home / 'package'
    run(sys.executable, '-I', '-m', 'venv', package)
    python = package / 'bin/python'
    run(python, '-m', 'pip', 'wheel', '--no-deps', '--wheel-dir', home, checkout)
    wheel = next(home.glob('conch_shell-*.whl'))
    run(python, '-m', 'pip', 'install', wheel)
    # Separate account for the package, with no credentials and no checkout shims.
    account = home / 'account'
    account.mkdir()
    env.update(HOME=str(account), XDG_CONFIG_HOME=str(account / 'config'), XDG_STATE_HOME=str(account / 'state'))
    env.pop('OPENAI_API_KEY')
    command = package / 'bin/conch'
    run(command, 'update', '--check')
    old = package.stat().st_ino
    run(command, 'update')
    if package.stat().st_ino == old:
        raise RuntimeError('Direct wheel upgrade did not activate')
    run(command, 'setup', '--help')
    wheel.write_bytes(b'corrupt wheel')
    run(command, 'update', fail=True)
    run(command, 'update', '--rollback')
    if package.stat().st_ino != old or version not in run(command, '--version'):
        raise RuntimeError('Package recovery did not restore the original installation')
    print('PASS: direct wheel, missing credentials, corrupt wheel, offline rollback')
    if not matrix:
        return
    # Keep public shims, manager metadata and credentials account-local. Test
    # a real manager install, not a venv with a placeholder receipt.
    for manager, receipt in (('uv', 'uv-receipt.toml'), ('pipx', 'pipx_metadata.json')):
        account = home / manager
        account.mkdir()
        public = account / '.local/bin'
        env.update(HOME=str(account), XDG_CONFIG_HOME=str(account / 'config'),
                   XDG_DATA_HOME=str(account / 'data'), XDG_CACHE_HOME=str(account / 'cache'),
                   XDG_STATE_HOME=str(account / 'state'), UV_TOOL_BIN_DIR=str(public),
                   PIPX_HOME=str(account / 'pipx'), PIPX_BIN_DIR=str(public),
                   PATH=f'{public}:{tools}:/usr/bin:/bin', OPENAI_API_KEY='stale-' + CANARY)
        shutil.copytree(config, account / 'config/conch')
        if manager == 'uv':
            run('uv', 'tool', 'install', checkout)
        else:
            run(shutil.which('pipx') or 'pipx', 'install', checkout)
        command = public / 'conch'
        dest = command.resolve().parents[1]
        old = dest.stat().st_ino
        original = (dest / receipt).read_bytes()
        run(command, 'update', '--check')
        run(command, 'update')
        if dest.stat().st_ino == old or (dest / receipt).read_bytes() != original:
            raise RuntimeError(f'{manager} did not update in place with its original receipt')
        verify_access(command)
        if version not in run(public / 'conch-ask', '--version'):
            raise RuntimeError(f'{manager} did not expose conch-ask')
        run(command, 'update', '--rollback')
        if dest.stat().st_ino != old or (dest / receipt).read_bytes() != original:
            raise RuntimeError(f'{manager} did not recover its installation')
        verify_access(command)
        print(f'PASS: {manager} upgrade, credential precedence and rollback')

    for baseline in ('1.0.9', '1.1.0'):
        account = home / baseline
        account.mkdir()
        env.update(HOME=str(account), XDG_CONFIG_HOME=str(account / 'config'),
                   XDG_DATA_HOME=str(account / 'data'), XDG_CACHE_HOME=str(account / 'cache'),
                   XDG_STATE_HOME=str(account / 'state'), PATH=f'{tools}:/usr/bin:/bin')
        shutil.copytree(config, account / 'config/conch')
        root = account / 'checkout'
        root.mkdir()
        # Neither run a previous release's installer nor execute its startup
        # scripts. Start with its actual editable package and a synthetic key.
        archive = account / 'previous.tar'
        names = ('conch', 'bin', 'shell', 'install.sh', 'pyproject.toml', 'README.md',
                 'LICENSE', 'CHANGELOG.md', 'MANIFEST.in')
        run('git', '-C', SOURCE, 'archive', '-o', archive, f'v{baseline}', *names)
        run('tar', '-xf', archive, '-C', root)
        dest = root / '.venv'
        run('uv', 'venv', dest)
        run('uv', 'pip', 'install', '--python', dest / 'bin/python', '--editable', root)
        command = dest / 'bin/conch'
        if run(command, '--version').strip() != 'conch ' + baseline:
            raise RuntimeError('Incorrect historical package')
        old = dest.stat().st_ino
        for name in names:
            if (SOURCE / name).is_dir():
                shutil.rmtree(root / name)
                shutil.copytree(SOURCE / name, root / name, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            else:
                shutil.copy2(SOURCE / name, root / name)
        run(root / 'install.sh', '--check')
        run(root / 'install.sh')
        if dest.stat().st_ino == old or run(command, '--version').strip() != 'conch ' + version:
            raise RuntimeError(f'Failed editable upgrade from {baseline}')
        verify_access(command)
        print(f'PASS: {baseline} editable install to candidate')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--matrix', action='store_true', help='also exercise uv tool, pipx and previous Git tags')
    mode.add_argument('--continuity-only', action='store_true', help='only install and exercise live Git upgrade and rollback')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='conch-install-') as tmp:
        check(Path(tmp).resolve(), args.matrix, args.continuity_only)
