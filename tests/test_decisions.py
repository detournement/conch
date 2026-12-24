"""Offline protocol, policy and billing tests for the two routing APIs."""

import io
import json
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from conch import decisions


def _response(engine):
    role = {"type": "choice", "choice": "review", "confidence": 0.87}
    effort = {"type": "choice", "choice": "heavy", "confidence": 0.76}
    probabilities = {
        "supervisor": 0.01, "coding": 0.05, "exploration": 0.02,
        "review": 0.9, "documentation": 0.02,
    }
    usage = {"input_tokens": 1500, "output_tokens": 15}
    if engine == "jev":
        role["probabilities"] = probabilities
        return {"model": "jev-1.16.0", "answers": {"role": role, "effort": effort}, "usage": usage}
    role["probabilities"] = [{"value": value, "probability": p} for value, p in probabilities.items()]
    return {
        "model": "gpt-6-luna", "usage": usage,
        "answers": [dict(effort, name="effort"), dict(role, name="role")],
    }


class DecisionTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            "TYPESAFE_API_KEY": "jev-test-value", "OPENAI_API_KEY": "openai-test-value",
            "HTTPS_PROXY": "https://proxy.invalid", "OPENAI_BASE_URL": "https://wrong.invalid",
            "OTHER_KEY": "other-test-value",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        network = patch("http.client.HTTPSConnection")
        self.connect = network.start()
        self.addCleanup(network.stop)
        self.conn = self.connect.return_value
        self.config = {
            "provider": "openai", "chat_model": "gpt-6-luna", "routing_mode": "balanced",
            "api_key_env": "OTHER_KEY", "base_url": "https://wrong.invalid", "context": "private",
        }

    def classify(self, engine, payload=None, *, text="Review the latest changes", status=200, **config):
        if payload is None:
            payload = _response(engine)
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        response = io.BytesIO(body)
        response.status = status
        self.conn.getresponse.return_value = response
        cfg = dict(self.config, routing_engine=engine)
        cfg.update(config)
        return decisions.classify(engine, text, cfg)

    def assert_failed(self, result):
        self.assertTrue(result.error)
        self.assertEqual((result.role, result.effort, result.confidence), ("", "", 0.0))
        self.assertNotIn("test-value", repr(result))

    def test_pinned_one_shot_requests_without_session_context(self):
        text = "Review λ" * 400
        for engine, host, path, model, field in (
            ("jev", "api.typesafe.ai", "/v1/systemone", "jev-1.16.0", "state"),
            ("openai", "api.openai.com", "/v1/decisions", "gpt-6-luna", "input"),
        ):
            with self.subTest(engine=engine):
                self.connect.reset_mock()
                result = self.classify(engine, text=text)
                self.assertEqual((result.role, result.effort, result.confidence), ("review", "heavy", 0.76))
                self.assertFalse(result.error)
                self.assertEqual((result.input_tokens, result.output_tokens), (1500, 15))
                self.connect.assert_called_once()
                self.assertEqual(self.connect.call_args.args, (host,))
                self.assertGreater(self.connect.call_args.kwargs["timeout"], 0)
                self.conn.request.assert_called_once()
                self.conn.close.assert_called_once()
                method, endpoint, raw, headers = self.conn.request.call_args.args
                self.assertEqual((method, endpoint), ("POST", path))
                self.assertEqual(headers["Authorization"], f"Bearer {engine}-test-value")
                self.assertNotIn(b"test-value", raw)
                self.assertNotIn(b"private", raw)
                body = json.loads(raw)
                self.assertEqual(body["model"], model)
                self.assertEqual(body[field], text[:2048])
                questions = body["questions"]
                if engine == "openai":
                    self.assertEqual(body["prompt_cache_options"], {"mode": "explicit"})
                    self.assertEqual(len(questions), 2)
                    questions = {q["name"]: q for q in questions}
                self.assertEqual(set(questions), {"role", "effort"})
                for name, question in questions.items():
                    self.assertEqual(question["type"], "choice")
                    values = (set(question["criteria"]) if engine == "jev" else
                              {item["value"] for item in question["choices"]})
                    self.assertEqual(values, {"supervisor", "coding", "exploration", "review", "documentation"}
                                     if name == "role" else {"light", "standard", "heavy"})

    def test_jev_introductory_pricing_ends_at_utc_midnight(self):
        with patch.object(decisions, "datetime") as clock:
            for instant, rate in ((datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc), 0.021),
                                  (datetime(2027, 1, 1, tzinfo=timezone.utc), 0.042)):
                clock.now.return_value = instant
                self.assertAlmostEqual(self.classify("jev").cost_usd, 1500 * rate / 1e6, places=12)
                clock.now.assert_called_with(timezone.utc)

    def test_decisions_only_charges_for_input_including_cache_adjustments(self):
        self.assertAlmostEqual(self.classify("openai").cost_usd, 1500 * 0.10 / 1e6, places=12)
        payload = _response("openai")
        payload["usage"]["input_tokens_details"] = {"cached_tokens": 1024, "cache_write_tokens": 256}
        result = self.classify("openai", payload)
        self.assertAlmostEqual(result.cost_usd, (220 * 0.10 + 1024 * 0.01 + 256 * 0.125) / 1e6, places=12)
        del payload["usage"]
        self.assertIsNone(self.classify("openai", payload).cost_usd)

    def test_no_requests_without_explicit_permission_and_api_billing(self):
        for config in (
            {"local_only": "true"}, {"provider": "custom"}, {"provider": "ollama", "local_only": "false"},
            {"provider": "codex"}, {"provider": "claude-code"}, {"provider": ""},
            {"chat_model": "unpriced"}, {"routing_mode": "private"}, {"routing_mode": "off"},
            {"routing_mode": "unknown"}, {"routing_engine": "jev"}, {"routing_engine": "local"},
        ):
            with self.subTest(config=config):
                self.assert_failed(self.classify("openai", **config))
        for engine in ("unknown", "local"):
            self.assertFalse(decisions.available(engine))
            self.assert_failed(self.classify(engine))
        self.connect.assert_not_called()

    def test_keys_are_distinct_and_never_fall_back(self):
        for engine, name in (("jev", "TYPESAFE_API_KEY"), ("openai", "OPENAI_API_KEY")):
            self.assertTrue(decisions.available(engine))
            with patch.dict(os.environ, {name: " "}):
                self.assertFalse(decisions.available(engine))
                self.assert_failed(self.classify(engine))
            with patch.dict(os.environ, {name: "test-value\r\nAnother: value"}):
                self.assert_failed(self.classify(engine))
        self.connect.assert_not_called()

    def test_secret_detection_before_clipping(self):
        for text in ("  ", "password: sensitive-value", "a" * 2039 + " sk-" + "b" * 24):
            self.assert_failed(self.classify("jev", text=text))
        self.connect.assert_not_called()

    def test_no_redirects_retries_or_error_text_leaks(self):
        for status in (307, 401, 429, 503):
            self.conn.reset_mock()
            result = self.classify("openai", b"openai-test-value", status=status)
            self.assert_failed(result)
            self.assertIn(f"HTTP {status}", result.error)
            self.conn.request.assert_called_once()
            self.conn.close.assert_called_once()
        self.conn.reset_mock()
        self.conn.request.side_effect = TimeoutError("openai-test-value")
        self.assert_failed(self.classify("openai"))
        self.conn.request.assert_called_once()
        self.conn.close.assert_called_once()

    def test_malformed_or_excessive_responses(self):
        good = json.dumps(_response("jev")).encode()
        for raw in (b"{", b"\xff", b"null", b"[" * 3000, good + b" " * 65536,
                    good.replace(b'"role":', b'"role": {}, "role":')):
            self.assert_failed(self.classify("jev", raw))
        for usage in ({"input_tokens": -1}, {"output_tokens": True}, {"input_tokens": 1e200},
                      {"input_tokens_details": {"cached_tokens": 1501}}):
            payload = _response("openai")
            payload["usage"].update(usage)
            self.assert_failed(self.classify("openai", payload))

    def test_missing_confidence_requires_unambiguous_probabilities(self):
        for engine in ("jev", "openai"):
            payload = _response(engine)
            role, effort = ((payload["answers"]["role"], payload["answers"]["effort"])
                            if engine == "jev" else reversed(payload["answers"]))
            del role["confidence"]
            effort["confidence"] = 1
            self.assertEqual(self.classify(engine, payload).confidence, 0.9)
            del effort["confidence"]
            self.assert_failed(self.classify(engine, payload))

    def test_malformed_or_contradictory_answers_keep_billable_usage(self):
        for change in (
            {"choice": "compaction"}, {"choice": "coding"}, {"choice": []}, {"type": "refusal"},
            {"probabilities": {"review": 1}}, {"probabilities": []},
            {"probabilities": {"supervisor": 0, "coding": 0.5, "review": 0.5,
                               "documentation": 0, "exploration": 0}},
            *({"confidence": c} for c in (True, -1, 1.01, "test-value", None, float("nan"), float("inf"))),
        ):
            payload = _response("jev")
            payload["answers"]["role"].update(change)
            result = self.classify("jev", payload)
            self.assert_failed(result)
            self.assertEqual(result.input_tokens, 1500)
            self.assertGreater(result.cost_usd, 0)

    def test_openai_requires_two_distinct_named_answers_and_unique_values(self):
        payload = _response("openai")
        effort, role = payload["answers"]
        for answers in ([role], [role, role], [role, effort, effort], [role, dict(effort, name="unknown")],
                        [role, dict(effort, choice="review")], [effort, {"type": "refusal", "name": "role"}]):
            self.assert_failed(self.classify("openai", dict(payload, answers=answers)))
        role["probabilities"].append(role["probabilities"][0])
        self.assert_failed(self.classify("openai", payload))
