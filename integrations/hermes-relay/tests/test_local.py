import json
import io
import os
import socket
import tempfile
import time
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from relay import local_hermes
from ps5lm_worker import main as worker_main
from relay.local_reviewer import (LocalReviewer, discover, _request, endpoint_host, output_budget,
                                  prompt_char_budget, MAX_CONTEXT, CONTEXT_SAFETY_TOKENS,
                                  ConnectionTimeout, ResponseTimeout, AgentDeadlineExceeded,
                                  request_timeout_seconds, agent_deadline_seconds)


def completion(content, finish="stop"):
    return {"choices": [{"finish_reason": finish,
                         "message": {"role": "assistant", "content": content}}], "usage": {}}


class LocalProviderTests(unittest.TestCase):
    good = {"verdict": "report_only", "summary": "ok", "risks": [], "proposed_operations": []}

    def setUp(self):
        host = patch.dict(os.environ, HERMES_RELAY_PS5LM_HOST="192.168.50.4")
        host.start()
        self.addCleanup(host.stop)

    def test_explicit_private_endpoint_only(self):
        self.assertEqual(endpoint_host(), "192.168.50.4")
        for value in ("", "example.com", "8.8.8.8", "127.0.0.1", "169.254.1.2", "::1"):
            with patch.dict(os.environ, HERMES_RELAY_PS5LM_HOST=value):
                with self.assertRaises(ValueError):
                    endpoint_host()

    def test_dynamic_discovery(self):
        with patch("relay.local_reviewer._request", return_value={"data": [{"id": "loaded/model-7"}]}) as req:
            self.assertEqual(discover(), "loaded/model-7")
        self.assertEqual(req.call_args.args[0], "/models")

    def test_default_output_budget_fits_context(self):
        self.assertEqual(output_budget(), 2048)
        self.assertEqual(prompt_char_budget(2048) + 2048 + CONTEXT_SAFETY_TOKENS, MAX_CONTEXT)

    def test_configurable_output_budget_is_bounded(self):
        with patch.dict(os.environ, HERMES_RELAY_LOCAL_MAX_OUTPUT_TOKENS="3072"):
            self.assertEqual(output_budget(), 3072)
        with patch.dict(os.environ, HERMES_RELAY_LOCAL_MAX_OUTPUT_TOKENS="16384"):
            with self.assertRaises(ValueError):
                output_budget()

    def test_timeout_defaults_and_bounds(self):
        self.assertEqual(request_timeout_seconds(), 300)
        self.assertEqual(agent_deadline_seconds(), 660)
        with patch.dict(os.environ, HERMES_RELAY_LOCAL_REQUEST_TIMEOUT_SECONDS="0"):
            with self.assertRaises(ValueError):
                request_timeout_seconds()

    def test_worker_preserves_bounded_timeout_overrides(self):
        def report(_task):
            self.assertEqual(request_timeout_seconds(), 70)
            self.assertEqual(agent_deadline_seconds(), 90)
            self.assertEqual(output_budget(), 96)
            return local_hermes.LocalReport('{"answer":42}', {})

        with patch.dict(os.environ, HERMES_RELAY_LOCAL_REQUEST_TIMEOUT_SECONDS="70",
                        HERMES_RELAY_LOCAL_AGENT_DEADLINE_SECONDS="90"), patch.object(
            sys, "argv", ["ps5lm_worker.py", "--smoke"]
        ), patch.object(sys, "stdout", new_callable=io.StringIO), patch.object(
            local_hermes, "report_isolated", side_effect=report
        ):
            self.assertEqual(worker_main(), 0)

    def test_timeout_phases_are_distinguished(self):
        class FakeConnection:
            def __init__(self, *args, **kwargs):
                from unittest.mock import Mock
                self.sock = Mock()
            def connect(self):
                raise socket.timeout("timed out")
            def close(self):
                pass
        with tempfile.TemporaryDirectory() as tmp, patch("relay.local_reviewer._lock_path", tmp + "/lock"), patch(
                "relay.local_reviewer.http.client.HTTPConnection", FakeConnection):
            with self.assertRaisesRegex(ConnectionTimeout, "connection timed out"):
                _request("/models", timeout=1)

        class ReadTimeoutConnection(FakeConnection):
            def connect(self):
                return None
            def request(self, *args, **kwargs):
                raise socket.timeout("timed out")
        with tempfile.TemporaryDirectory() as tmp, patch("relay.local_reviewer._lock_path", tmp + "/lock"), patch(
                "relay.local_reviewer.http.client.HTTPConnection", ReadTimeoutConnection):
            with self.assertRaisesRegex(ResponseTimeout, "response/read timed out"):
                _request("/models", timeout=1)

        with tempfile.TemporaryDirectory() as tmp, patch("relay.local_reviewer._lock_path", tmp + "/lock"):
            with self.assertRaisesRegex(AgentDeadlineExceeded, "agent deadline exceeded"):
                _request("/models", timeout=3, deadline=time.monotonic() - 1)

    def test_http_body_length_is_checked_after_stream_read(self):
        body = json.dumps({"data": [{"id": "model"}]}).encode()
        class FakeResponse:
            status = 200
            def __init__(self, expected):
                self.length = expected
                self.sent = False
            def read1(self, _size):
                if self.sent:
                    return b""
                self.sent = True
                self.length = max(0, self.length - len(body))
                return body
        class FakeConnection:
            response = None
            def __init__(self, *args, **kwargs):
                from unittest.mock import Mock
                self.sock = Mock()
            def connect(self):
                pass
            def request(self, *args, **kwargs):
                pass
            def getresponse(self):
                # http.client detaches the socket for a close-delimited response.
                self.sock = None
                return self.response
            def close(self):
                pass
        with tempfile.TemporaryDirectory() as tmp, patch("relay.local_reviewer._lock_path", tmp + "/lock"), patch(
                "relay.local_reviewer.http.client.HTTPConnection", FakeConnection):
            FakeConnection.response = FakeResponse(len(body))
            self.assertEqual(_request("/models", timeout=1), {"data": [{"id": "model"}]})
            FakeConnection.response = FakeResponse(len(body) + 3)
            with self.assertRaisesRegex(ValueError, "incomplete PS5LM HTTP response"):
                _request("/models", timeout=1)

    def test_exact_endpoint_and_no_redirect_or_proxy_path(self):
        # Fixed target and path validation are applied before any socket is opened.
        with self.assertRaises(ValueError):
            _request("http://example.invalid/chat/completions")

    def test_repair_is_bounded_and_thread_continues(self):
        reviewer = LocalReviewer("loaded-model")
        first = completion(json.dumps(self.good))
        repaired = completion(json.dumps(self.good))
        with patch("relay.local_reviewer._request", side_effect=[first, completion("{bad"), repaired]) as req:
            self.assertEqual(reviewer.review("t", "r")["verdict"], "report_only")
            followup = reviewer.review("t2", "r2", "local-loaded-model")
        self.assertEqual(followup["verdict"], "report_only")
        self.assertEqual(req.call_count, 3)
        self.assertEqual(req.call_args_list[1].args[1]["messages"][2]["role"], "assistant")
        self.assertEqual(req.call_args_list[2].args[1]["max_tokens"], 2048)

    def test_reviewer_uses_configured_budget_inside_context(self):
        with patch("relay.local_reviewer._request", return_value=completion(json.dumps(self.good))) as req:
            LocalReviewer("m").review("t" * 30000, "r" * 30000)
        body = req.call_args.args[1]
        used_chars = sum(len(message["content"]) for message in body["messages"])
        self.assertEqual(body["max_tokens"], 2048)
        self.assertLessEqual(used_chars + body["max_tokens"] + CONTEXT_SAFETY_TOKENS, MAX_CONTEXT)

    def test_invalid_correction_fails_closed(self):
        with patch("relay.local_reviewer._request", side_effect=[completion("not json"), completion("{}")]) as req:
            with self.assertRaises(ValueError):
                LocalReviewer("m").review("t", "r")
        self.assertEqual(req.call_count, 2)

    def test_duplicate_keys_fail_closed(self):
        raw = '{"verdict":"report_only","verdict":"approve_with_ops","summary":"x","risks":[],"proposed_operations":[]}'
        with patch("relay.local_reviewer._request", side_effect=[completion(raw), completion(raw)]) as req:
            with self.assertRaises(ValueError):
                LocalReviewer("m").review("t", "r")
        self.assertEqual(req.call_count, 2)

    def test_hermes_is_one_tool_free_local_completion(self):
        with patch.object(local_hermes, "_confine_network"), patch.object(local_hermes, "discover", return_value="loaded"), patch.object(
                local_hermes, "_request", return_value={"choices": [{"finish_reason": "stop", "message": {"content": "evidence"}}],
                                                         "usage": {"prompt_tokens": 674, "completion_tokens": 28}}) as req:
            report = local_hermes.run("bounded prompt")
        self.assertEqual(report, "evidence")
        self.assertEqual(report.usage, {"prompt_tokens": 674, "completion_tokens": 28})
        self.assertEqual(req.call_args.args[0], "/chat/completions")
        body = req.call_args.args[1]
        self.assertEqual(body["model"], "loaded")
        self.assertNotIn("tools", body)
        self.assertEqual(body["max_tokens"], 2048)
        used_chars = sum(len(message["content"]) for message in body["messages"])
        self.assertLessEqual(used_chars + body["max_tokens"] + CONTEXT_SAFETY_TOKENS, MAX_CONTEXT)
        self.assertFalse(body["chat_template_kwargs"]["enable_thinking"])

    def test_length_terminated_completions_are_rejected(self):
        with patch.object(local_hermes, "_confine_network"), patch.object(local_hermes, "discover", return_value="m"), patch.object(
                local_hermes, "_request", return_value={"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]}):
            with self.assertRaises(ValueError):
                local_hermes.run("task")
        with patch("relay.local_reviewer._request", return_value=completion("partial", finish="length")) as req:
            with self.assertRaises(ValueError):
                LocalReviewer("m").review("task", "report")
        self.assertEqual(req.call_count, 1)  # incomplete output is not repaired or accepted

    def test_isolated_hermes_child_uses_sanitized_environment_and_deadline(self):
        payload = {"ok": True, "report": "isolated report",
                   "usage": {"prompt_tokens": 20, "completion_tokens": 7}}
        with patch.object(local_hermes.subprocess, "run", return_value=Mock(
                returncode=0, stdout=json.dumps(payload))) as call:
            result = local_hermes.report_isolated("synthetic")
        self.assertEqual(result, "isolated report")
        self.assertEqual(result.usage, payload["usage"])
        self.assertIn("-I", call.call_args.args[0])
        self.assertEqual(call.call_args.kwargs["timeout"], 665)
        self.assertNotIn("OPENAI_API_KEY", call.call_args.kwargs["env"])


if __name__ == "__main__":
    unittest.main()
