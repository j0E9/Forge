import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import app


def schemas():
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": "Test tool",
                "parameters": {"type": "object", "properties": {}},
            },
        }
        for name in ("tool_a", "tool_b")
    ]


class FakeRegistry:
    def __init__(self, cancel):
        self.cancel = cancel
        self.web = SimpleNamespace(check_url=lambda url: "OK")
        self.calls = []

    def schemas(self):
        return schemas()

    def call(self, name, args):
        self.calls.append(name)
        self.cancel.set()
        return "Completed " + name


class FakeSupervisor:
    def __init__(self, *args):
        pass

    def observe(self, *args):
        pass


class MultiToolProvider:
    def chat(self, model, messages, tools):
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_a", "type": "function",
                 "function": {"name": "tool_a", "arguments": {}}},
                {"id": "call_b", "type": "function",
                 "function": {"name": "tool_b", "arguments": {}}},
            ],
        }


class CancelDuringChatProvider:
    def __init__(self, cancel):
        self.cancel = cancel

    def chat(self, model, messages, tools):
        self.cancel.set()
        return {"role": "assistant", "content": "Interrupted", "tool_calls": []}


class AgentResumeTests(unittest.TestCase):
    def run_worker(self, provider, cancel, registry):
        with tempfile.TemporaryDirectory() as tmp:
            events = []
            worker = app.AgentWorker(
                provider, "test-model", "Test task", Path(tmp),
                events.append, cancel, lambda: False, max_steps=20,
            )
            with (
                patch.object(app, "ToolRegistry", return_value=registry),
                patch.object(app, "Supervisor", FakeSupervisor),
                patch.object(app.support, "select_tools", return_value=schemas()),
            ):
                worker.run()
            return events

    def test_cancel_during_multiple_tool_calls_saves_valid_state(self):
        cancel = threading.Event()
        registry = FakeRegistry(cancel)
        events = self.run_worker(MultiToolProvider(), cancel, registry)

        checkpoints = [e for e in events if e.get("type") == "checkpoint"]
        finals = [e for e in events if e.get("type") == "final"]

        self.assertTrue(checkpoints)
        self.assertTrue(finals[-1].get("resumable"))
        self.assertEqual(registry.calls, ["tool_a"])

        state = checkpoints[-1]["state"]
        self.assertEqual(state["completed_steps"], 1)

        assistant = next(
            m for m in state["messages"]
            if m.get("role") == "assistant" and m.get("tool_calls")
        )
        self.assertEqual(len(assistant["tool_calls"]), 2)

        results = {
            m.get("tool_call_id"): m.get("content")
            for m in state["messages"] if m.get("role") == "tool"
        }
        self.assertEqual(set(results), {"call_a", "call_b"})
        self.assertIn("Completed tool_a", results["call_a"])
        self.assertIn("Cancelled before execution", results["call_b"])

        self.assertFalse(any(
            e.get("type") == "checkpoint"
            and e["state"]["completed_steps"] == 20
            for e in events
        ))

    def test_cancel_during_model_call_keeps_initial_checkpoint(self):
        cancel = threading.Event()
        registry = FakeRegistry(cancel)
        events = self.run_worker(CancelDuringChatProvider(cancel), cancel, registry)

        checkpoints = [e for e in events if e.get("type") == "checkpoint"]
        finals = [e for e in events if e.get("type") == "final"]

        self.assertTrue(checkpoints)
        self.assertTrue(finals[-1].get("resumable"))
        self.assertEqual(checkpoints[-1]["state"]["completed_steps"], 0)
        self.assertEqual(registry.calls, [])


if __name__ == "__main__":
    unittest.main()
