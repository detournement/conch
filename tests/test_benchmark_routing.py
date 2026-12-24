"""Paid admission fails closed; no real provider requests in these tests."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from conch.evals.benchmark import Failure, Meter
from tools.benchmark_routing import Budget, LimitedMeter, RESERVE, summarize


class BudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.budget = Budget(Path(tmp.name) / 'run.sqlite', 2 * RESERVE)
        self.budget.create()

    def test_inflight_charges_are_reserved_across_workers(self):
        other = Budget(self.budget.path, self.budget.limit)
        first = self.budget.admit()
        other.admit()
        with self.assertRaisesRegex(Failure, 'spend_limit'):
            self.budget.admit()
        self.budget.settle(first, 0)
        other.settle(other.admit(), .002)
        self.assertEqual(self.budget.report()['known'], {'requests': 2, 'usd': .002})

    def test_missing_usage_halts_further_admissions(self):
        with patch.object(Meter, 'complete', return_value='unmetered'), self.assertRaisesRegex(Failure, 'invalid_cost'):
            LimitedMeter(self.budget).complete()
        with self.assertRaisesRegex(Failure, 'metering_stopped'):
            self.budget.admit()

    def test_early_fallback_is_not_hosted_accuracy_or_completion_latency(self):
        row = dict(arm='jev', decision_usd=.00001, coding_usd=0, calls=0, role_correct=None,
                   fallback=True, status='error', reason='metering_stopped', elapsed_seconds=.02)
        result = summarize([row])['jev']
        self.assertEqual(result['classified'], 0)
        self.assertIsNone(result['median_seconds'])
        self.assertEqual(result['cost_usd'], .00001)

    def test_failed_requests_cannot_disappear_from_cost_per_success(self):
        row = dict(arm='local', elapsed_seconds=1, decision_usd=.001, coding_usd=.01)
        result = summarize([dict(row, status='passed'), dict(row, status='failed')])['local']
        self.assertEqual(result['usd_per_success'], .022)
        partial = summarize([dict(row, status='passed'), dict(row, status='error', coding_usd=None)])['local']
        self.assertIsNone(partial['usd_per_success'])
