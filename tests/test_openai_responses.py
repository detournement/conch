"""Direct OpenAI contract tests; every HTTP call ends in an in-memory fixture."""

import io
import json
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from conch import llm, providers
from conch.ebrake import AgentsCancelled
from conch.eval_policy import EvaluationPolicy


MODEL = "gpt-6.3-astra"
MESSAGES = [{"role": "system", "content": "help"}, {"role": "user", "content": "status"}]
REASONING = {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque-state",
             "summary": [{"type": "summary_text", "text": "Plan"}]}
MESSAGE = {"type": "message", "id": "msg_1", "role": "assistant", "phase": "commentary",
           "content": [{"type": "output_text", "text": "Checking", "annotations": []}]}
CALL = {"type": "function_call", "id": "fc_1", "call_id": "call_1",
        "name": "shell_command", "arguments": '{"command":"git status"}'}
USAGE = {"input_tokens": 30, "input_tokens_details": {"cached_tokens": 10},
         "output_tokens": 17, "output_tokens_details": {"reasoning_tokens": 12}}


def reply(*items, **kwargs):
    return {"status": "completed", "output": items, "usage": USAGE, **kwargs}


def raw(data):
    return io.BytesIO(json.dumps(data).encode())


def stream(*events):
    return io.BytesIO(b"".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode() for event in events
    ))