class ConversationPersistenceTests(unittest.TestCase):
    def test_paused_checkpoint_survives_save_and_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Path(tmp) / "conversations.json"
            checkpoint = {
                "messages": [{"role": "user", "content": "Build my app"}],
                "tool_names": ["list_files", "write_file"],
                "executed_tools": ["list_files"],
                "repeat_counts": {},
                "nudges": 0,
                "reviews": 0,
                "completed_steps": 12,
            }
            conversation = {
                "id": "test-conversation",
                "title": "Paused app build",
                "entries": [],
                "history": [],
                "resume_state": checkpoint,
                "resume_task": "Build my app",
                "resume_workspace": "/tmp/test-workspace",
                "resume_model": "test-model",
                "resume_provider": "ollama",
            }
            writer = app.App.__new__(app.App)
            writer.conversations = [conversation]
            with patch.object(app, "conversations_path", return_value=storage):
                writer._save_conversations()
                reader = app.App.__new__(app.App)
                loaded = reader._load_conversations()

            self.assertEqual(len(loaded), 1)
            restored = loaded[0]
            self.assertEqual(restored["resume_state"], checkpoint)
            self.assertEqual(restored["resume_task"], "Build my app")
            self.assertEqual(restored["resume_workspace"], "/tmp/test-workspace")
            self.assertEqual(restored["resume_model"], "test-model")
            self.assertEqual(restored["resume_provider"], "ollama")
            self.assertFalse(storage.with_name(storage.name + ".tmp").exists())


class ResumeExecutionProvider:
    def __init__(self):
        self.received_messages = None

    def chat(self, model, messages, tools):
        self.received_messages = list(messages)
        return {
            "role": "assistant",
            "content": "Resumed successfully",
            "tool_calls": [],
        }


class ResumeExecutionSupervisor(FakeSupervisor):
    def review(self, task, final_text, executed_tools):
        return True, [], []


class ResumeExecutionTests(unittest.TestCase):
    def test_resume_starts_at_saved_step_and_restores_messages(self):
        cancel = threading.Event()
        provider = ResumeExecutionProvider()
        registry = FakeRegistry(cancel)

        saved_messages = [
            {"role": "system", "content": "Saved system prompt"},
            {"role": "user", "content": "Build my app"},
        ]

        checkpoint = {
            "messages": saved_messages,
            "tool_names": ["tool_a"],
            "executed_tools": ["tool_a"],
            "repeat_counts": {},
            "nudges": 0,
            "reviews": 0,
            "completed_steps": 12,
        }

        with tempfile.TemporaryDirectory() as tmp:
            events = []
            worker = app.AgentWorker(
                provider,
                "test-model",
                "Build my app",
                Path(tmp),
                events.append,
                cancel,
                lambda: False,
                history=[{"role": "user", "content": "Do not append this"}],
                max_steps=2,
                resume_state=checkpoint,
            )

            with (
                patch.object(app, "ToolRegistry", return_value=registry),
                patch.object(app, "Supervisor", ResumeExecutionSupervisor),
                patch.object(app.support, "select_tools", return_value=schemas()),
            ):
                worker.run()

        self.assertEqual(provider.received_messages, saved_messages)
        self.assertTrue(any(
            e.get("text") == "Agent step 13/14"
            for e in events
        ))
        self.assertFalse(any(
            e.get("text") == "Agent step 1/2"
            for e in events
        ))
        self.assertTrue(any(
            e.get("type") == "final"
            and e.get("text") == "Resumed successfully"
            for e in events
        ))


class ReviewExhaustionProvider:
    def __init__(self):
        self.calls = 0

    def chat(self, model, messages, tools):
        self.calls += 1
        return {
            "role": "assistant",
            "content": "The task is complete.",
            "tool_calls": [],
        }


class AlwaysFailingReviewSupervisor(FakeSupervisor):
    def __init__(self, *args):
        self.review_calls = 0

    def review(self, task, final_text, executed_tools):
        self.review_calls += 1
        return False, [], ["Requested outcome could not be verified"]


