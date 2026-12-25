"""Outage evidence across model checks, HTTP adapters and agent turns."""

import errno
import http.client
import io
import json
import socket
import ssl
import tempfile
import unittest
import urllib.error
from unittest.mock import Mock, patch

from conch import providers, runtime
from conch.bootstrap import StartupError
from conch.connectivity import is_outage
from conch.modelcheck import ensure_working_model
from conch.session import AgentSession
from tests.modelcheck_stubs import closed_port_url


def body(value):
    return io.BytesIO(json.dumps(value).encode())


def sse(*events):
    return io.BytesIO(b"".join(f"data: {json.dumps(event)}\n\n".encode() for event in events))


def status(code):
    # Even an exact match in an HTTP error body isn't a lost connection.
    return urllib.error.HTTPError("https://example.invalid", code, "failed", {},
                                  body({"error": {"message": "connection reset by peer"}}))


class TestOutageClassification(unittest.TestCase):
    def test_transport_signals(self):
        for failure in (
            OSError(errno.ENETUNREACH, "Network is unreachable"),
            urllib.error.URLError(socket.gaierror(-2, "Name or service not known")),
            urllib.error.URLError(TimeoutError("timed out")),
            ssl.SSLEOFError(), http.client.RemoteDisconnected(), http.client.IncompleteRead(b"partial"),
            "[API error: <urlopen error [Errno 61] Connection refused>]",
            "Temporary failure in name resolution", "network is down", "offline",
            {"error": "Connection reset by peer"}, {"network_error": True},
        ):
            with self.subTest(failure=failure):
                self.assertTrue(is_outage(failure))

    def test_no_outage_from_diagnostics_or_generic_errors(self):
        for failure in (
            urllib.error.URLError(ssl.SSLCertVerificationError("invalid certificate")),
            urllib.error.URLError("unknown url type"), PermissionError("policy denied"),
            StartupError("network is down"), TimeoutError("tool timed out"),
            "timeout", "HTTP 504: connection timed out", "HTTP Error 429", "try again later",
            "quota exceeded", "unknown model: offline", "invalid API key", "tool: connection refused",
            {"error": "connection refused", "network_error": False}, {"network_error": "true"},
            {"tool_protocol_error": "offline"}, None,
        ):
            with self.subTest(failure=failure):
                self.assertFalse(is_outage(failure))


