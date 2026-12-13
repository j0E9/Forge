import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import providers
from providers import AgentError, BadToolCallError, OllamaProvider


def stream_response(*chunks):
    data = b"".join(
        (json.dumps(chunk) + "\n").encode("utf-8")
        for chunk in chunks
    )
    return io.BytesIO(data)


class OllamaStreamingTests(unittest.TestCase):
    def setUp(self):
        self.provider = OllamaProvider({
            "ollama_url": "http://127.0.0.1:11434",
            "num_ctx": 12288,
            "max_tokens": 4096,
        })

    def chat(self):
        return self.provider.chat(
            "test-model",
            [{"role": "user", "content": "Run the test"}],
            [],
        )

    def test_tool_call_only_response_with_empty_text(self):
        chunk = {
            "message": {
                "content": "",
                "tool_calls": [{
                    "id": "call_1",
                    "function": {
                        "name": "read_file",
                        "arguments": {"path": "README.md"},
                    },
                }],
            },
            "done": True,
        }

        with patch.object(providers, "urlopen", return_value=stream_response(chunk)):
            result = self.chat()

        self.assertEqual(result["content"], "")
        self.assertEqual(len(result["tool_calls"]), 1)
        self.assertEqual(result["tool_calls"][0]["id"], "call_1")
        self.assertEqual(
            result["tool_calls"][0]["function"]["name"], "read_file"
        )
        self.assertEqual(
            result["tool_calls"][0]["function"]["arguments"],
            {"path": "README.md"},
        )

    def test_tool_arguments_split_across_stream_chunks(self):
        first = {
            "message": {
                "tool_calls": [{
                    "id": "call_2",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path":',
                    },
                }],
            },
            "done": False,
        }
        second = {
            "message": {
                "tool_calls": [{
                    "id": "call_2",
                    "function": {
                        "name": "read_file",
                        "arguments": '"README.md"}',
                    },
                }],
            },
            "done": True,
        }

        with patch.object(
            providers, "urlopen", return_value=stream_response(first, second)
        ):
            result = self.chat()

        self.assertEqual(len(result["tool_calls"]), 1)
        self.assertEqual(
            result["tool_calls"][0]["function"]["arguments"],
            {"path": "README.md"},
        )

    def test_multiple_tool_calls_in_one_stream_chunk(self):
        chunk = {
            "message": {
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_3",
                        "function": {
                            "name": "read_file",
                            "arguments": {"path": "README.md"},
                        },
                    },
                    {
                        "id": "call_4",
                        "function": {
                            "name": "search_files",
                            "arguments": {"pattern": "TODO"},
                        },
                    },
                ],
            },
            "done": True,
        }

        with patch.object(providers, "urlopen", return_value=stream_response(chunk)):
            result = self.chat()

        self.assertEqual(len(result["tool_calls"]), 2)
        self.assertEqual(
            [call["function"]["name"] for call in result["tool_calls"]],
            ["read_file", "search_files"],
        )

    def test_empty_stream_is_retried(self):
        good = {"message": {"role": "assistant", "content": "Recovered"}, "done": True}
        with (
            patch.object(providers, "urlopen",
                         side_effect=[io.BytesIO(b""), stream_response(good)]) as opener,
            patch.object(providers.time, "sleep"),
        ):
            result = self.chat()
        self.assertEqual(result["content"], "Recovered")
        self.assertEqual(opener.call_count, 2)

    def test_stream_dropped_twice_raises_instead_of_returning_partial_text(self):
        partial = {"message": {"role": "assistant", "content": "half an ans"}}  # no done chunk
        with (
            patch.object(providers, "urlopen",
                         side_effect=[stream_response(partial), stream_response(partial)]),
            patch.object(providers.time, "sleep"),
        ):
            with self.assertRaises(AgentError):
                self.chat()

    def test_two_tool_calls_in_separate_chunks_stay_separate(self):
        # Real Ollama output: one COMPLETE call per chunk, index inside `function`.
        first = {"message": {"tool_calls": [{"function": {
            "index": 0, "name": "write_file", "arguments": {"path": "a.py", "content": "print(1)"}}}]}}
        second = {"message": {"tool_calls": [{"function": {
            "index": 1, "name": "run_command", "arguments": {"command": "python a.py"}}}]}}
        done = {"message": {"content": ""}, "done": True}
        with patch.object(providers, "urlopen", return_value=stream_response(first, second, done)):
            result = self.chat()
        self.assertEqual([c["function"]["name"] for c in result["tool_calls"]], ["write_file", "run_command"])
        self.assertEqual(result["tool_calls"][1]["function"]["arguments"], {"command": "python a.py"})

    def test_thinking_only_reply_is_retried_with_thinking_off(self):
        only_thinking = {"message": {"thinking": "hmm...", "content": ""}, "done": True, "done_reason": "stop"}
        answer = {"message": {"content": "Here is the answer"}, "done": True, "done_reason": "stop"}
        bodies = []

        def opener(req, timeout=None):
            bodies.append(json.loads(req.data))
            return stream_response(only_thinking) if len(bodies) == 1 else stream_response(answer)
        with patch.object(providers, "urlopen", side_effect=opener):
            result = self.chat()
        self.assertEqual(result["content"], "Here is the answer")
        self.assertNotIn("think", bodies[0])
        self.assertIs(bodies[1]["think"], False)

    def test_thinking_is_returned_separately(self):
        chunk = {"message": {"thinking": "let me think", "content": ""}, "done": True, "done_reason": "length"}
        # Fresh stream per call: the provider retries a thinking-only reply once with thinking off.
        with patch.object(providers, "urlopen", side_effect=lambda *a, **k: stream_response(chunk)):
            result = self.chat()
        self.assertEqual(result["content"], "")
        self.assertEqual(result["thinking"], "let me think")
        self.assertEqual(result["done_reason"], "length")

    def test_malformed_fragmented_tool_arguments_raise_agent_error(self):
        chunk = {
            "message": {
                "tool_calls": [{
                    "id": "call_5",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path": invalid}',
                    },
                }],
            },
            "done": True,
        }

        with patch.object(providers, "urlopen", return_value=stream_response(chunk)):
            with self.assertRaises(AgentError):
                self.chat()