class SupervisorReviewExhaustionTests(unittest.TestCase):
    def test_exhausted_reviews_emit_error_instead_of_successful_final(self):
        cancel = threading.Event()
        provider = ReviewExhaustionProvider()
        registry = FakeRegistry(cancel)
        supervisor_instances = []

        def make_supervisor(*args):
            supervisor = AlwaysFailingReviewSupervisor(*args)
            supervisor_instances.append(supervisor)
            return supervisor

        with tempfile.TemporaryDirectory() as tmp:
            events = []
            worker = app.AgentWorker(
                provider,
                "test-model",
                "Complete and verify the task",
                Path(tmp),
                events.append,
                cancel,
                lambda: False,
                max_steps=10,
            )

            with (
                patch.object(app, "ToolRegistry", return_value=registry),
                patch.object(app, "Supervisor", side_effect=make_supervisor),
                patch.object(app.support, "select_tools", return_value=schemas()),
            ):
                worker.run()

        errors = [event for event in events if event.get("type") == "error"]
        finals = [event for event in events if event.get("type") == "final"]

        self.assertEqual(provider.calls, 3)
        self.assertEqual(len(supervisor_instances), 1)
        self.assertEqual(supervisor_instances[0].review_calls, 3)
        self.assertEqual(len(errors), 1)
        self.assertEqual(finals, [])
        self.assertIn("2 correction attempts", errors[0]["text"])
        self.assertIn(
            "Requested outcome could not be verified",
            errors[0]["text"],
        )


class CoordinatorToolSelectionTests(unittest.TestCase):
    def _selected_context(self, include_history):
        cancel = threading.Event()
        provider = CancelDuringChatProvider(cancel)
        registry = FakeRegistry(cancel)
        task = "Investigate pagination in the jobs list"
        history = [
            {
                "role": "user",
                "content": "Perform a security audit and inspect GitHub repositories",
            }
        ]

        with tempfile.TemporaryDirectory() as tmp:
            worker = app.AgentWorker(
                provider,
                "test-model",
                task,
                Path(tmp),
                lambda event: None,
                cancel,
                lambda: False,
                history=history,
                include_history_in_tool_selection=include_history,
            )

            with (
                patch.object(app, "ToolRegistry", return_value=registry),
                patch.object(app, "Supervisor", FakeSupervisor),
                patch.object(
                    app.support, "select_tools", return_value=schemas()
                ) as selector,
            ):
                worker.run()

        return selector.call_args.args[1], task, history[0]["content"]

    def test_coordinator_child_excludes_unrelated_history_from_tool_selection(self):
        selected, task, previous_request = self._selected_context(False)
        self.assertEqual(selected, task)
        self.assertNotIn(previous_request, selected)

    def test_normal_worker_keeps_history_based_tool_selection(self):
        selected, task, previous_request = self._selected_context(True)
        self.assertIn(task, selected)
        self.assertIn(previous_request, selected)


class DependencyPromptTests(unittest.TestCase):

    def test_dependency_prompt_includes_exact_result_and_path_guidance(self):
        prompt = app._dependency_results_prompt([{
            "id": "task_1",
            "title": "Locate README",
            "result": "README path: /Users/joe/Forge/README.md",
        }])

        self.assertIn("/Users/joe/Forge/README.md", prompt)
        self.assertIn("Locate README", prompt)
        self.assertIn("Do not treat task IDs as filesystem paths", prompt)

    def test_empty_dependency_results_add_no_prompt_context(self):
        self.assertEqual(app._dependency_results_prompt([]), "")

    def test_dependency_prompt_is_bounded(self):
        prompt = app._dependency_results_prompt([{
            "id": "task_1",
            "title": "Large result",
            "result": "X" * 12000,
        }])

        self.assertLess(len(prompt), 8500)
        self.assertIn("Do not treat task IDs as filesystem paths", prompt)


class ToolHistoryResultTests(unittest.TestCase):

    def test_read_file_result_under_8000_characters_is_preserved(self):
        result = "README content " * 400
        self.assertLess(len(result), 8000)
        self.assertEqual(app._tool_history_content("read_file", result), result)

    def test_oversized_read_file_result_is_clipped(self):
        result = "A" * 9000
        clipped = app._tool_history_content("read_file", result)
        self.assertIn("[1000 chars omitted]", clipped)
        self.assertTrue(clipped.startswith("A"))
        self.assertTrue(clipped.endswith("A"))

    def test_other_tool_results_keep_existing_3500_limit(self):
        result = "B" * 5000
        clipped = app._tool_history_content("search_files", result)
        self.assertIn("[1500 chars omitted]", clipped)
        self.assertTrue(clipped.startswith("B"))
        self.assertTrue(clipped.endswith("B"))
