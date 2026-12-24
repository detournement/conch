"""Accounting must match live request content, not object identity or old caps."""

import unittest
from unittest.mock import patch

from conch import runtime


def _tool(name, description):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": {}},
    }}


class TestTurnCosts(unittest.TestCase):
    def setUp(self):
        self.costs = runtime._TurnCosts()
        self.config = {"chat_model": "cost-test"}
        self.key = runtime.calibration_key("openai", self.config)
        runtime.reset_token_calibration(self.key)
        self.addCleanup(runtime.reset_token_calibration, self.key)

    def test_nested_edits_images_compaction_and_recalibration(self):
        image = {"type": "image", "source": {"data": "x" * 30000}, "name": "a.png"}
        block = {"type": "tool_use", "input": {"args": [1, "é"]}}
        history = [
            {"role": "user", "content": [{"type": "text", "text": "review"}, image]},
            {"role": "assistant", "content": [block]},
        ]

        def check():
            self.costs.next_round()
            self.assertEqual(self.costs.calibration_chars(history), runtime.char_count(history))
            tokens = self.costs.estimate(history, self.key)
            self.assertEqual(tokens, runtime.estimate_tokens(history, key=self.key))
            return tokens

        initial = check()
        self.assertLess(initial, 2000)
        image["source"]["data"] = "larger" * 10000
        self.assertEqual(check(), initial)
        block["input"]["args"][0] = True  # equal to 1, different JSON
        check()
        block["input"]["args"].append("\n" * 400)
        self.assertGreater(check(), initial)
        history.append({"role": "user", "content": "guidance"})
        before = check()
        runtime.record_token_calibration(1500, 1000, self.key)
        self.assertGreater(check(), before)
        runtime.reset_token_calibration(self.key)
        self.assertEqual(check(), before)
        history[:] = [{"role": "user", "content": "summary"}, history[-1]]
        self.assertLess(check(), initial)

    @patch("conch.runtime.get_context_limit", return_value=1000)
    def test_selection_tracks_live_catalog_pins_query_and_limits(self, _):
        tools = [_tool(name, "x" * 300) for name in ("alpha", "beta", "gamma")]
        caps = {"openai": 1, "anthropic": 2}
        pins = set()

        def names(query="gamma", provider="openai"):
            self.costs.next_round()
            selected = runtime.select_request_tools(
                tools, provider, [], caps, pins, query, self.config, _costs=self.costs,
            )
            self.assertEqual(self.costs.calibration_chars([]), runtime.char_count([], selected))
            return [tool["function"]["name"] for tool in selected or []]

        self.assertEqual(names(), ["gamma"])
        self.assertEqual(names(provider="anthropic"), ["gamma", "alpha"])
        self.assertEqual(names("beta"), ["beta"])
        pins.add("alpha")
        self.assertEqual(names(), ["alpha"])
        pins.clear()
        tools[1]["function"]["description"] = "gamma " + "x" * 300
        self.assertEqual(names(), ["beta"])
        caps["openai"] = 2
        self.assertEqual(names(), ["beta", "gamma"])
        runtime.record_token_calibration(1500, 1000, self.key)
        self.assertEqual(names(), ["beta"])
        self.config["chat_model"] = "cost-other"
        self.assertEqual(names(), ["beta", "gamma"])
        tools[2]["function"]["parameters"]["properties"]["arg"] = {"enum": ["z" * 2000]}
        self.assertEqual(names(), ["beta"])
        tools[:] = [_tool("delta", "search")]
        self.assertEqual(names(), ["delta"])
        tools.clear()
        self.assertEqual(names(), [])