if __name__ == "__main__":
    unittest.main()


class BadToolCallTests(unittest.TestCase):
    def test_http_500_tool_parse_error_is_a_retryable_error(self):
        import urllib.error
        body = b'{"error":"error parsing tool call: raw=\'{}\', err=invalid character in string escape code"}'
        err = urllib.error.HTTPError("http://x", 500, "err", {}, io.BytesIO(body))
        provider = OllamaProvider({"ollama_url": "http://127.0.0.1:11434", "num_ctx": 8192, "max_tokens": 512})
        with patch("providers.urlopen", side_effect=err):
            with self.assertRaises(BadToolCallError):
                provider.chat("m", [{"role": "user", "content": "x"}], [])

    def test_other_http_500_stays_a_plain_error(self):
        import urllib.error
        err = urllib.error.HTTPError("http://x", 500, "err", {}, io.BytesIO(b'{"error":"out of memory"}'))
        provider = OllamaProvider({"ollama_url": "http://127.0.0.1:11434", "num_ctx": 8192, "max_tokens": 512})
        with patch("providers.urlopen", side_effect=err):
            with self.assertRaises(AgentError) as ctx:
                provider.chat("m", [{"role": "user", "content": "x"}], [])
        self.assertNotIsInstance(ctx.exception, BadToolCallError)


class InStreamToolCallErrorTests(unittest.TestCase):
    """Ollama can report the parse failure as an error line inside a stream that already started."""

    def stream(self, *lines):
        body = b"\n".join(json.dumps(line).encode() for line in lines) + b"\n"
        response = MagicMock()
        response.__enter__.return_value = io.BytesIO(body)
        response.__exit__.return_value = False
        return response

    def provider(self):
        return OllamaProvider({"ollama_url": "http://127.0.0.1:11434", "num_ctx": 8192, "max_tokens": 512})

    def test_truncated_call_error_line_is_retryable_and_marked_truncated(self):
        error = {"error": "error parsing tool call: raw='{\"path\":\".\",\"depth\":', "
                          "err=unexpected end of JSON input"}
        with patch("providers.urlopen", return_value=self.stream(
                {"message": {"role": "assistant", "content": ""}}, error)):
            with self.assertRaises(BadToolCallError) as ctx:
                self.provider().chat("m", [{"role": "user", "content": "x"}], [])
        self.assertTrue(ctx.exception.truncated)

    def test_escape_error_line_is_retryable_but_not_truncated(self):
        error = {"error": "error parsing tool call: raw='{}', err=invalid character in string escape code"}
        with patch("providers.urlopen", return_value=self.stream(error)):
            with self.assertRaises(BadToolCallError) as ctx:
                self.provider().chat("m", [{"role": "user", "content": "x"}], [])
        self.assertFalse(ctx.exception.truncated)

    def test_other_error_lines_stay_plain(self):
        with patch("providers.urlopen", return_value=self.stream({"error": "model runner stopped"})):
            with self.assertRaises(AgentError) as ctx:
                self.provider().chat("m", [{"role": "user", "content": "x"}], [])
        self.assertNotIsInstance(ctx.exception, BadToolCallError)


class AnthropicWireTests(unittest.TestCase):
    def call(self, messages, response):
        sent = {}

        def fake(url, payload=None, headers=None, timeout=180, method=None):
            sent.update(payload)
            return json.dumps(response)
        p = providers.AnthropicProvider({"anthropic_api_key": "k"})
        with patch.object(providers, "_http_json", side_effect=fake):
            out = p.chat("claude-opus-5-5", messages, [])
        return sent, out

    def test_no_temperature_and_room_for_thinking(self):
        sent, _ = self.call([{"role": "user", "content": "hi"}],
                            {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"})
        self.assertNotIn("temperature", sent)
        self.assertGreaterEqual(sent["max_tokens"], 16000)

    def test_never_sends_empty_text_blocks(self):
        msgs = [{"role": "user", "content": "do it"},
                {"role": "assistant", "content": "", "tool_calls": []},
                {"role": "user", "content": ""}]
        sent, _ = self.call(msgs, {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"})
        for m in sent["messages"]:
            for b in m["content"]:
                if b.get("type") == "text":
                    self.assertTrue(b["text"].strip(), m)

    def test_thinking_blocks_replayed_unchanged(self):
        raw = [{"type": "thinking", "thinking": "", "signature": "sig"},
               {"type": "tool_use", "id": "toolu_1", "name": "list_files", "input": {}}]
        _, first = self.call([{"role": "user", "content": "x"}], {"content": raw, "stop_reason": "tool_use"})
        history = [{"role": "user", "content": "x"}, first,
                   {"role": "tool", "tool_name": "list_files", "tool_call_id": "toolu_1", "content": "a.py"}]
        sent, _ = self.call(history, {"content": [{"type": "text", "text": "done"}], "stop_reason": "end_turn"})
        self.assertEqual(sent["messages"][1]["content"], raw)

    def test_refusal_raises_clear_error(self):
        with self.assertRaises(AgentError):
            self.call([{"role": "user", "content": "x"}],
                      {"content": [], "stop_reason": "refusal", "stop_details": {"category": "cyber"}})
