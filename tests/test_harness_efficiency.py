import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import agent_support as s
import app
from providers import OllamaProvider, model_size_billions
from task_planner import should_plan, create_plan_or_direct


class CompactionTests(unittest.TestCase):
    def test_nothing_is_clipped_while_the_context_has_room(self):
        msgs = [{"role": "system", "content": "sys"}] + [{"role": "tool", "content": "y" * 4000} for _ in range(10)]
        s.compact_messages(msgs, keep_recent=2, budget_tokens=24000)
        self.assertTrue(all(len(m["content"]) == 4000 for m in msgs[1:]))

    def test_oldest_results_go_first_when_full(self):
        msgs = [{"role": "system", "content": "sys"}] + [{"role": "tool", "content": "y" * 4000} for _ in range(10)]
        s.compact_messages(msgs, keep_recent=2, budget_tokens=6000)
        sizes = [len(m["content"]) for m in msgs[1:]]
        self.assertLess(sizes[0], 700)
        self.assertEqual(sizes[-1], 4000)


class ContextOverflowTests(unittest.TestCase):
    def test_the_task_message_is_never_clipped_and_scale_makes_clipping_earlier(self):
        task = {"role": "user", "content": "T" * 3000, "_pin": True}
        msgs = [{"role": "system", "content": "sys"}, task] + [{"role": "tool", "content": "y" * 4000} for _ in range(8)]
        s.compact_messages(msgs, keep_recent=2, budget_tokens=2500)
        self.assertEqual(len(task["content"]), 3000)
        roomy = [{"role": "system", "content": "sys"}] + [{"role": "tool", "content": "y" * 4000} for _ in range(5)]
        tight = [dict(m) for m in roomy]
        s.compact_messages(roomy, keep_recent=1, budget_tokens=6000, scale=1.0)
        s.compact_messages(tight, keep_recent=1, budget_tokens=6000, scale=2.0)
        self.assertLess(sum(len(m["content"]) for m in tight), sum(len(m["content"]) for m in roomy))

    def test_private_keys_never_reach_ollama(self):
        wire = OllamaProvider._to_wire([{"role": "user", "content": "hi", "_pin": True}])
        self.assertEqual(wire, [{"role": "user", "content": "hi"}])


class ToolNameTests(unittest.TestCase):
    known = {"tree", "read_file", "list_files", "search_files", "write_file", "run_command", "edit_file", "make_dir"}

    def test_common_wrong_names_map_to_real_tools(self):
        for wrong, right in (("print_tree", "tree"), ("open_file", "read_file"), ("Read-File", "read_file"),
                             ("bash", "run_command"), ("grep", "search_files"), ("read_fil", "read_file")):
            self.assertEqual(s.resolve_tool_name(wrong, self.known), right, wrong)

    def test_unclear_names_are_not_guessed(self):
        self.assertIsNone(s.resolve_tool_name("deploy_to_mars", self.known))
        self.assertIn("Core tools", s.unknown_tool_message("deploy_to_mars", self.known))

    def test_empty_folder_means_workspace_root(self):
        schema = {"parameters": {"properties": {"path": {}, "depth": {}}, "required": []}}
        args, err = s.normalize_args("tree", {"path": "", "depth": 2}, schema)
        self.assertEqual(args["path"], ".")
        self.assertIsNone(err)


class GroundingTests(unittest.TestCase):
    def workspace(self):
        d = Path(tempfile.mkdtemp())
        (d / "task_planner.py").write_text("def create_plan(): pass")
        return d

    def test_answer_without_reading_is_sent_back(self):
        msg = s.grounding_problem("Explain how a request becomes a plan, name each file and function",
                                  "It goes through `router.py`.", self.workspace(), set(), [])
        self.assertIn("without looking", msg)

    def test_invented_files_are_flagged_real_ones_are_not(self):
        ws = self.workspace()
        bad = s.grounding_problem("Explain how a request becomes a plan, name each file", "See `main.py` and "
                                  "`task_planner.py`.", ws, {"read_file"}, ["def create_plan"])
        self.assertIn("main.py", bad)
        self.assertNotIn("task_planner.py", bad)
        ok = s.grounding_problem("Explain how a request becomes a plan, name each file", "See `task_planner.py`.",
                                 ws, {"read_file"}, ["def create_plan"])
        self.assertEqual(ok, "")

    def test_general_questions_and_empty_workspaces_are_left_alone(self):
        self.assertEqual(s.grounding_problem("hi there", "Hello", self.workspace(), set(), []), "")
        self.assertEqual(s.grounding_problem("explain the code in this project", "No idea",
                                             Path(tempfile.mkdtemp()), set(), []), "")


