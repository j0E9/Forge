import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import app
from providers import AgentError, BadToolCallError


class FlakyProvider:
    def __init__(self, failures):
        self.failures = failures
        self.calls = 0
        self.seen_hint = False

    def chat(self, model, messages, tools):
        self.calls += 1
        if messages[-1]["role"] == "user" and "malformed" in messages[-1]["content"]:
            self.seen_hint = True
        if self.calls <= self.failures:
            raise BadToolCallError("HTTP 500 from Ollama: error parsing tool call: invalid escape")
        return {"role": "assistant", "content": "done", "tool_calls": []}


class TruncatedProvider:
    """Stops mid-call `failures` times, recording the last message of every request."""

    def __init__(self, failures):
        self.failures = failures
        self.calls = 0
        self.last_messages = []

    def chat(self, model, messages, tools):
        self.calls += 1
        self.last_messages.append(dict(messages[-1]))
        if self.calls <= self.failures:
            raise BadToolCallError("Ollama error: error parsing tool call: raw='{\"path\":\".\",\"depth\":', "
                                   "err=unexpected end of JSON input")
        return {"role": "assistant", "content": "done", "tool_calls": []}


class BadToolCallRetryTests(unittest.TestCase):
    def worker(self, provider, events):
        return app.AgentWorker(provider, "m", "task", Path(tempfile.mkdtemp()), events.append,
                               threading.Event(), lambda: False)

    def test_retries_with_a_hint_then_succeeds(self):
        provider, events = FlakyProvider(failures=2), []
        message = self.worker(provider, events)._chat([{"role": "user", "content": "go"}], [])
        self.assertEqual(message["content"], "done")
        self.assertEqual(provider.calls, 3)
        self.assertTrue(provider.seen_hint)

    def test_gives_up_with_a_clear_error_after_three_bad_calls(self):
        provider, events = FlakyProvider(failures=99), []
        with self.assertRaises(AgentError) as ctx:
            self.worker(provider, events)._chat([{"role": "user", "content": "go"}], [])
        self.assertEqual(provider.calls, 3)
        self.assertIn("invalid tool call three times", str(ctx.exception))

    def test_truncated_call_is_resent_silently_the_first_time(self):
        provider, events = TruncatedProvider(failures=1), []
        message = self.worker(provider, events)._chat([{"role": "user", "content": "go"}], [])
        self.assertEqual(message["content"], "done")
        self.assertEqual(provider.calls, 2)
        # No extra prompt text was added for the retry: the same request went out again.
        self.assertEqual(provider.last_messages[1], {"role": "user", "content": "go"})

    def test_truncated_call_gets_a_hint_on_the_second_failure(self):
        provider, events = TruncatedProvider(failures=2), []
        message = self.worker(provider, events)._chat([{"role": "user", "content": "go"}], [])
        self.assertEqual(message["content"], "done")
        self.assertIn("cut off", provider.last_messages[2]["content"])
        self.assertNotIn("escape", provider.last_messages[2]["content"])


if __name__ == "__main__":
    unittest.main()
