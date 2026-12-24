"""Operator corrections stay private until deliberately applied or exported."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import tempfile
from contextlib import redirect_stdout
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from conch import feedback, plugin_store
from conch.commands import handle_slash_command
from conch.context_sources import ContextSources
from conch.filetools import FileToolsClient, sensitive_path_reason
from conch.policy import register_required_policy, unregister_required_policy
from conch.session import AgentSession
from conch.timeline import Timeline
from conch.tooling import LocalShellPolicy, PermissionState, TodoListClient


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        env = patch.dict(os.environ, HOME=str(home), XDG_STATE_HOME=str(home / 'state'),
                         XDG_DATA_HOME=str(home / 'data'), XDG_CONFIG_HOME=str(home / 'config'))
        env.start()
        self.addCleanup(env.stop)
        self.root = home / 'project'
        self.root.mkdir()
        self.doc = self.root / 'sales runbook.md'
        self.original = b'# Sales\r\n1. Draft before checking stock\r\n2. Review\r\n'
        self.doc.write_bytes(self.original)
        self.files = FileToolsClient(PermissionState(permission_mode='accept_edits'))
        self.files.set_cwd(self.root)
        self.todo = TodoListClient()
        self.todo.bind_conversation('current')
        self.clients = {'edit_file': self.files, 'todo_list': self.todo}
        self.messages = [{'role': 'user', 'content': 'customer data'},
                         {'role': 'assistant', 'content': 'private response'}]
        self.workspace = SimpleNamespace(history=Timeline(self.root, {}))

    def call(self, text, ok=True, conversation='current'):
        out = io.StringIO()
        with redirect_stdout(out):
            status = feedback.command(text, clients=self.clients, messages=self.messages,
                                      workspace=self.workspace, conversation=conversation)
        self.assertEqual(status, 0 if ok else 1, out.getvalue())
        return out.getvalue()

    def note(self, text='Check stock first'):
        return re.search(r'Saved locally: ([0-9a-f]{12})', self.call(text))[1]

    def propose(self, key, wording=''):
        out = self.call(f'propose {key} sales runbook.md:2 {wording}'.strip())
        self.assertIn('- 1. Draft before checking stock', out)
        self.assertIn('+ 1. ' + (wording or 'Check stock first'), out)
        return re.search(r'/feedback (apply \w+ \w+)', out)[1]

    def automatic(self, note, scope):
        out = self.call(f'prefer {note} {scope}')
        apply = re.search(r'/feedback (apply (\w+) \w+)', out)
        return apply[1], apply[2]

    def run_task(self, prompt, reply='', owner='', events=()):
        from conch import guidance
        notices = []
        with guidance.turn(self.messages, prompt, root=self.files.cwd,
                           owner=owner, notify=notices.append) as audit:
            self.assertEqual(guidance.request_guidance(list(self.messages)), '')
            context = guidance.request_guidance(self.messages)
            audit.finish(reply, False, events)
        self.assertEqual(guidance.request_guidance(self.messages), '')
        return context

    def test_find_real_steps_walkthrough_matching_and_regression(self):
        self.doc.write_text('# Sales\n1. Draft listing\n2. Check inventory\n3. Publish\n')
        self.messages[-1]['content'] = 'Draft listing, then check inventory.'
        key = self.note('Check inventory before drafting, not after')
        preview = self.call('propose ' + key)
        self.assertIn('sales runbook.md:2', preview)
        self.assertIn('failed before, passed after', preview)
        self.assertIn('Execution unverified', preview)
        self.assertNotIn('1. Check inventory', self.doc.read_text())
        self.assertFalse(self.run_task('draft an inventory listing'))
        self.call(re.search(r'/feedback (apply \w+ \w+)', preview)[1])
        self.assertIn('1. Check inventory\n2. Draft listing', self.doc.read_text())
        prompt = 'Draft another inventory listing'
        good = 'Check inventory. Draft listing.'
        self.assertIn('1. Check inventory', self.run_task(prompt, good))
        self.messages.append(dict(role='assistant', content=good))
        self.assertIn('original: failed · latest reply: passed', self.call('verify ' + key))
        self.assertFalse(self.run_task('Draft a contract'))
        self.run_task(prompt, 'Draft listing, then check inventory')
        self.run_task(prompt, 'Done')
        self.assertIn('1 passed · 1 regressed · 1 unverified', self.call('stats'))
        self.call('wrong Check inventory before drafting, not after')
        self.assertIn('Repeat corrections: 1', self.call('stats'))
        self.doc.write_text('New section\n' + self.doc.read_text())
        self.assertFalse(self.run_task(prompt))
        undo = re.search(r'/feedback (undo \w+ \w+)', self.call('undo ' + key))[1]
        self.call(undo)
        self.assertIn('New section\n# Sales\n1. Draft listing\n2. Check inventory', self.doc.read_text())

    def test_explicit_check_rejects_false_fix_and_finds_project_or_skill(self):
        (self.root / 'AGENTS.md').write_text('Use stale terminology in changelogs.\n')
        key = self.note('Use current terminology in changelogs.')
        self.call(f'check {key} excludes stale')
        self.assertIn('AGENTS.md:1', self.call('propose ' + key))
        self.call(f'propose {key} AGENTS.md:1 More stale words', ok=False)
        self.call('dismiss ' + key)
        skill = self.root / 'skills' / 'ship'
        skill.mkdir(parents=True)
        (skill / 'SKILL.md').write_text('---\nname: ship\n---\n- Invoke deployment without staging\n')
        key = self.note('Use staging before deployment')
        self.assertIn('skills/ship/SKILL.md:4', self.call('propose ' + key))

    def test_personal_project_and_tool_outcomes(self):
        note = self.note('Use the inventory service first')
        self.call(f'check {note} tools inventory_lookup before draft_listing')
        apply, key = self.automatic(note, 'personal list products')
        self.assertFalse(self.run_task('List products'))
        self.call(apply)
        self.call(apply, ok=False)
        history = self.workspace.history
        history.begin_turn()
        history.record('inventory_lookup', {}, 'denied', True)
        history.record('draft_listing', {}, 'done', False)
        self.run_task('List products', events=history.turn_events())
        self.assertIn('latest tools: failed', self.call('verify ' + key))
        history.begin_turn()
        self.assertIn('latest tools: unverified', self.call('verify ' + key))
        history.record('inventory_lookup', {}, 'ok', False)
        history.record('draft_listing', {}, 'done', False)
        self.run_task('List products', events=history.turn_events())
        self.assertIn('1 passed · 1 regressed', self.call('stats'))
        local = self.note('Use the local inventory only')
        self.call(self.automatic(local, 'project list products')[0])
        self.assertIn('local inventory', self.run_task('List products'))
        self.files.set_cwd(self.root.parent)
        self.assertNotIn('local inventory', self.run_task('List products'))
        self.assertIn('service first', self.run_task('List products'))
        self.assertNotIn('inventory', self.run_task('List customers'))
        undo = re.search(r'/feedback (undo \w+ \w+)', self.call('undo ' + key))[1]
        self.call(undo)
        self.assertFalse(self.run_task('List products'))

    def test_real_dispatch_prevents_wrong_order_and_keeps_guidance_transient(self):
        from conch import guidance, runtime
        history = self.workspace.history
        history.begin_turn()
        history.record('draft_listing', {}, 'drafted', False)
        note = self.note('Check the warehouse first')
        self.call(f'check {note} tools inventory_lookup before draft_listing')
        self.assertIn('original: failed', self.call('verify ' + note))
        apply, key = self.automatic(note, 'project list products')
        self.call(apply)
        calls = []
        requests = []

        class Inventory:
            def call_tool(self, name, arguments):
                calls.append(name)
                return {'isError': rejected, 'content': [{'type': 'text', 'text': 'receipt'}]}

        offered = {name: Inventory() for name in ('inventory_lookup', 'draft_listing')}
        tools = [dict(type='function', function=dict(name=n, parameters={'type': 'object', 'properties': {}}))
                 for n in offered]

        def exercise(prompt, batch):
            calls.clear()
            requests.clear()
            transcript = [dict(role='user', content=prompt)]

            def provider(config, messages, tools):
                requests.append(json.dumps(messages))
                if len(requests) == 1:
                    return dict(content='', tool_calls=[
                        dict(id=f'c{i}', type='function', function=dict(name=name, arguments='{}'))
                        for i, name in enumerate(batch)])
                return dict(content='done', tool_calls=[])

            with guidance.turn(transcript, prompt, root=self.root, memory='scoped recall',
                               notify=lambda _: None) as audit, patch('sys.stderr', io.StringIO()):
                reply, usage = runtime.chat_turn({}, 'openai', provider, transcript, tools, offered,
                                                 {}, max_tool_rounds=3)
                audit.finish(reply, bool(usage.get('error')))
            self.assertTrue(all('scoped recall' in request for request in requests))
            self.assertNotIn('scoped recall', json.dumps(transcript))
            self.assertNotIn('warehouse', json.dumps(transcript))
            return 'warehouse' in requests[0]

        rejected = False
        self.assertTrue(exercise('List products', ['draft_listing']))
        self.assertEqual(calls, [])
        rejected = True
        exercise('List products', ['inventory_lookup', 'draft_listing'])
        self.assertEqual(calls, ['inventory_lookup'])
        rejected = False
        exercise('List products', ['inventory_lookup', 'draft_listing'])
        self.assertEqual(calls, ['inventory_lookup', 'draft_listing'])
        self.assertFalse(exercise('Other request', ['draft_listing']))
        self.assertEqual(calls, ['draft_listing'])
        self.assertIn('"prevented": 2', self.call('show ' + key))
        self.assertIn('"passed": 1', self.call('show ' + key))

    def test_correction_does_not_execute_or_change_completed_work(self):
        self.todo.user_change(self.todo.view()[0], None, 'add', items=['Already shipped', 'Draft'])
        generation, steps = self.todo.view()
        self.todo.user_change(generation, steps[0], 'status', status='completed')
        key = self.note('wrong @step:2 Check inventory before drafting')
        self.assertEqual(self.todo.snapshot()[1]['text'], 'Draft')
        self.call(f'plan {key} #1', ok=False)
        self.call('plan ' + key, conversation='other', ok=False)
        self.todo.bind_conversation('current')
        self.call('plan ' + key)
        self.assertEqual([(s['text'], s['status']) for s in self.todo.snapshot()],
                         [('Already shipped', 'completed'), ('Check inventory before drafting', 'pending')])
        self.call('plan ' + key, ok=False)
        self.assertEqual(self.doc.read_bytes(), self.original)
        key = self.note('wrong @step:2 Ask first')
        generation, steps = self.todo.view()
        self.todo.user_change(generation, steps[1], 'edit', item='Newer edit')
        self.call('plan ' + key, ok=False)
        self.assertEqual(self.todo.snapshot()[1]['text'], 'Newer edit')

    def test_review_restart_attach_and_undo_around_unrelated_edits(self):
        key = self.note()
        action = self.propose(key)
        self.assertEqual(self.doc.read_bytes(), self.original)
        self.files = self.clients['edit_file'] = FileToolsClient(PermissionState(permission_mode='accept_edits'))
        self.files.set_cwd(self.root)
        self.assertIn(action, self.call('show ' + key))
        self.assertIn('Verified', self.call(action))
        self.call(action, ok=False)
        self.assertIn(b'1. Check stock first\r\n', self.doc.read_bytes())
        session = AgentSession({}, cwd=self.root)
        self.addCleanup(session.close)
        sources = self.workspace.sources = ContextSources(session, self.workspace.history)
        sources.messages = lambda: self.messages
        notices = []
        sources.notify = notices.append
        sources.preview('Follow @"sales runbook.md"')
        self.assertEqual(notices, [])
        text = sources.expand('Follow @"sales runbook.md"')
        self.assertIn('reviewed revision', notices[-1])
        self.assertNotIn(key, text)
        self.assertIn('1. Check stock first', text)
        self.assertNotIn('private response', text)
        self.messages.append({'role': 'user', 'content': text})
        self.assertIn('sales runbook.md', self.call('sources'))
        self.files.set_cwd(self.root.parent)
        self.assertNotIn(key, self.call('list'))
        self.call('show ' + key, ok=False)
        self.files.set_cwd(self.root)
        self.doc.write_bytes(b'New intro\r\n' + self.doc.read_bytes())
        undo = re.search(r'/feedback (undo \w+ \w+)', self.call('undo ' + key))[1]
        self.assertIn('New intro', self.doc.read_text())
        self.call(undo)
        self.assertEqual(self.doc.read_bytes(), b'New intro\r\n' + self.original)
        self.call(undo, ok=False)
        self.assertIn('reverted: 1', self.call('stats'))

    def test_changed_file_revised_proposal_dismissal_and_duplicate_step(self):
        key = self.note()
        stale = self.propose(key)
        updated = self.propose(key, 'Check inventory')
        self.call(stale, ok=False)
        self.doc.write_bytes(self.original + b'More notes\n')
        self.assertIn('changed since review', self.call(updated, ok=False))
        self.assertEqual(self.doc.read_bytes(), self.original + b'More notes\n')
        fresh = self.propose(key)
        self.call('dismiss ' + key)
        self.call(fresh, ok=False)
        key = self.note()
        self.call(self.propose(key))
        self.doc.write_bytes(self.doc.read_bytes() + b'1. Check stock first\n')
        self.assertIn('ambiguous', self.call('undo ' + key, ok=False))
        self.assertEqual(self.doc.read_bytes().count(b'Check stock first'), 2)

    def test_deny_or_revoke_read_and_write_permissions(self):
        key = self.note()
        action = self.propose(key)
        self.files.set_policy(LocalShellPolicy(interactive=False))
        self.call(action, ok=False)
        self.files.set_policy(LocalShellPolicy(interactive=True, input_fn=lambda prompt: 'n'))
        self.files.bind_permissions(PermissionState(permission_mode='prompt_all'))
        self.call(action, ok=False)
        self.files.bind_permissions(PermissionState(permission_mode='accept_edits'))
        register_required_policy('deny-feedback', lambda event, payload: payload['tool'] != 'edit_file')
        self.addCleanup(unregister_required_policy, 'deny-feedback')
        self.assertIn('denied', self.call(self.propose(key), ok=False))
        register_required_policy('deny-read', lambda event, payload: False)
        self.addCleanup(unregister_required_policy, 'deny-read')
        self.call(f'propose {key} sales runbook.md:2', ok=False)
        self.assertEqual(self.doc.read_bytes(), self.original)

    def test_interrupted_write_is_reconciled_by_readback_not_replayed(self):
        key = self.note()
        action = self.propose(key)
        real = self.files.apply_edits

        def interrupt(changes):
            real(changes)
            raise KeyboardInterrupt

        with patch.object(self.files, 'apply_edits', side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.call(action)
        self.assertIn('Verified', self.call('show ' + key))
        self.call(action, ok=False)
        self.assertEqual(self.doc.read_bytes().count(b'Check stock first'), 1)

    def test_failed_readback_never_claims_success(self):
        key = self.note()
        action = self.propose(key)
        real = self.files.apply_edits

        def change_after_write(changes):
            result = real(changes)
            self.doc.write_text('Someone else edited')
            return result

        with patch.object(self.files, 'apply_edits', side_effect=change_after_write):
            self.assertIn('Readback differs', self.call(action, ok=False))
        self.assertIn('no automatic retry', self.call(action, ok=False))
        self.assertEqual(self.doc.read_text(), 'Someone else edited')

    def test_refuses_secrets_traversal_symlink_and_installed_files(self):
        secret = 'ghp_' + 'Aa73bd' * 7
        self.assertNotIn(secret, self.call('wrong ' + secret, ok=False))
        key = self.note()
        (self.root / 'link.md').symlink_to(self.doc)
        (self.root / 'secret.md').write_text(secret)
        (self.root / 'bom.md').write_bytes(b'\xef\xbb\xbfheader\n')
        for name in ['../outside.md', str(self.doc), 'link.md', 'secret.md', 'bom.md', '.env.md']:
            self.assertNotIn(secret, self.call(f'propose {key} {name}:1', ok=False))
        self.assertNotIn(secret, self.call(f'propose {key} sales runbook.md:2 {secret}', ok=False))
        self.assertEqual(self.doc.read_bytes(), self.original)
        self.assertNotIn(secret, self.call('show ' + key))
        self.assertFalse(any(secret in p.read_text() for p in feedback._directory(self.root).glob('*.json')))

    def test_cli_feedback_is_local_and_does_not_capture_transcripts(self):
        out = io.StringIO()
        with redirect_stdout(out):
            result = handle_slash_command('/feedback helpful keep asking first', {}, '', '', None,
                                          tool_map=self.clients, messages=self.messages,
                                          current_conv=SimpleNamespace(id='current'))
        self.assertIsNone(result)
        self.assertIn('@reply:1', out.getvalue())
        key = re.search(r'Saved locally: (\w+)', out.getvalue())[1]
        self.assertIn('Already recorded', self.call('helpful keep asking first'))
        self.assertIn('compare before applying', self.call('wrong different advice'))
        path = feedback._directory(self.root) / (key + '.json')
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(sensitive_path_reason(str(path)))
        self.assertNotIn('customer data', path.read_text())
        self.assertNotIn('private response', path.read_text())
        self.call('outcome ' + key + ' fixed')
        self.assertIn('1 fixed', self.call('stats'))
        self.call('forget ' + key)
        self.assertFalse(path.exists())

    def test_known_tool_worker_and_revoked_plugin(self):
        self.workspace.history.begin_turn()
        self.workspace.history.record('read_file', {'path': 'doc.md'}, 'private result', False)
        self.clients['fan_out'] = SimpleNamespace(jobs=lambda: [{'id': 'j4', 'status': 'done'}])
        self.note('helpful @tool:1')
        self.note('wrong @worker:j4 review again')
        self.call('blocked @tool:99 no', ok=False)
        src = self.root / 'sample'
        src.mkdir()
        (src / 'conch-plugin.json').write_text(json.dumps({'name': 'sample', 'version': '1', 'api': 1}))
        (src / 'readme.md').write_text('Instructions\n')
        installed = plugin_store.install(str(src), trust=True)
        self.addCleanup(Path(installed['root']).chmod, 0o700)
        key = self.note('wrong @plugin:sample Check stock first')
        action = self.propose(key)
        preference, _ = self.automatic(key, 'plugin:sample products')
        self.call(preference)
        self.assertFalse(self.run_task('products'))
        self.assertIn('Check stock first', self.run_task('products', owner='sample'))
        self.files.set_cwd(installed['root'])
        other = self.note()
        self.call(f'propose {other} readme.md:1', ok=False)
        self.files.set_cwd(self.root)
        plugin_store.disable('sample')
        self.assertFalse(self.run_task('products', owner='sample'))
        self.call(action, ok=False)
        self.assertEqual(self.doc.read_bytes(), self.original)
        report = self.call('report ' + key + ' On startup an error appeared')
        self.assertNotIn('Check stock first', report)
        self.assertIn('sample', report)
        self.call(re.search(r'/feedback (export \w+ \w+)', report)[1])
        self.call('forget ' + key)
        self.assertFalse(list(feedback._directory(self.root).glob('reports/*.json')))