class ResponsesTest(unittest.TestCase):
    def setUp(self):
        http = patch("urllib.request.urlopen")
        self.http = http.start()
        self.addCleanup(http.stop)
        key = patch.dict("os.environ", {"TEST_CONCH_KEY": "test-only"})
        key.start()
        self.addCleanup(key.stop)
        self.config = {"provider": "openai", "api_key_env": "TEST_CONCH_KEY", "model": MODEL}

    def body(self, endpoint="responses"):
        req = self.http.call_args.args[0]
        self.assertEqual(req.full_url, "https://api.openai.com/v1/" + endpoint)
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Authorization"), "Bearer test-only")
        redirected = urllib.request.HTTPRedirectHandler().redirect_request(
            req, None, 302, "Redirect", {}, "https://elsewhere.invalid/"
        )
        self.assertIsNone(redirected.get_header("Authorization"))
        return json.loads(req.data)

    def test_auto_routing_and_pinned_chat(self):
        for model in (MODEL, "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-sol", "gpt-6-astra",
                      "gpt-5.3-codex", "gpt-5.4-pro", "o3-pro", "o1-pro-2025-03-19"):
            self.assertTrue(providers.uses_responses(model), model)
        for model in ("gpt-6-sol", "gpt-6.1-terra", "gpt-5.5", "gpt-4o"):
            self.assertFalse(providers.uses_responses(model), model)
        self.http.return_value = raw({"choices": [{"message": {"content": "ok"}}]})
        history = [{"role": "assistant", "content": "prior", "_responses_items": [REASONING]}]
        result = providers.raw_openai(dict(self.config, openai_api="chat"), history)
        self.assertEqual(result["content"], "ok")
        body = self.body("chat/completions")
        self.assertEqual(body["messages"], [{"role": "assistant", "content": "prior"}])
        self.assertIn("_responses_items", history[0])

    def test_mixed_input_schemas_and_model_settings(self):
        self.http.return_value = raw(reply(MESSAGE))
        image = {"type": "image", "name": "local.png", "source": {
            "type": "base64", "media_type": "image/png", "data": "abcd"}}
        history = [MESSAGES[0], {"role": "user", "content": [
            {"type": "text", "text": "describe"}, image]}]
        tool = {"type": "function", "function": {"name": "find", "parameters": {
            "type": "object", "properties": {"args": {"type": "array"}}}}}
        config = dict(self.config, base_url="https://elsewhere.invalid", max_output_tokens="321")
        with patch("conch.model_tuning.effort_for", return_value="high"):
            result = providers.raw_openai(config, history, [tool])
        body = self.body()
        self.assertEqual(body["model"], MODEL)
        self.assertEqual(body["max_output_tokens"], 321)
        self.assertEqual(body["reasoning"], {"effort": "high"})
        self.assertFalse(body["store"])
        self.assertIn("reasoning.encrypted_content", body["include"])
        self.assertTrue({"messages", "temperature", "max_completion_tokens", "reasoning_effort",
                         "previous_response_id", "stream_options"}.isdisjoint(body))
        self.assertEqual(body["input"], [MESSAGES[0], {"role": "user", "content": [
            {"type": "input_text", "text": "describe"},
            {"type": "input_image", "image_url": "data:image/png;base64,abcd", "detail": "auto"},
        ]}])
        sent_tool = body["tools"][0]
        self.assertEqual(sent_tool["name"], "find")
        self.assertFalse(sent_tool["strict"])
        self.assertIn("items", sent_tool["parameters"]["properties"]["args"])
        self.assertNotIn("items", tool["function"]["parameters"]["properties"]["args"])
        self.assertEqual(result["content"], "Checking")
        self.assertEqual(result["_usage"], {"input_tokens": 30, "output_tokens": 17,
                                            "cache_read_input_tokens": 10, "reasoning_tokens": 12})

    def test_stateless_replay_and_canonical_calls(self):
        second = dict(CALL, id="fc_2", call_id="call_2")
        items = [REASONING, MESSAGE, CALL, second]
        self.http.side_effect = [raw(reply(*items)), raw(reply(MESSAGE))]
        result = providers.raw_openai(self.config, MESSAGES)
        self.assertEqual(result["content"], "Checking")
        self.assertEqual([c["id"] for c in result["tool_calls"]], ["call_1", "call_2"])
        history = [*MESSAGES, result, {"role": "tool", "tool_call_id": "call_1", "content": "x"},
                   {"role": "tool", "tool_call_id": "call_2", "content": "y"}]
        providers.raw_openai(self.config, history)
        self.assertEqual(self.body()["input"], [*MESSAGES, *items,
            {"type": "function_call_output", "call_id": "call_1", "output": "x"},
            {"type": "function_call_output", "call_id": "call_2", "output": "y"}])
        # A capped or de-duplicated call must not reappear with a stale ID.
        result["tool_calls"] = [dict(result["tool_calls"][0], id="new")]
        built = providers.build_openai_responses_request_body(MODEL, [result], max_output_tokens=50)
        self.assertEqual([item.get("call_id") for item in built["input"]], [None, None, "new"])

    def test_chat_history_can_switch_to_responses(self):
        self.http.return_value = raw(reply(MESSAGE))
        function = {"name": "check", "arguments": "{}"}
        history = [{"role": "assistant", "content": None, "tool_calls": [
            {"type": "function", "id": "chat-id", "function": function}]},
            {"role": "tool", "tool_call_id": "chat-id", "content": "ok"}]
        providers.raw_openai(dict(self.config, model="gpt-5.5", openai_api="responses"), history)
        self.assertEqual(self.body()["input"], [
            {"type": "function_call", "call_id": "chat-id", **function},
            {"type": "function_call_output", "call_id": "chat-id", "output": "ok"}])

    def test_stream_text_and_function_snapshots_are_not_duplicated(self):
        self.http.return_value = stream(
            {"type": "response.reasoning_summary_text.delta", "delta": "Plan"},
            {"type": "response.output_text.delta", "delta": "Check"},
            {"type": "response.output_text.delta", "delta": "ing"},
            {"type": "response.output_item.added", "item": dict(CALL, arguments="")},
            {"type": "response.function_call_arguments.delta", "delta": '{"command":'},
            {"type": "response.function_call_arguments.delta", "delta": '"git status"}'},
            {"type": "response.output_item.done", "item": CALL},
            {"type": "response.completed", "response": reply(REASONING, MESSAGE, CALL)},
        )
        tokens = []
        result = providers.stream_openai(self.config, MESSAGES, on_token=tokens.append)
        body = self.body()
        self.assertTrue(body["stream"])
        self.assertNotIn("stream_options", body)
        self.assertEqual(tokens, ["Check", "ing"])
        self.assertEqual(result["content"], "Checking")
        self.assertEqual(result["_responses_items"], [REASONING, MESSAGE, CALL])
        self.assertEqual(result["tool_calls"], [{"type": "function", "id": "call_1", "function": {
            "name": "shell_command", "arguments": CALL["arguments"]}}])
        self.assertEqual(result["_usage"]["output_tokens"], 17)

    def test_errors_and_truncated_streams_never_dispatch(self):
        for event, detail in [
            ({"type": "response.output_item.done", "item": CALL}, "terminal"),
            ({"type": "error", "message": "quota exceeded"}, "quota exceeded"),
            ({"type": "response.failed", "response": {"error": {"message": "bad"}}}, "bad"),
            ({"type": "response.incomplete", "response": reply(CALL, incomplete_details={
                "reason": "max_output_tokens"})}, "max_output_tokens"),
            ({"type": "response.cancelled", "response": reply(CALL)}, "cancelled"),
        ]:
            with self.subTest(detail=detail):
                self.http.return_value = stream({"type": "response.output_item.added", "item": CALL}, event)
                result = providers.stream_openai(self.config, MESSAGES)
                self.assertTrue(result["_error"])
                self.assertIsNone(result["tool_calls"])
                self.assertIn(detail, result["content"])

    def test_refusal_is_text_but_missing_call_id_rejects_the_batch(self):
        refusal = dict(MESSAGE, content=[{"type": "refusal", "refusal": "No."}])
        self.http.side_effect = [
            stream({"type": "response.completed", "response": reply(refusal)}),
            raw(reply(CALL, dict(CALL, id="fc_2", call_id=""))),
        ]
        tokens = []
        result = providers.stream_openai(self.config, MESSAGES, on_token=tokens.append)
        self.assertEqual(result["content"], "No.")
        self.assertEqual(tokens, ["No."])
        result = providers.raw_openai(self.config, MESSAGES)
        self.assertTrue(result["_error"])
        self.assertIsNone(result["tool_calls"])

    def test_cancel_closes_stream_and_propagates(self):
        self.http.return_value = stream(
            {"type": "response.output_text.delta", "delta": "Checking"},
            {"type": "response.completed", "response": reply(CALL)},
        )

        def cancel(_):
            raise AgentsCancelled()

        with self.assertRaises(AgentsCancelled):
            providers.stream_openai(self.config, MESSAGES, on_token=cancel)
        self.assertTrue(self.http.return_value.closed)
        self.http.assert_called_once()

    def test_auth_rejection_and_local_only(self):
        result = providers.raw_openai(dict(self.config, local_only="true"), MESSAGES)
        self.assertTrue(result["_error"])
        self.assertIn("local_only", result["content"])
        self.http.assert_not_called()
        self.http.side_effect = urllib.error.HTTPError(
            "https://api.openai.com/v1/responses", 401, "Unauthorized", {},
            raw({"error": {"message": "expired"}}))
        result = providers.stream_openai(self.config, MESSAGES)
        self.assertTrue(result["_error"])
        self.assertIn("conch keys set TEST_CONCH_KEY", result["content"])

    def test_ask_only_accepts_forced_native_command(self):
        self.http.side_effect = [raw(reply(REASONING, CALL)), raw(reply(MESSAGE))]
        config = dict(self.config, chat_model="gpt-4o")
        self.assertEqual(llm.call_openai(config, MESSAGES), "git status")
        body = self.body()
        self.assertEqual(body["tool_choice"], {"type": "function", "name": "shell_command"})
        self.assertFalse(body["parallel_tool_calls"])
        self.assertEqual(body["tools"][0]["name"], "shell_command")
        self.assertEqual(llm.call_openai(config, MESSAGES), "")

    def test_evaluation_limit_and_observed_metadata_on_incomplete_output(self):
        policy = EvaluationPolicy("openai", MODEL, output_tokens=71)
        config = policy.configure(self.config, "openai")
        self.http.return_value = raw(reply(
            CALL, status="incomplete", incomplete_details={"reason": "max_output_tokens"},
            model="observed", usage={"output_tokens": 71},
        ))
        policy.begin_call(config, "openai")
        result = providers.raw_openai(config, MESSAGES)
        policy.observe(result)
        self.assertEqual(self.body()["max_output_tokens"], 71)
        self.assertTrue(result["_error"])
        self.assertIsNone(result["tool_calls"])
        self.assertEqual(policy.snapshot()["observed_models"], ["observed"])
        self.assertEqual(policy.snapshot()["usage"], {"input_tokens": None, "output_tokens": 71,
                                                      "complete": False})
