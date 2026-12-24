"""Drive a real editor subprocess over ACP, with a loopback-only SSE provider."""

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


# Neither the client nor the server imports or patches Conch internals. Even
# if fallback regresses, refuse connections except to this synthetic endpoint.
_LAUNCH = '''
import sys, os
port = int(os.environ['TEST_PORT'])
def local(event, args):
    if event == 'socket.connect' and args[1] != ('127.0.0.1', port):
        raise PermissionError('not this fixture')
sys.addaudithook(local)
from conch.app import main
main()
'''


class _Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.server.paths.append(self.path)
        if self.path == '/v1/models':
            self._json({'data': [{'id': 'fixture', 'context_length': 16384}]})
        elif self.path in ('/v1/props', '/props'):
            self._json({'default_generation_settings': {'n_ctx': 16384}})
        else:
            self.send_error(404)

    def _event(self, delta):
        text = json.dumps({'choices': [{'delta': delta}]})
        self.wfile.write(('data: ' + text + '\n\n').encode())
        self.wfile.flush()

    def do_POST(self):
        self.server.paths.append(self.path)
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if body.get('tool_choice') == 'required':
            self._json({'choices': [{'message': {'tool_calls': [{'function': {
                'name': 'conch_tool_probe', 'arguments': '{"token":"conch-ok"}'}}]}}]})
            return
        self.server.requests.append(body)
        message = body['messages'][-1]
        text = message['content']
        if text == 'redirect':
            self.send_response(302)
            self.send_header('Location', '/never')
            self.end_headers()
            return
        if text == 'error':
            self.send_error(400, 'editor-fixture')
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        try:
            if message['role'] == 'tool':
                self._event({'content': 'tool finished'})
            elif text.startswith('call '):
                _, name, arguments = text.split(' ', 2)
                self._event({'tool_calls': [{'index': 0, 'id': 'one', 'type': 'function',
                                             'function': {'name': name, 'arguments': arguments}}]})
            elif text == 'wait':
                self._event({'content': 'still working '})
                self.server.release.wait(6)
                self._event({'content': 'late result'})
            elif text == 'secret':
                self._event({'content': 'visible part '})
                self._event({'content': 'fixture-sec'})
                self._event({'content': 'ret-987654\n'})
            else:
                self._event({'content': 'hello '})
                self._event({'content': 'world\n'})
            self.wfile.write(b'data: [DONE]\n\n')
        except (BrokenPipeError, ConnectionResetError):
            pass


class EditorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = ThreadingHTTPServer(('127.0.0.1', 0), _Provider)
        threading.Thread(target=cls.api.serve_forever, args=(0.05,), daemon=True).start()
        cls.addClassCleanup(cls.api.server_close)
        cls.addClassCleanup(cls.api.shutdown)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / 'project'
        self.root.mkdir()
        self.api.requests = []
        self.api.paths = []
        self.api.release = threading.Event()
        self.addCleanup(self.api.release.set)
        (self.root / '.conchrc').write_text('provider=codex\nmax_output_tokens=9999\n')
        self.settings = (f'provider=custom\ncustom_base_url=http://127.0.0.1:{self.api.server_port}/v1\n'
                         'model=fixture\ncustom_max_tokens=88\napi_key_env=LOCAL_TEST_KEY\n'
                         'agent_mode=true\npermission_mode=yolo\nweak_provider=codex\n'
                         'post_edit_check=touch should-not-run\nPost_Edit_Check.txt=touch should-not-run\n'
                         'hook_on_turn_end=touch should-not-run\n')

    def launch(self, settings=None, command='acp'):
        (self.home / '.conchrc').write_text(self.settings if settings is None else settings)
        self.child = subprocess.Popen(
            [sys.executable, '-B', '-c', _LAUNCH, command], cwd=self.root,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={'HOME': str(self.home), 'PATH': os.environ['PATH'], 'TEST_PORT': str(self.api.server_port),
                 'PYTHONPATH': str(Path(__file__).resolve().parents[1]), 'LOCAL_TEST_KEY': 'editor-fixture',
                 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_ALLOW_PROTOCOL': 'file'})
        self.addCleanup(self.shutdown)
        self.lines = queue.Queue()

        def read():
            for line in self.child.stdout:
                self.lines.put(line)
            self.lines.put(None)

        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()

    def shutdown(self):
        self.child.stdin.close()
        try:
            self.child.wait(3)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.wait()
        self.reader.join(2)
        self.child.stdout.close()
        stderr = self.child.stderr.read()
        self.child.stderr.close()
        self.assertEqual(self.child.returncode, 0, stderr)
        self.assertNotIn(b'editor-fixture', stderr)
        self.assertFalse((self.root / 'should-not-run').exists())

    def send(self, **fields):
        self.child.stdin.write((json.dumps({'jsonrpc': '2.0', **fields}) + '\n').encode())
        self.child.stdin.flush()

    def receive(self):
        raw = self.lines.get(timeout=4)
        self.assertIsNotNone(raw, 'editor disconnected')
        self.assertNotIn(b'editor-fixture', raw)
        result = json.loads(raw)
        self.assertEqual(result['jsonrpc'], '2.0')
        return result

    def call(self, method, **params):
        self.send(id=0, method=method, params=params)
        result = self.receive()
        self.assertEqual(result['id'], 0)
        return result

    def new(self, directory=None):
        return self.call('session/new', cwd=str(directory or self.root), mcpServers=[])['result']['sessionId']

    def start(self, command='acp'):
        self.launch(command=command)
        self.call('initialize', protocolVersion=1, clientCapabilities={})
        return self.new()

    def prompt(self, sid, text, request='prompt'):
        self.send(id=request, method='session/prompt', params={
            'sessionId': sid, 'prompt': [{'type': 'text', 'text': text}]})

    def updates(self, sid, reason='end_turn', request='prompt'):
        updates = []
        while True:
            message = self.receive()
            if message.get('id') == request:
                self.assertEqual(message.get('result'), {'stopReason': reason}, message)
                return updates
            self.assertEqual(message['method'], 'session/update')
            self.assertEqual(message['params']['sessionId'], sid)
            updates.append(message['params']['update'])

    def ask_write(self, sid, path='note.txt'):
        self.prompt(sid, 'call write_file ' + json.dumps({'path': path, 'content': 'approved text'}))
        call = self.receive()['params']['update']
        self.assertEqual(call['sessionUpdate'], 'tool_call')
        permission = self.receive()
        self.assertEqual(permission['method'], 'session/request_permission')
        detail = permission['params']['toolCall']
        self.assertEqual(call['toolCallId'], detail['toolCallId'])
        self.assertIn('+approved text', detail['content'][0]['content']['text'])
        self.assertFalse((self.root / path).exists())
        return permission['id']

    def answer(self, request_id, choice):
        self.send(id=request_id, result={'outcome': {'outcome': 'selected', 'optionId': choice}})

    def test_negotiation_malformed_input_and_workspace_authority(self):
        self.launch()
        self.child.stdin.write(b'{\xff\n[]\n')
        self.child.stdin.flush()
        self.assertEqual(self.receive()['error']['code'], -32700)
        self.assertEqual(self.receive()['error']['code'], -32600)
        self.assertEqual(self.call('session/new', cwd=str(self.root))['error']['code'], -32600)
        self.assertIn('error', self.call('initialize', protocolVersion=True))
        self.assertEqual(self.call('initialize', protocolVersion=9)['result']['protocolVersion'], 1)
        self.assertEqual(self.call('session/load')['error']['code'], -32601)
        (self.root / 'escape').symlink_to(self.home, target_is_directory=True)
        for path in ('.', str(self.home), str(self.root / 'escape'), str(self.root / 'missing')):
            self.assertEqual(self.call('session/new', cwd=path)['error']['code'], -32602)
        for override in ({'mcpServers': [{'command': 'touch unexpected'}]}, {'provider': 'openai'},
                         {'additionalDirectories': [str(self.home)]}, {'permissionMode': 'yolo'}):
            self.assertEqual(self.call('session/new', cwd=str(self.root), **override)['error']['code'], -32602)
        sid = self.new()
        self.assertIn('error', self.call('session/prompt', sessionId=sid, prompt=[{'type': 'image'}]))
        self.assertEqual(self.call('session/list')['result']['sessions'][0]['sessionId'], sid)
        for _ in range(2):
            self.assertEqual(self.call('session/close', sessionId=sid)['result'], {})
        self.assertEqual(self.call('session/prompt', sessionId=sid, prompt=[])['error']['code'], -32002)
        self.assertEqual(self.api.paths, [])

    def test_rpc_stream_history_provider_limits_and_resource_links(self):
        a = self.start('rpc')
        b = self.new()
        self.prompt(a, 'first')
        parts = self.updates(a)
        self.assertEqual([p['content']['text'] for p in parts], ['hello ', 'world\n'])
        self.send(method='session/prompt', id='prompt', params={'sessionId': a, 'prompt': [
            {'type': 'text', 'text': 'inspect'}, {'type': 'resource_link', 'name': 'code',
                                                   'uri': (self.root / 'missing').as_uri()}]})
        self.updates(a)
        self.prompt(b, 'separate')
        self.updates(b)
        _, second, other = self.api.requests
        self.assertEqual(second['messages'][-2]['content'], 'hello world')
        self.assertIn('missing', second['messages'][-1]['content'])
        self.assertNotIn('first', [m['content'] for m in other['messages']])
        self.assertEqual(other['max_tokens'], 88)
        self.assertEqual({t['function']['name'] for t in other['tools']}, {'read_file', 'edit_file', 'write_file'})
        self.prompt(b, 'secret')
        text = ''.join(u['content']['text'] for u in self.updates(b))
        self.assertIn('[credential redacted]', text)
        self.assertNotIn('fixture-sec', text)

    def test_file_permission_refusal_replay_stale_target_and_explicit_consent(self):
        sid = self.start()
        denied = self.ask_write(sid)
        self.answer(denied, 'reject-once')
        self.assertEqual(self.updates(sid)[0]['status'], 'failed')
        pending = self.ask_write(sid)
        self.answer(denied, 'allow-once')
        self.answer(pending, 'allow-always')
        self.assertEqual(self.updates(sid)[0]['status'], 'failed')
        stale = self.ask_write(sid, 'race.txt')
        (self.root / 'race.txt').write_text('concurrent change')
        self.answer(stale, 'allow-once')
        self.assertEqual([u['status'] for u in self.updates(sid) if 'status' in u],
                         ['in_progress', 'failed'])
        self.assertEqual((self.root / 'race.txt').read_text(), 'concurrent change')
        self.answer(self.ask_write(sid), 'allow-once')
        self.assertEqual([u['status'] for u in self.updates(sid) if 'status' in u],
                         ['in_progress', 'completed'])
        self.assertEqual((self.root / 'note.txt').read_text(), 'approved text')

    def test_edit_requires_session_read_and_rechecks_target_after_consent(self):
        sid = self.start()
        target = self.root / 'one.txt'
        target.write_text('before')
        edit = 'call edit_file ' + json.dumps({'path': target.name, 'old_string': 'before',
                                               'new_string': 'after'})
        self.prompt(sid, edit)
        self.assertEqual(self.updates(sid)[1]['status'], 'failed')
        self.prompt(sid, 'call read_file {"path":"one.txt"}')
        self.updates(sid)
        other = self.new()
        self.prompt(other, edit)
        self.assertEqual(self.updates(other)[1]['status'], 'failed')
        self.prompt(sid, edit)
        self.assertEqual(self.receive()['params']['update']['sessionUpdate'], 'tool_call')
        permission = self.receive()
        preview = permission['params']['toolCall']
        self.assertEqual(preview['locations'], [{'path': str(target)}])
        self.assertIn('-before', preview['content'][0]['content']['text'])
        outside = self.home / 'outside'
        outside.write_text('before')
        target.unlink()
        target.symlink_to(outside)
        self.answer(permission['id'], 'allow-once')
        self.assertEqual(self.updates(sid)[0]['status'], 'failed')
        self.assertEqual(outside.read_text(), 'before')

    def test_invalid_permission_and_cancelling_another_queued_session(self):
        a = self.start()
        b = self.new()
        permission = self.ask_write(a)
        self.prompt(b, 'queued', request='second')
        self.send(method='$/cancel_request', params={'requestId': 'second'})
        self.updates(b, reason='cancelled', request='second')
        self.send(id=permission, result={'outcome': {'outcome': 'selected', 'optionId': 'allow-once'}},
                  error={'code': -32601, 'message': 'unsupported'})
        self.assertEqual(self.updates(a)[0]['status'], 'failed')
        self.assertFalse((self.root / 'note.txt').exists())
        self.assertFalse(any(m['content'] == 'queued' for body in self.api.requests for m in body['messages']))

    def test_no_approval_after_cancel_or_disconnect(self):
        sid = self.start()
        permission = self.ask_write(sid)
        self.send(method='session/cancel', params={'sessionId': sid})
        self.answer(permission, 'allow-once')
        self.updates(sid, 'cancelled')
        self.send(id=self.ask_write(sid), result={'outcome': {'outcome': 'cancelled'}})
        self.updates(sid, 'cancelled')
        self.ask_write(sid)
        self.child.stdin.close()
        self.child.wait(3)
        self.assertFalse((self.root / 'note.txt').exists())

    def test_cancel_interrupts_stalled_stream_and_discards_incomplete_turn(self):
        sid = self.start()
        self.prompt(sid, 'wait')
        self.assertEqual(self.receive()['params']['update']['content']['text'], 'still working ')
        self.assertIn('error', self.call('session/prompt', sessionId=sid, prompt=[{'type': 'text', 'text': 'double'}]))
        self.send(method='session/cancel', params={'sessionId': sid})
        self.updates(sid, 'cancelled')
        self.prompt(sid, 'again')
        self.updates(sid)
        self.assertNotIn('wait', [m['content'] for m in self.api.requests[-1]['messages']])

    def test_session_root_blocks_siblings_sensitive_files_and_unoffered_tools(self):
        self.start()
        sub = self.root / 'sub'
        sub.mkdir()
        sid = self.new(sub)
        (self.root / 'outside').write_text('not-for-this-session')
        (sub / 'link').symlink_to(self.root / 'outside')
        (sub / '.env').write_text('not-for-this-session')
        (sub / 'safe').write_text('permitted-text')
        for path in ('../outside', 'link', '.env', 'safe'):
            self.prompt(sid, 'call read_file ' + json.dumps({'path': path}))
            self.updates(sid)
            result = self.api.requests[-1]['messages'][-1]['content']
            self.assertNotIn('not-for-this-session', result)
            self.assertEqual('permitted-text' in result, path == 'safe')
        self.prompt(sid, 'call local_shell {"command":"touch should-not-run"}')
        self.updates(sid)
        self.assertIn('Rejected tool call', self.api.requests[-1]['messages'][-1]['content'])

    def test_provider_error_does_not_route_or_follow_redirect(self):
        sid = self.start()
        for text in ('error', 'redirect'):
            self.prompt(sid, text)
            self.assertEqual(self.receive()['error']['code'], -32603)
        self.assertNotIn('/never', self.api.paths)
        self.assertEqual(len(self.api.requests), 2)

    def test_private_route_cannot_use_public_primary(self):
        self.launch('provider=openai\napi_key_env=LOCAL_TEST_KEY\nrouting_mode=private\n')
        self.call('initialize', protocolVersion=1)
        self.assertIn('error', self.call('session/new', cwd=str(self.root), mcpServers=[]))
        self.assertEqual(self.api.paths, [])