class OffTaskTests(unittest.TestCase):
    def test_greeting_after_real_work_is_sent_back_but_plain_chat_is_fine(self):
        task = "find every place that decides whether a command is dangerous"
        self.assertIn("forgotten", s.off_task_problem(task, "Sure! What would you like me to work on today?", {"search_files"}))
        for greeting in ("I\u2019m ready\u2014just let me know what you\u2019d like to accomplish!",
                         "Ready to help! What would you like me to work on?", "Sure! How can I assist?"):
            self.assertIn("forgotten", s.off_task_problem(task, greeting, {"search_files"}), greeting)
        self.assertEqual(s.off_task_problem(task, "It is decided in `app.py`, line 233.", {"search_files"}), "")
        self.assertEqual(s.off_task_problem("create hello.py that prints five", "Done.", {"write_file"}), "")
        self.assertEqual(s.off_task_problem("hi", "Hello! How can I help?", set()), "")


class SearchNoiseTests(unittest.TestCase):
    def test_backup_and_lock_files_are_not_searched_or_listed(self):
        from tools.workspace import WorkspaceTools
        self.assertTrue(WorkspaceTools._is_junk("workspace.py.bak"))
        self.assertTrue(WorkspaceTools._is_junk("app.py.before_fix_v2"))
        self.assertTrue(WorkspaceTools._is_junk("package-lock.json"))
        self.assertFalse(WorkspaceTools._is_junk("workspace.py"))
        self.assertFalse(WorkspaceTools._is_junk("backup_manager.py"))


class ContextSizingTests(unittest.TestCase):
    def test_model_size_is_read_from_the_name(self):
        self.assertEqual(model_size_billions("gpt-oss:120b"), 120)
        self.assertEqual(model_size_billions("hf.co/unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF:Q4_K_M"), 30)
        self.assertEqual(model_size_billions("llama3.1:8b"), 8)
        self.assertEqual(model_size_billions("mistral:latest"), 0)

    def test_default_window_scales_with_the_model_but_explicit_values_win(self):
        auto = OllamaProvider({"num_ctx": 12288, "max_tokens": 4096})
        self.assertEqual(auto.context_for("gpt-oss:120b"), 65536)
        self.assertEqual(auto.context_for("qwen3:30b"), 24576)
        self.assertEqual(auto.context_for("qwen2.5-coder:7b"), 12288)
        self.assertEqual(auto.output_tokens_for("gpt-oss:120b"), 8192)
        self.assertEqual(auto.output_tokens_for("qwen2.5-coder:7b"), 4096)
        manual = OllamaProvider({"num_ctx": 16384, "max_tokens": 4096})
        self.assertEqual(manual.context_for("gpt-oss:120b"), 16384)
        auto.num_ctx = 8192  # garbled-output recovery shrinks it
        self.assertEqual(auto.context_for("gpt-oss:120b"), 8192)


class PlannerSkipTests(unittest.TestCase):
    def test_simple_requests_skip_the_planner(self):
        for text in ("hi", "did you build it", "what does config.py do?", "list the files here please"):
            self.assertFalse(should_plan(text), text)
        self.assertTrue(should_plan("build a todo web app with a flask backend and a sqlite database"))
        self.assertTrue(should_plan("add a dark mode toggle to the settings page"))

    def test_direct_request_makes_one_task_without_calling_the_model(self):
        class Boom:
            def chat(self, *a, **k):
                raise AssertionError("planner should not run")
        plan = create_plan_or_direct(Boom(), "m", "did you build it")
        self.assertEqual(len(plan), 1)


