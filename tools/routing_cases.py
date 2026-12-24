"""Two repository regressions plus 24 QuixBugs repairs and 24 Exercism implementations.

Read pinned Git objects, never working copies. Tests and reference solutions are
supervisor-only; all submitted Python runs in separate networkless containers.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass

from conch.evals.benchmark_cases import REVISION, TASKS

REVISIONS = {
    'conch': REVISION,
    'quix': '4257f44b0ff1181dedaedee6a447e133219fcebf',
    'exercism': 'e3373ab30ad213d29aa0abf6c5f1e24da3c2c512',
}
REPAIRS = '''bitcount bucketsort find_first_in_sorted find_in_sorted gcd get_factors hanoi
is_valid_parenthesization rpn_eval kth lcs_length shunting_yard lis max_sublist_sum mergesort
next_palindrome next_permutation pascal possible_change powerset quicksort sieve subsequences to_base'''.split()
IMPLEMENTATIONS = '''leap two-fer acronym anagram armstrong-numbers darts difference-of-squares grains
hamming isogram luhn matching-brackets matrix pangram raindrops reverse-string roman-numerals
run-length-encoding scrabble-score sum-of-multiples triangle word-count flatten-array collatz-conjecture'''.split()


@dataclass(frozen=True)
class Case:
    name: str
    path: str
    prompt: str
    source: str
    checks: str
    reference: str

    @property
    def sha256(self):
        return hashlib.sha256(self.source.encode()).hexdigest()


def cases(corpus, env):
    from tools.benchmark import checkout

    def blob(repo, path, optional=False):
        result = subprocess.run(['git', '--no-replace-objects', '-C', corpus / repo, 'cat-file', 'blob',
                                 f'{REVISIONS[repo]}:{path}'], capture_output=True, timeout=10,
                                env=dict(env, GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0'))
        if optional and result.returncode and b'does not exist' in result.stderr:
            return ''
        result.check_returncode()
        return result.stdout.decode('utf-8')

    for name, task in TASKS.items():
        source = checkout(task, env)
        yield Case('conch/' + name, task.path, task.prompt, source, task.checks, source.replace(*task.control))
    for repair, exercise in zip(REPAIRS, IMPLEMENTATIONS):
        path = f'python_programs/{repair}.py'
        vectors = [json.loads(line) for line in blob('quix', f'json_testcases/{repair}.json').splitlines() if line.strip()]
        if not vectors:
            raise ValueError('Empty QuixBugs fixture')
        checks = f'''import json, signal
from candidate import {repair} as solve

def too_slow(*args):
    raise AssertionError('nonterminating')

signal.signal(signal.SIGALRM, too_slow)
signal.setitimer(signal.ITIMER_REAL, 1.0)
try:
    for args, wanted in {vectors!r}:
        try:
            got = json.loads(json.dumps(solve(*args), allow_nan=False))
        except Exception as exc:
            raise AssertionError('invalid solution') from exc
        assert got == wanted
finally:
    signal.setitimer(signal.ITIMER_REAL, 0)
'''
        prompt = (f'Fix the defective {repair} function in {path}. Keep its signature, algorithm and documented '
                  'behavior. Read and edit that file only. Apply the repair on disk; independent tests run afterward.')
        yield Case('quix/' + repair, path, prompt, blob('quix', path), checks,
                   blob('quix', f'correct_python_programs/{repair}.py'))
        module = exercise.replace('-', '_')
        folder = f'exercises/practice/{exercise}/'
        instructions = (blob('exercism', folder + '.docs/introduction.md', optional=True) + '\n' +
                        blob('exercism', folder + '.docs/instructions.md'))
        path = f'practice/{module}.py'
        prompt = (f'Implement the Python API in {path}. Read and edit that file only. Save your solution on disk. '
                  'Independent tests run afterward.\n' + instructions)
        tests = blob('exercism', folder + module + '_test.py')
        checks = f'''import candidate, io, sys, types, unittest
sys.modules[{module!r}] = candidate
suite = types.ModuleType('held_out')
exec({tests!r}, vars(suite))
result = unittest.TextTestRunner(stream=io.StringIO()).run(unittest.defaultTestLoader.loadTestsFromModule(suite))
assert result.testsRun > 0 and not result.skipped and result.wasSuccessful()
'''
        yield Case('exercism/' + exercise, path, prompt, blob('exercism', folder + module + '.py'),
                   checks, blob('exercism', folder + '.meta/example.py'))
