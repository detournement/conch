"""Failures at the repository benchmark's admission and metering boundary."""
import json
import time
import unittest

from conch.evals.benchmark import MODELS, Failure, Meter, prepare


MODEL = MODELS[0]


def completion(**fields):
    return json.dumps({"model": MODEL, "choices": [{"finish_reason": "stop"}], **fields})


class BenchmarkAccountingTests(unittest.TestCase):
    def test_usage_only_stream_trailer_and_unmetered_followup(self):
        meter = Meter(calls=1)
        event = completion(choices=[{"finish_reason": "tool_calls", "delta": {
            "tool_calls": [{"id": "call1"}, {"id": "call2"}]}}])
        usage = completion(choices=[], usage={"cost": .0025})
        meter.observe(f": keepalive\n\ndata: {event}\n\ndata: {usage}\n\ndata: [DONE]\n", True, MODEL)
        self.assertEqual(meter.tool_requests, 2)
        self.assertEqual(meter.cost, .0025)
        meter.calls += 1
        meter.observe(completion(usage={"total_tokens": 200}), False, MODEL)
        self.assertIsNone(meter.cost)

    def test_truncated_or_switched_response_cannot_be_credited(self):
        for body, streamed in [(f"data: {completion()}\n", True),
                               (completion(model="unexpected"), False),
                               (completion(choices=[{"finish_reason": "length"}]), False)]:
            with self.subTest(body=body), self.assertRaises(Failure):
                Meter(calls=1).observe(body, streamed, MODEL)

    def test_cost_zero_is_not_missing_and_invalid_charges_are_unknown(self):
        for cost, expected in [(0, 0), (False, None), (-1, None), (None, None), (float("nan"), None)]:
            meter = Meter(calls=1)
            meter.observe(completion(usage={"cost": cost}), False, MODEL)
            self.assertEqual(meter.cost, expected)

    def test_no_charge_for_rejected_extra_call(self):
        meter = Meter(calls=1)
        meter.observe(completion(usage={"cost": .01}), False, MODEL)
        with self.assertRaisesRegex(Failure, "call_budget"):
            meter.complete(b"", {}, MODEL, 1, time.monotonic() + 20)
        self.assertEqual(meter.cost, .01)


class BenchmarkAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.request = {"model": MODEL, "messages": [{"role": "user", "content": "request"}],
                        "tools": [{"type": "function", "function": {"name": name}}
                                  for name in ("read", "edit", "write")]}

    def test_agent_cannot_request_paid_plugins_or_raise_budget(self):
        self.request.update(plugins=[{"id": "web"}], models=["another"], max_tokens=32000,
                            provider={"allow_fallbacks": True})
        sent = json.loads(prepare(self.request, "pi", MODEL, 500))
        self.assertNotIn("models", sent)
        self.assertNotIn("plugins", sent)
        self.assertNotIn("allow_fallbacks", sent["provider"])
        self.assertEqual(sent["max_tokens"], 500)

    def test_different_model_extra_authority_and_external_media_rejected(self):
        for fields in [{"model": "other"},
                       {"tools": self.request["tools"] + [{"type": "function", "function": {"name": "bash"}}]},
                       {"messages": [{"content": [{"type": "image_url", "image_url": "https://example.org"}]}]},
                       {"messages": [{"content": "x" * 65536}]}]:
            with self.subTest(fields=list(fields)), self.assertRaises(Failure):
                prepare({**self.request, **fields}, "omp", MODEL, 500)
