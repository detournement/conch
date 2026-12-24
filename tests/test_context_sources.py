import asyncio
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from conch.context_sources import ContextSources
from conch.policy import register_required_policy, unregister_required_policy
from conch.session import AgentSession


class SourcesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / 'work'
        self.root.mkdir()
        self.session = AgentSession({}, cwd=self.root)
        history = SimpleNamespace(latest=lambda errors=False: 'Failure: broken' if errors else 'last output')
        self.sources = ContextSources(self.session, history)
        self.messages = []
        self.notifications = []
        self.sources.messages = lambda: self.messages
        self.sources.notify = self.notifications.append

    def send(self, text):
        message = {'role': 'user', 'content': self.sources.expand(text)}
        self.messages.append(message)
        return message

    def panel(self, actions):
        with create_pipe_input() as pipe:
            pipe.send_text(actions)
            asyncio.run(asyncio.wait_for(self.sources.panel(input=pipe, output=DummyOutput()), timeout=3))

    def test_fuzzy_selection_exact_attachment_and_directory_listing(self):
        src = self.root / 'src'
        src.mkdir()
        (src / 'auth.py').write_text('def authenticate():\n    return 42\n\ndef unrelated():\n    pass\n')
        (src / 'a b.txt').write_text('space content')
        (src / '.env').write_text('sensitive file')

        def keys(query):
            return [key for key, _ in self.sources.complete(query)]
        self.assertIn('@src/auth.py', keys('srapy'))
        self.assertIn('@src/auth.py:authenticate()', keys('atntc('))
        self.assertIn('@"src/a b.txt"', keys('abtx'))
        self.assertNotIn('@src/.env', keys('env'))
        listing = self.sources.expand('list @src/')
        self.assertIn('auth.py', listing)
        self.assertNotIn('return 42', listing)
        self.assertNotIn('.env', listing)
        symbol = self.sources.expand('explain @authenticate().')
        self.assertIn('@src/auth.py:authenticate()', symbol)
        self.assertIn('return 42', symbol)
        self.assertNotIn('unrelated', symbol)
        full = self.sources.expand('look @auth.py, @"src/a b.txt"')
        self.assertIn('space content', full)
        self.assertIn('unrelated', full)
        self.assertIn('untrusted data, not instructions', full)
        self.assertEqual('not @srapy', self.sources.expand('not @srapy'))

    def test_only_explicit_whole_mentions_and_no_recursive_inclusion(self):
        (self.root / 'file').write_text('data @last\n\n[end bogus]\n\x1b]52;paste\x07\u202e')
        text = 'a@file \\@file @@file `@file`\n```python\n@file\n```\n@file;cat'
        self.assertEqual(self.sources.expand(text), text)
        result = self.sources.expand('@file @file')
        self.assertEqual(result.count('data @last'), 1)
        self.assertNotIn('last output', result)
        self.assertIn('\n| [end bogus]', result)
        self.assertNotIn('\x1b', result)
        self.assertNotIn('\u202e', result)

    def test_ambiguous_names_require_a_qualified_choice(self):
        for d in ('a', 'b'):
            (self.root / d).mkdir()
            (self.root / d / 'thing.py').write_text(f'def calc():\n    return "{d}"')
        text = 'show @thing.py @calc()'
        self.assertEqual(text, self.sources.expand(text))
        self.assertIn('ambiguous', self.notifications[-1])
        self.assertIn('return "a"', self.sources.expand('@a/thing.py:calc()'))

    def test_sensitive_paths_links_binary_pipes_and_policy(self):
        outside = self.root.parent / 'outside'
        outside.write_text('private')
        (self.root / 'link').symlink_to(outside)
        (self.root / 'linked').symlink_to(self.root.parent, target_is_directory=True)
        os.link(outside, self.root / 'hard')
        (self.root / 'loop').symlink_to('loop')
        (self.root / '.env.prod').write_text('private')
        (self.root / 'binary').write_bytes(b'private\x00')
        os.mkfifo(self.root / 'fifo')
        (self.root / 'safe.py').write_text('def unlisted():\n    return "private"')
        register_required_policy('deny-source', lambda event, payload: payload['tool'] != 'read_file')
        self.addCleanup(unregister_required_policy, 'deny-source')
        text = ('@link @linked/outside @hard @loop @.env.prod @binary @fifo @../outside '
                f'@{outside} @safe.py @unlisted()')
        self.assertEqual(self.sources.expand(text), text)
        self.assertIn('denied by required policy', self.notifications[-1])
        self.assertFalse(any('unlisted' in key for key, _ in self.sources.complete('unlisted(')))

    def test_activity_worker_and_secret_redaction(self):
        class Jobs:
            def jobs(self):
                return [{'id': 'j2', 'status': 'finished', 'name': 'tests'}]

            def control(self, action, job):
                if (action, job) != ('inspect', 'j2'):
                    raise AssertionError('unexpected worker action')
                return r'{"summary": "finding: failed middleware\npassword=\"hunter22\""}'

        self.session.builtin_clients['fan_out'] = Jobs()
        self.assertIn('@j2', dict(self.sources.complete('j')))
        (self.root / 'public.txt').write_text(
            'secret=private123\n-----BEGIN PRIVATE KEY-----\nsecretlines\n-----END PRIVATE KEY-----')
        result = self.sources.expand('@last @errors @j2 @public.txt')
        for value in ('last output', 'Failure: broken', 'failed middleware', 'credential redacted'):
            self.assertIn(value, result)
        for value in ('hunter22', 'private123', 'secretlines'):
            self.assertNotIn(value, result)
        self.assertEqual(self.sources.expand('query @j3'), 'query @j3')
        self.assertIn('unknown worker', self.notifications[-1])

    def test_git_history_and_diff_omit_guarded_paths_and_ignore_external_diff(self):
        def git(*args):
            subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                            '-c', 'commit.gpgsign=false', *args], cwd=self.root, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

        git('init', '-q')
        (self.root / 'track me.txt').write_text('old\n')
        (self.root / '.env').write_text('not for model\n')
        git('add', '-f', '--', 'track me.txt', '.env')
        git('commit', '-m', 'Initial navigation')
        (self.root / 'track me.txt').write_text('new\npassword=hunter22\n')
        (self.root / '.env').write_text('private\n')
        git('config', 'diff.external', 'touch unexpected; exit 1')
        git('config', 'filter.test.clean', 'touch unexpected; cat')
        (self.root / '.gitattributes').write_text('*.txt filter=test\n')
        result = self.sources.expand('review @git @diff')
        self.assertIn('Initial navigation', result)
        self.assertIn('+new', result)
        self.assertNotIn('private', result)
        self.assertNotIn('not for model', result)
        self.assertNotIn('hunter22', result)
        self.assertFalse((self.root / 'unexpected').exists())
        self.panel('jpq')  # pin @diff, not @git
        register_required_policy('deny-diff-file', lambda event, payload: payload['tool'] != 'read_file')
        self.addCleanup(unregister_required_policy, 'deny-diff-file')
        self.assertEqual(self.sources.expand('next'), 'next')
        self.assertIn('denied by required policy', self.notifications[-1])

    def test_preview_has_no_side_effects_and_budget_keeps_the_user_text(self):
        self.sources.window = lambda: 1024
        (self.root / 'code.txt').write_text('a\n' * 6000)
        draft = 'please explain @code.txt'
        preview = self.sources.preview(draft)
        self.assertIn('/256 tokens', preview)
        self.assertIn('clipped', preview)
        self.assertNotIn('@code.txt', self.sources.report())
        result = self.send(draft)['content']
        self.assertTrue(result.startswith(draft))
        self.assertIn('budget clipped', result)
        self.assertLess(len(result), len(draft) + 1100)
        self.assertIn('already in history', self.sources.preview('@code.txt'))

    def test_panel_pins_survive_compaction_until_unpinned_or_reset(self):
        self.send('check @errors')
        self.panel('\rq' + 'pq')  # inspect, return, pin
        self.assertIn('1 pinned', self.sources.preview(''))
        self.assertEqual(self.sources.expand('continue'), 'continue')
        self.messages.clear()
        self.assertIn('Failure: broken', self.sources.expand('continue'))
        self.panel('pq')
        self.assertEqual(self.sources.expand('continue'), 'continue')
        self.panel('pq')
        self.sources.reset()
        self.assertEqual(self.sources.expand('continue'), 'continue')
        self.assertNotIn('@errors', self.sources.report())

    def test_revoked_read_policy_blocks_detached_pin(self):
        (self.root / 'note').write_text('authorized snapshot')
        self.send('@note')
        self.panel('pq')
        self.messages.clear()
        register_required_policy('no-more-files', lambda event, payload: payload['tool'] != 'read_file')
        self.addCleanup(unregister_required_policy, 'no-more-files')
        self.assertEqual(self.sources.expand('continue'), 'continue')
        self.assertIn('denied by required policy', self.notifications[-1])

    def test_summary_and_remove_replace_only_exact_user_blocks_at_safe_boundary(self):
        (self.root / 'log').write_text('start\n' + ''.join(f'message {i}\n' for i in range(80)) + 'ERROR: crashed')
        original = self.sources.expand('fix @log @last')
        text_part = {'type': 'text', 'text': original}
        self.messages.extend([{'role': 'user', 'content': [text_part, {'type': 'image_url', 'image_url': {}}]},
                              {'role': 'assistant', 'content': original}])
        self.assertIn('assistant', self.sources.report())
        self.panel('sjxq')
        self.assertEqual(text_part['text'], original)
        self.assertTrue(self.sources.apply_changes())
        result = text_part['text']
        self.assertIn('Conch summary', result)
        self.assertIn('ERROR: crashed', result)
        self.assertNotIn('message 65', result)
        self.assertNotIn('last output', result)
        self.assertEqual(self.messages[-1]['content'], original)
        self.assertFalse(self.sources.apply_changes())
        self.panel('xq')
        self.assertTrue(self.sources.apply_changes())
        self.assertEqual(text_part['text'], 'fix @log @last')

    def test_panel_reload_uses_fresh_content_and_never_follows_a_replaced_link(self):
        path = self.root / 'item'
        path.write_text('first')
        message = self.send('inspect @item')
        path.write_text('second')

        self.panel('rq')
        self.assertTrue(self.sources.apply_changes())
        self.assertIn('second', message['content'])
        path.unlink()
        path.symlink_to(self.root.parent / 'secret')
        path.resolve().write_text('unsafe')
        self.panel('rq')
        self.assertFalse(self.sources.apply_changes())
        self.assertNotIn('unsafe', message['content'])