class RepeatedReadTests(unittest.TestCase):
    """A read repeated with nothing changed is answered from the conversation, not run again."""

    def run_agent(self, script, workspace):
        calls = {"n": 0}
        ran = []

        class Scripted:
            def chat(self, model, messages, tools):
                i = calls["n"]
                calls["n"] += 1
                if i < len(script):
                    return {"role": "assistant", "content": "", "tool_calls": [
                        {"function": {"name": script[i][0], "arguments": script[i][1]}}]}
                return {"role": "assistant", "content": "All done, nothing more to do.", "tool_calls": []}

        events = []
        worker = app.AgentWorker(Scripted(), "m", "look at a.txt", workspace, events.append,
                                 threading.Event(), lambda: False, max_steps=10, auto_approve=lambda: True)
        worker.run()
        return events

    def test_second_identical_read_is_skipped_and_a_read_after_a_write_is_not(self):
        ws = Path(tempfile.mkdtemp())
        (ws / "a.txt").write_text("hello world")
        events = self.run_agent([
            ("read_file", {"path": "a.txt"}),
            ("read_file", {"path": "a.txt"}),                      # unchanged: skipped
            ("write_file", {"path": "a.txt", "content": "changed"}),
            ("read_file", {"path": "a.txt"}),                      # changed: runs for real
        ], ws)
        results = [e["text"] for e in events if e.get("type") == "tool_result"]
        self.assertIn("hello world", results[0])
        self.assertTrue(results[1].startswith("UNCHANGED since step 1"), results[1][:80])
        self.assertIn("hello world", results[1])                  # the old result is quoted, not lost
        self.assertIn("changed", results[3])
        self.assertFalse(results[3].startswith("UNCHANGED"))


class ThinkingRetryTests(unittest.TestCase):
    def test_gpt_oss_retry_keeps_thinking_on_but_qwen_turns_it_off(self):
        import io
        from unittest.mock import patch

        def run(model):
            sent = []
            empty = {"message": {"content": "", "thinking": "hmm"}, "done": True, "done_reason": "stop"}
            def fake_stream(body):
                sent.append(json.loads(body))
                return ([], [], "hmm", True, "stop", True)
            provider = OllamaProvider({"num_ctx": 12288, "max_tokens": 4096})
            with patch.object(provider, "_stream_once", side_effect=fake_stream):
                provider.chat(model, [{"role": "user", "content": "x"}], [])
            return sent

        oss, qwen = run("gpt-oss:120b"), run("qwen3:30b")
        self.assertEqual(len(oss), 2)
        self.assertNotIn("think", oss[1])
        self.assertIs(qwen[1].get("think"), False)


class StepBudgetTests(unittest.TestCase):
    def test_last_step_asks_for_an_answer_without_tools(self):
        seen = []

        class Endless:
            def chat(self, model, messages, tools):
                seen.append((len(tools), messages[-1]["content"][:40]))
                if not tools:
                    return {"role": "assistant", "content": "Here is what I found: a.txt says hi.", "tool_calls": []}
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"function": {"name": "list_files", "arguments": {"path": "."}}}]}

        ws = Path(tempfile.mkdtemp())
        (ws / "a.txt").write_text("hi")
        events = []
        worker = app.AgentWorker(Endless(), "m", "look at a.txt and tell me what it says", ws, events.append,
                                 threading.Event(), lambda: False, max_steps=7, auto_approve=lambda: True)
        worker.run()
        self.assertEqual(seen[-1][0], 0)                       # last call had no tools
        self.assertIn("Last step", seen[-1][1])
        self.assertTrue(any("(4 steps left.)" in m for _, m in seen))
        finals = [e["text"] for e in events if e.get("type") == "final"]
        self.assertTrue(finals and "what I found" in finals[-1])


class StubbornModelTests(unittest.TestCase):
    def test_tool_calls_on_the_no_tools_step_still_end_with_a_text_answer(self):
        class Stubborn:
            def chat(self, model, messages, tools):
                if "plain text only" in messages[-1]["content"]:
                    return {"role": "assistant", "content": "Final: a.txt says hi.", "tool_calls": []}
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"function": {"name": "list_files", "arguments": {"path": "."}}}]}

        ws = Path(tempfile.mkdtemp())
        (ws / "a.txt").write_text("hi")
        events = []
        app.AgentWorker(Stubborn(), "m", "look at a.txt and tell me what it says", ws, events.append,
                        threading.Event(), lambda: False, max_steps=6, auto_approve=lambda: True).run()
        finals = [e["text"] for e in events if e.get("type") == "final"]
        self.assertTrue(finals and "Final: a.txt says hi." in finals[-1], finals)


if __name__ == "__main__":
    unittest.main()
