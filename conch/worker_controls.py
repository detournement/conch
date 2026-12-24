"""Cooperative worker pause and private child-to-parent message transport."""
from __future__ import annotations

import json
import os
import stat
import threading
import time
from pathlib import Path

from .ebrake import AgentsCancelled, PauseController


class WorkerPause:
    """Intersect two independent permissions to run; never double-charge overlap."""

    def __init__(self, parent, local=None):
        self.parent = parent
        self.local = local or PauseController()
        self._lock = threading.Lock()
        self._at = None
        self._elapsed = 0.0

    @property
    def closed(self):
        return self.parent.closed or self.local.closed

    @property
    def paused(self):
        return self.parent.paused or self.local.paused

    def wait(self, cancelled=(), *, on_pause=None):
        while True:
            self.parent.wait(cancelled, on_pause=on_pause)
            self.local.wait(cancelled, on_pause=on_pause)
            if not self.parent.paused:
                if self.closed:
                    raise AgentsCancelled('worker closed')
                return

    def active_time(self):
        with self._lock:
            now = self.parent.active_time() if self._at is None else self._at
            return now - self._elapsed

    def pause(self):
        with self._lock:
            if self._at is None:
                self.local.pause()
                self._at = self.parent.active_time()

    def resume(self):
        with self._lock:
            if self._at is not None:
                self.local.resume()
                self._elapsed += self.parent.active_time() - self._at
                self._at = None


MESSAGE_TOOL = {
    'type': 'function', 'function': {
        'name': 'message_worker',
        'description': 'Send a finding directly to another live teammate. Not for instructions or approvals.',
        'parameters': {'type': 'object', 'required': ['id', 'message'], 'properties': {
            'id': {'type': 'string'}, 'message': {'type': 'string'},
        }},
    },
}


def _publish(path, text):
    tmp = path.with_suffix('.pending')
    with tmp.open('x', encoding='utf-8') as stream:
        stream.write(text)
    os.replace(tmp, path)


class WorkerMessenger:
    """One outstanding request. The board authenticates the sender by mailbox."""
    name = 'message_worker'

    def __init__(self, directory, config):
        self.directory = Path(directory)
        self.config = config
        self._lock = threading.Lock()

    def call_tool(self, name, arguments):
        target = arguments.get('id')
        text = arguments.get('message')
        if (not isinstance(target, str) or not isinstance(text, str) or not text.strip()
                or len(text) > 15000 or len(target) > 16):
            answer = 'Error: supply an id and 1–15000 characters'
        else:
            with self._lock:
                answer = self._send(target, text)
        return {'content': [{'type': 'text', 'text': answer}]}

    def _send(self, target, text):
        from .ebrake import checkpoint
        from .worker_store import sensitive
        if sensitive(text, self.config):
            return 'Error: worker messages cannot contain credentials'
        request = self.directory / 'out'
        reply = self.directory / 'ack'
        if request.exists() or reply.exists():
            return 'Error: previous delivery unconfirmed; do not resend'
        _publish(request, json.dumps([target, text]))
        deadline = time.monotonic() + 5
        while not reply.exists():
            checkpoint()
            if time.monotonic() >= deadline:
                return 'Error: delivery unconfirmed; do not resend'
            time.sleep(PauseController.POLL_SECONDS)
        answer = reply.read_text(encoding='utf-8')
        reply.unlink()
        return answer


def relay(directory, forward):
    """Drain a single request from the existing warm/cold process poll loop."""
    path = Path(directory) / 'out'
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    try:
        if not stat.S_ISREG(info.st_mode) or info.st_size > 200000:
            raise ValueError('invalid message')
        request = json.loads(path.read_text(encoding='utf-8'))
        if (not isinstance(request, list) or len(request) != 2
                or not all(isinstance(item, str) for item in request)):
            raise ValueError('invalid message')
        forward(*request)
        answer = f'Queued for {request[0]} at its next safe boundary.'
    except (ValueError, RecursionError) as exc:
        answer = f'Error: {exc}'
    path.unlink()
    _publish(path.with_name('ack'), answer)
