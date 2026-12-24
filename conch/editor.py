"""Conch editor server. Both `conch acp` and `conch rpc` speak ACP v1.

Wire reference: https://agentclientprotocol.com/protocol/v1/initialization
One reader dispatches both requests and replies. Each active prompt owns a
cancellation scope; the ordinary Conch runtime serializes agent execution.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.request
import uuid
import weakref
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__
from .bootstrap import StartupError
from .config import load_config
from .ebrake import AgentsCancelled, agent_scope, checkpoint
from .editor_workspace import Privacy, Unavailable, Workspace, workspace_path

_MAX_FRAME = 1024 * 1024
_MAX_SESSIONS = 32
_PERMISSION_SECONDS = 120
_OPTIONS = [
    {'optionId': 'allow-once', 'name': 'Apply once', 'kind': 'allow_once'},
    {'optionId': 'reject-once', 'name': 'Reject', 'kind': 'reject_once'},
]


class _Fault(Exception):
    def __init__(self, code, message, **data):
        self.error = {'code': code, 'message': message}
        if data:
            self.error['data'] = data


def _require(condition, message='Invalid parameters'):
    if not condition:
        raise _Fault(-32602, message)


def _prompt(blocks, privacy):
    _require(isinstance(blocks, list) and blocks)
    parts = []
    for block in blocks:
        _require(isinstance(block, dict))
        if block.get('type') == 'text':
            _require(isinstance(block.get('text'), str))
            parts.append(block['text'])
        elif block.get('type') == 'resource_link':
            uri, name = block.get('uri'), block.get('name')
            _require(isinstance(uri, str) and uri.isprintable() and isinstance(name, str) and name)
            parsed = urlsplit(uri)
            _require(parsed.scheme and parsed.username is None and not parsed.query)
            # A reference never causes an implicit file read or a network request.
            parts.append(f'[Resource link: {name} ({uri})]')
        else:
            raise _Fault(-32602, 'Expected text or resource_link content')
    text = '\n'.join(parts)
    _require(text.strip() and '\0' not in text and not privacy.sensitive(text),
             'Provide a nonempty prompt without credentials')
    text.encode('utf-8')
    return text


# Every editor connection is its own CLI process. Disable redirection and
# environmental proxies, including for adapter probes; watch the active socket
# so cancellation also works when the server stops delivering stream events.
_worker = threading.local()


class _TrackedSocket:
    def connect(self):
        checkpoint()
        super().connect()
        _worker.turn.connection_socket = self.sock
        checkpoint()


class _HTTP(_TrackedSocket, http.client.HTTPConnection):
    pass


class _HTTPS(_TrackedSocket, http.client.HTTPSConnection):
    pass


class _Transport(urllib.request.AbstractHTTPHandler):
    handler_order = 300

    def default_open(self, request):
        checkpoint()
        uri = urlsplit(request.full_url)
        if uri.scheme not in ('http', 'https') or not uri.hostname or uri.username is not None:
            raise PermissionError('Invalid editor transport')
        workspace = _worker.turn.workspace
        origin = (uri.scheme, uri.hostname, uri.port)
        if workspace.origin is None:
            workspace.origin = origin
        elif workspace.origin != origin:
            raise PermissionError('Editor inference origin changed')

    def http_open(self, request):
        return self.do_open(_HTTP, request)

    def https_open(self, request):
        return self.do_open(_HTTPS, request)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class _Turn:
    def __init__(self, server, sid, request_id, workspace):
        self.server = server
        self.sid = sid
        self.request_id = request_id
        self.workspace = workspace
        self.cancelled = threading.Event()
        self.answered = threading.Event()
        self.allowed = False
        self.waiting = None
        self.connection_socket = None
        self.pending = []
        self.streamed = False
        self.withheld = False

    def cancel(self):
        self.cancelled.set()
        self.answered.set()
        if self.connection_socket is not None:
            with contextlib.suppress(OSError):
                self.connection_socket.shutdown(socket.SHUT_RDWR)

    def update(self, event, **fields):
        checkpoint()
        self.server.send(method='session/update', params={
            'sessionId': self.sid, 'update': {'sessionUpdate': event, **fields}})

    def _emit(self, text):
        if not text or self.withheld:
            return
        if self.workspace.privacy.sensitive(text):
            # Once a credential (including a PEM header) is detected, also
            # withhold its continuation, even if it comes in a later chunk.
            self.withheld = True
            text = '[credential redacted]'
        self.update('agent_message_chunk', content={'type': 'text', 'text': text})

    def on_token(self, token):
        checkpoint()
        self.streamed = True
        if self.withheld:
            return
        self.pending.append(token)
        # Never split a credential-shaped word. Keep assignment prefixes and
        # private-key headers until the line is complete as well.
        if '\\n' not in token and ' ' not in token:
            return
        pending = ''.join(self.pending)
        end = pending.rfind('\\n') + 1
        if not end and not re.search(r'(?i)token|auth|key|pass|secret|bearer|-----|api|access', pending):
            end = pending.rfind(' ') + 1
        if end:
            self._emit(pending[:end])
            self.pending = [pending[end:]]

    def start_tool(self, name):
        self._emit(''.join(self.pending))
        self.pending.clear()
        self.streamed = False
        read = name == 'read_file'
        call = {'toolCallId': uuid.uuid4().hex, 'name': name, 'title': name,
                'kind': 'read' if read else 'edit', 'status': 'in_progress' if read else 'pending'}
        self.update('tool_call', **call)
        return call

    def status(self, call, status):
        self.update('tool_call_update', toolCallId=call['toolCallId'], status=status)

    def permission(self, call):
        with self.server.lock:
            checkpoint()
            self.allowed = False
            self.answered.clear()
            self.waiting = 'permission-' + uuid.uuid4().hex
            self.server.send(id=self.waiting, method='session/request_permission', params={
                'sessionId': self.sid, 'toolCall': call, 'options': _OPTIONS})
        received = self.answered.wait(_PERMISSION_SECONDS)
        with self.server.lock:
            self.waiting = None
            checkpoint()
            return received and self.allowed

    def answer(self, message):
        # Consume the first matching reply, including errors or invalid
        # choices. Replayed IDs and consent for a previous file never work.
        self.waiting = None
        result = message.get('result')
        outcome = result.get('outcome') if isinstance(result, dict) else None
        valid = (message.get('jsonrpc') == '2.0' and 'error' not in message
                 and 'params' not in message and isinstance(outcome, dict))
        if valid and outcome.get('outcome') == 'cancelled':
            self.cancel()
            return
        self.allowed = (valid and outcome.get('outcome') == 'selected'
                        and outcome.get('optionId') == 'allow-once')
        self.answered.set()

    def run(self, text):
        _worker.turn = self
        messages = None
        try:
            with agent_scope(self.workspace.controller, self.cancelled):
                messages, reply = self.workspace.run(text, self.on_token)
                self._emit(''.join(self.pending) if self.streamed else reply)
                response = {'result': {'stopReason': 'end_turn'}}
        except AgentsCancelled:
            response = {'result': {'stopReason': 'cancelled'}}
        except Unavailable as exc:
            response = {'error': {'code': -32603, 'message': str(exc)}}
        except Exception:
            # Provider exceptions can include URL credentials, request bodies
            # and arbitrary tool output. None belongs in a protocol error.
            response = {'error': {'code': -32603, 'message': 'Editor turn failed'}}
        with self.server.lock:
            if self.cancelled.is_set():
                response = {'result': {'stopReason': 'cancelled'}}
            elif messages is not None and 'result' in response:
                self.workspace.messages = messages
            self.workspace.turn = None
            self.server.send(id=self.request_id, **response)


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('Duplicate JSON key')
    return obj


def _invalid_number(_):
    raise ValueError('Non-JSON number')


class _Server:
    def __init__(self, output, root, config):
        self.output = output
        self.root = root
        self.config = config
        self.privacy = Privacy(config)
        self.lock = threading.RLock()
        self.initialized = False
        self.closed = False
        self.sessions = {}
        self.workers = weakref.WeakSet()

    def send(self, **fields):
        frame = (json.dumps({'jsonrpc': '2.0', **fields}, separators=(',', ':')) + '\n').encode()
        with self.lock:
            if self.closed:
                return
            try:
                self.output.write(frame)
                self.output.flush()
            except OSError:
                self.close()

    def close(self):
        with self.lock:
            self.closed = True
            for workspace in self.sessions.values():
                if workspace.turn:
                    workspace.turn.cancel()
                workspace.close()
            self.sessions.clear()

    def _cwd(self, value):
        try:
            return workspace_path(self.root, value, self.privacy)
        except (ValueError, RuntimeError, OSError):
            raise _Fault(-32602, 'Expected an absolute directory inside the launch workspace') from None

    def _dispatch(self, method, params, request_id):
        _require(isinstance(params, dict))
        if method == 'initialize':
            _require(not self.initialized, 'Already initialized')
            version = params.get('protocolVersion')
            _require(type(version) is int and version > 0 and isinstance(params.get('clientCapabilities', {}), dict))
            self.initialized = True
            return {'protocolVersion': 1, 'agentInfo': {'name': 'conch', 'version': __version__},
                    'authMethods': [], 'agentCapabilities': {
                        'loadSession': False, 'promptCapabilities': {}, 'mcpCapabilities': {},
                        'sessionCapabilities': {'close': {}, 'list': {}}}}
        if not self.initialized:
            raise _Fault(-32600, 'Initialize the connection first')
        if method == '$/cancel_request':
            target = params.get('requestId')
            _require(type(target) in (int, str))
            for ws in self.sessions.values():
                if ws.turn and ws.turn.request_id == target:
                    ws.turn.cancel()
                    break
            return {}
        if method == 'session/new':
            _require(params.keys() <= {'cwd', 'mcpServers', 'additionalDirectories', '_meta'}
                     and params.get('mcpServers', []) == [] and params.get('additionalDirectories') in (None, []),
                     'Use cwd and an empty mcpServers array; client settings and servers are disabled')
            cwd = self._cwd(params.get('cwd'))
            if len(self.sessions) >= _MAX_SESSIONS:
                raise _Fault(-33000, 'Close an active session first')
            sid = uuid.uuid4().hex
            try:
                self.sessions[sid] = Workspace(cwd, self.config, self.privacy)
            except Unavailable as exc:
                raise _Fault(-33001, str(exc)) from None
            except StartupError:
                raise _Fault(-32000, 'Check provider settings, local-only policy and credentials') from None
            return {'sessionId': sid}
        if method == 'session/list':
            _require(params.get('cursor') is None)
            cwd = self._cwd(params['cwd']) if params.get('cwd') is not None else None
            return {'sessions': [{'sessionId': sid, 'cwd': str(ws.root)} for sid, ws in self.sessions.items()
                                 if cwd is None or ws.root == cwd]}
        if method not in ('session/prompt', 'session/cancel', 'session/close'):
            raise _Fault(-32601, 'Method not found')
        sid = params.get('sessionId')
        _require(isinstance(sid, str) and sid)
        ws = self.sessions.get(sid)
        if method == 'session/close':
            if ws:
                if ws.turn:
                    ws.turn.cancel()
                ws.close()
                del self.sessions[sid]
            return {}
        if not ws:
            raise _Fault(-32002, 'Session not found', sessionId=self.privacy.clean(sid))
        if method == 'session/cancel':
            if ws.turn:
                ws.turn.cancel()
            return {}
        if ws.turn:
            raise _Fault(-33000, 'Session already has an active prompt')
        _require(params.keys() <= {'sessionId', 'prompt', '_meta'})
        text = _prompt(params.get('prompt'), self.privacy)
        turn = ws.turn = _Turn(self, sid, request_id, ws)
        worker = threading.Thread(target=turn.run, args=(text,), daemon=True)
        self.workers.add(worker)
        worker.start()
        return None  # only the worker replies, after all its updates

    def receive(self, message):
        if not isinstance(message, dict):
            self.send(id=None, error={'code': -32600, 'message': 'Invalid request'})
            return
        method, request_id = message.get('method'), message.get('id')
        if 'method' not in message:
            if isinstance(request_id, str):
                for ws in self.sessions.values():
                    if ws.turn and ws.turn.waiting == request_id:
                        ws.turn.answer(message)
                        return
            if 'result' in message or 'error' in message:
                return
        if (message.get('jsonrpc') != '2.0' or not isinstance(method, str)
                or type(request_id) not in (int, str, type(None))
                or (isinstance(request_id, str) and self.privacy.sensitive(request_id))
                or 'error' in message or 'result' in message):
            self.send(id=None, error={'code': -32600, 'message': 'Invalid request'})
            return
        notify = 'id' not in message
        if notify and method not in ('session/cancel', '$/cancel_request'):
            return
        try:
            if not notify and any(ws.turn and ws.turn.request_id == request_id for ws in self.sessions.values()):
                raise _Fault(-32600, 'Duplicate request ID')
            result = self._dispatch(method, message.get('params', {}), request_id)
            if result is not None and not notify:
                self.send(id=request_id, result=result)
            return
        except _Fault as exc:
            error = exc.error
        except ValueError:
            error = {'code': -32602, 'message': 'Invalid parameters'}
        except Exception:
            error = {'code': -32603, 'message': 'Editor request failed'}
        if not notify:
            self.send(id=request_id, error=error)

    def serve(self, source):
        try:
            while not self.closed:
                line = source.readline(_MAX_FRAME + 1)
                if not line:
                    break
                if len(line) > _MAX_FRAME or not line.endswith(b'\n'):
                    while line and not line.endswith(b'\n'):
                        line = source.readline(_MAX_FRAME + 1)
                    self.send(id=None, error={'code': -32700, 'message': 'Frame too large or incomplete'})
                    continue
                try:
                    message = json.loads(line.decode('utf-8'), object_pairs_hook=_unique_object,
                                         parse_constant=_invalid_number)
                except (ValueError, RecursionError):
                    self.send(id=None, error={'code': -32700, 'message': 'Parse error'})
                    continue
                with self.lock:
                    self.receive(message)
        finally:
            self.close()
            # Let cancelled prompts unwind before restoring stdio. A closed
            # session may still have a worker, and it needs the server lock.
            # Share one deadline so a stalled provider cannot trap the editor.
            deadline = time.monotonic() + 1
            for worker in list(self.workers):
                worker.join(max(0, deadline - time.monotonic()))


def main(argv=None):
    command = 'rpc' if sys.argv[1:2] == ['rpc'] else 'acp'
    parser = argparse.ArgumentParser(
        prog=f'conch {command}', formatter_class=argparse.RawDescriptionHelpFormatter,
        description='Serve ACP v1 over newline-delimited UTF-8 JSON-RPC 2.0 on stdio.',
        epilog='''Launch in a trusted project directory with an HTTP provider configured in
user settings. Both acp and rpc use this protocol. Send one object per line
(up to 1 MiB), for example:
  {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1}}
Then call session/new with absolute cwd inside the launch directory and
mcpServers: [], and session/prompt with sessionId and a prompt array of
text or resource_link blocks. Read session/update notifications and answer
session/request_permission requests. Edits need allow-once; timeout, errors
and disconnect deny. No shell, project overrides or provider fallback.
Notify session/cancel to stop a prompt. session/list and session/close manage
in-memory sessions. Closing stdin ends the connection.''')
    parser.parse_args(argv)
    # No terminal input (including EOF/Enter as an approval), tool previews,
    # spinners, or provider diagnostics may share the protocol descriptors.
    source, output = sys.stdin.buffer, sys.stdout.buffer
    with open(os.devnull, 'r+', encoding='utf-8') as sink, contextlib.redirect_stdout(sink), \
            contextlib.redirect_stderr(sink):
        original_input = sys.stdin
        sys.stdin = sink
        urllib.request.install_opener(urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect(), _Transport()))
        try:
            _Server(output, Path.cwd().resolve(), load_config(include_project=False)).serve(source)
        except (KeyboardInterrupt, BrokenPipeError):
            return 0
        finally:
            sys.stdin = original_input
            urllib.request.install_opener(None)
    return 0