class TestProviderOutages(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        providers.clear_local_model_caches()
        self.addCleanup(providers.clear_local_model_caches)
        self.config = {"provider": "openai", "model": "gpt-4o-mini", "_mission_isolated": True,
                       "api_key_env": "OUTAGE_FIXTURE_KEY"}
        for context in (patch.dict("os.environ", {"HOME": home.name, "OUTAGE_FIXTURE_KEY": "test-only"}, clear=True),
                        patch("sys.stderr", io.StringIO()), patch("conch.runtime.time.sleep")):
            context.start()
            self.addCleanup(context.stop)

    def startup_failure(self, config):
        with self.assertRaises(StartupError) as caught:
            ensure_working_model(config, interactive=False, discover=False)
        return caught.exception

    def turn(self, *, stream=False, client=None, **kwargs):
        session = AgentSession(self.config)
        self.addCleanup(session.close)
        if client is not None:
            session.attach_clients({"send": client}, bind=False)
            kwargs["tools"] = [{"type": "function", "function": {"name": "send"}}]
        return session.run_turn([{"role": "user", "content": "go"}],
                                on_token=(lambda _: None) if stream else None, **kwargs)

    def test_real_refusal_on_loopback_reaches_startup_and_turn(self):
        self.config = {"provider": "custom", "model": "local", "custom_base_url": closed_port_url(),
                       "_mission_isolated": True}
        with patch.dict("os.environ", {"no_proxy": "127.0.0.1"}):
            self.assertTrue(is_outage(self.startup_failure(self.config)))
            reply, usage = self.turn()
        self.assertEqual(reply, "")
        self.assertTrue(is_outage(usage))
        self.assertIs(usage["tools_executed"], False)

    def test_startup_and_turn_http_status_not_transport(self):
        for code in (401, 403, 404, 429, 503, 504):
            failures = (status(code) for _ in range(4))  # list, optional probe, chat, retry
            with self.subTest(code=code), patch("urllib.request.urlopen", side_effect=failures):
                self.assertFalse(is_outage(self.startup_failure(self.config)))
                reply, usage = self.turn()
                self.assertEqual(reply, "")
                self.assertFalse(is_outage(usage))

    def test_ollama_capability_outage_is_not_bad_capability_metadata(self):
        config = {"provider": "ollama", "model": "local"}
        for failure, offline in ((ConnectionResetError(), True), (io.BytesIO(b"bad json"), False)):
            providers.clear_local_model_caches()
            listing = {"models": [{"name": "local"}]}
            with patch("urllib.request.urlopen", side_effect=[body(listing), body(listing), failure]):
                self.assertEqual(is_outage(self.startup_failure(config)), offline)
                # Reuse the same negative discovery cache entry during chat.
                self.assertEqual(is_outage(providers.raw_ollama(config, [])), offline)

    def test_custom_conformance_http_body_is_not_a_network_verdict(self):
        config = {"provider": "custom", "model": "local", "custom_base_url": "http://localhost/v1"}
        listing = {"data": [{"id": "local"}]}
        for failure, offline in ((socket.timeout("timed out"), True), (status(429), False),
                                 (io.BytesIO(b"bad json"), False)):
            with patch("urllib.request.urlopen", side_effect=[body(listing), body(listing), failure]):
                self.assertEqual(is_outage(self.startup_failure(config)), offline)

    def test_retry_recovers_without_marking_turn_offline(self):
        success = body({"choices": [{"message": {"content": "done"}}]})
        with patch("urllib.request.urlopen", side_effect=[ConnectionRefusedError("Connection refused"), success]):
            reply, usage = self.turn()
        self.assertEqual(reply, "done")
        self.assertFalse(is_outage(usage))

    def test_isolated_turn_never_tries_another_provider_or_weak_model(self):
        self.config.update(weak_model="claude-sonnet-5", weak_provider="anthropic")
        loss = urllib.error.URLError(ConnectionResetError("Connection reset by peer: private details"))
        with patch("urllib.request.urlopen", side_effect=loss) as request, \
                patch.object(providers, "get_fallback_chain") as fallback:
            self.assertIsNone(runtime.weak_model_config(self.config))
            self.assertTrue(is_outage(self.startup_failure(self.config)))
            _, usage = self.turn()
        self.assertTrue(is_outage(usage))
        self.assertNotIn("private details", str(usage))
        self.assertEqual(request.call_count, 3)  # startup, turn, normal single retry
        fallback.assert_not_called()

    def test_no_action_or_extra_request_after_mission_budget_exhaustion(self):
        self.config["turn_token_budget"] = 20
        client = Mock()
        response = body({"usage": {"prompt_tokens": 20, "completion_tokens": 7},
                         "choices": [{"message": {"tool_calls": [{
                             "id": "call", "type": "function",
                             "function": {"name": "send", "arguments": "{}"},
                         }]}}]})
        with patch("urllib.request.urlopen", return_value=response) as request:
            _, usage = self.turn(client=client)
        self.assertIn("budget exhausted", usage["error"])
        client.call_tool.assert_not_called()
        self.assertEqual(request.call_count, 1)

    def test_dispatch_before_loss_survives_failed_tool_and_budget_summary(self):
        for rounds in (1, 3):
            with self.subTest(rounds=rounds):
                client = Mock()
                client.call_tool.side_effect = TimeoutError("tool timed out")
                response = body({"usage": {"prompt_tokens": 20, "completion_tokens": 7},
                                 "choices": [{"message": {"tool_calls": [{
                                     "id": "call", "type": "function",
                                     "function": {"name": "send", "arguments": "{}"},
                                 }]}}]})
                with patch("urllib.request.urlopen", side_effect=[response, http.client.IncompleteRead(b"text")]):
                    _, usage = self.turn(client=client, max_tool_rounds=rounds)
                client.call_tool.assert_called_once()
                self.assertTrue(is_outage(usage))
                self.assertIs(usage["tools_executed"], True)
                self.assertEqual(usage["input_tokens"], 20)

    def test_lost_stream_does_not_dispatch_even_complete_looking_arguments(self):
        client = Mock()
        chunk = {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call", "function": {
            "name": "send", "arguments": "{}"}}]}}]}
        with patch("urllib.request.urlopen", return_value=sse(chunk)):
            reply, usage = self.turn(stream=True, client=client)
        client.call_tool.assert_not_called()
        self.assertEqual(reply, "")
        self.assertTrue(is_outage(usage))
        self.assertIs(usage["tools_executed"], False)

    def test_unoffered_tool_is_not_dispatched_before_loss(self):
        client = Mock()
        response = body({"choices": [{"message": {"tool_calls": [{
            "id": "call", "type": "function", "function": {"name": "other", "arguments": "{}"},
        }]}}]})
        with patch("urllib.request.urlopen", side_effect=[response, ConnectionResetError()]):
            _, usage = self.turn(client=client)
        client.call_tool.assert_not_called()
        self.assertTrue(is_outage(usage))
        self.assertIs(usage["tools_executed"], False)

    def test_short_content_length_interrupts_even_the_first_json_line(self):
        socket_stream = Mock()
        socket_stream.makefile.return_value = io.BytesIO(
            b'HTTP/1.1 200 OK\r\nContent-Length: 300\r\n\r\ndata: {"choices": [{"delta":'
        )
        response = http.client.HTTPResponse(socket_stream)
        response.begin()
        with patch("urllib.request.urlopen", return_value=response):
            reply, usage = self.turn(stream=True)
        self.assertEqual(reply, "")
        self.assertTrue(is_outage(usage))

    def test_data_followed_by_socket_reset_does_not_commit_partial_reply(self):
        class Interrupted(io.BytesIO):
            def __iter__(self):
                yield b'data: {"choices":[{"delta":{"content":"part"}}]}\n'
                raise ConnectionResetError()

        with patch("urllib.request.urlopen", return_value=Interrupted()):
            reply, usage = self.turn(stream=True)
        self.assertEqual(reply, "")
        self.assertTrue(is_outage(usage))

    def test_other_protocols_require_terminal_event(self):
        cases = (
            ("openai", "gpt-6.3-astra", sse({"type": "response.output_text.delta", "delta": "part"})),
            ("anthropic", "claude-sonnet-5", sse({"type": "message_start", "message": {"usage": {"input_tokens": 9}}})),
            ("ollama", "local", body({"message": {"content": "part"}, "done": False})),
        )
        for provider, model, stream in cases:
            with self.subTest(provider=provider), patch("urllib.request.urlopen", return_value=stream), \
                    patch.object(providers, "validate_ollama_model", return_value=(True, "")):
                result = providers.STREAM_FNS[provider](dict(self.config, provider=provider, model=model), [])
                self.assertTrue(is_outage(result))
                self.assertIsNone(result["tool_calls"])
                if provider == "anthropic":
                    self.assertEqual(result["_usage"]["input_tokens"], 9)

    def test_malformed_stream_and_embedded_errors_are_not_transport(self):
        for data in (b"not SSE", b"data: bad json\n", b'data: {"error":{"message":"offline"}}\n'):
            with self.subTest(data=data), patch("urllib.request.urlopen", return_value=io.BytesIO(data)):
                reply, usage = self.turn(stream=True)
                self.assertEqual(reply, "")
                self.assertIn("error", usage)
                self.assertFalse(is_outage(usage))
