import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from task_planner import (  # noqa: E402
    TaskPlanError,
    create_plan,
    validate_plan,
)


class FakeProvider:
    def __init__(self, content):
        self.content = content
        self.calls = []

    def chat(self, model, messages, tools):
        self.calls.append((model, messages, tools))
        return {"role": "assistant", "content": self.content, "tool_calls": []}


class TaskPlanValidationTests(unittest.TestCase):
    def test_valid_plan_is_normalized(self):
        tasks = validate_plan({
            "tasks": [
                {
                    "id": "task_1",
                    "title": "Inspect project",
                    "description": "Inspect the source tree and configuration.",
                    "depends_on": [],
                },
                {
                    "id": "task_2",
                    "title": "Run tests",
                    "description": "Run the relevant automated tests.",
                    "depends_on": ["task_1"],
                },
            ]
        })
        self.assertEqual(len(tasks), 2)
        self.assertEqual(tasks[0]["status"], "pending")
        self.assertEqual(tasks[0]["attempts"], 0)
        self.assertEqual(tasks[1]["depends_on"], ["task_1"])

    def test_fenced_json_is_accepted_by_planner_parser(self):
        from task_planner import _extract_json

        payload = _extract_json('```json\n{"tasks":[]}\n```')
        self.assertEqual(payload, {"tasks": []})

    def test_empty_plan_is_rejected(self):
        with self.assertRaises(TaskPlanError):
            validate_plan({"tasks": []})

    def test_unknown_dependency_is_rejected(self):
        with self.assertRaises(TaskPlanError):
            validate_plan({"tasks": [{
                "id": "task_1",
                "title": "Build",
                "description": "Build the project.",
                "depends_on": ["missing"],
            }]})

    def test_dependency_cycle_is_rejected(self):
        with self.assertRaises(TaskPlanError):
            validate_plan({"tasks": [
                {
                    "id": "task_1",
                    "title": "First",
                    "description": "First task.",
                    "depends_on": ["task_2"],
                },
                {
                    "id": "task_2",
                    "title": "Second",
                    "description": "Second task.",
                    "depends_on": ["task_1"],
                },
            ]})

    def test_duplicate_ids_are_rejected(self):
        with self.assertRaises(TaskPlanError):
            validate_plan({"tasks": [
                {"id": "same", "title": "A", "description": "A", "depends_on": []},
                {"id": "same", "title": "B", "description": "B", "depends_on": []},
            ]})

    def test_task_limit_is_enforced(self):
        tasks = [
            {"id": f"task_{i}", "title": f"Task {i}",
             "description": f"Description {i}", "depends_on": []}
            for i in range(1, 4)
        ]
        with self.assertRaises(TaskPlanError):
            validate_plan({"tasks": tasks}, max_tasks=2)


class TaskPlannerProviderTests(unittest.TestCase):
    def test_planner_uses_provider_without_tools(self):
        provider = FakeProvider(
            '{"tasks":[{"id":"task_1","title":"Inspect",'
            '"description":"Inspect the project.","depends_on":[]}]}'
        )
        tasks = create_plan(provider, "test-model", "Inspect this project")
        self.assertEqual(tasks[0]["title"], "Inspect")
        self.assertEqual(provider.calls[0][0], "test-model")
        self.assertEqual(provider.calls[0][2], [])

    def test_empty_request_is_rejected_without_provider_call(self):
        provider = FakeProvider('{"tasks":[]}')
        with self.assertRaises(TaskPlanError):
            create_plan(provider, "test-model", " ")
        self.assertEqual(provider.calls, [])

    def test_invalid_model_response_is_rejected(self):
        provider = FakeProvider("I cannot create a plan.")
        with self.assertRaises(TaskPlanError):
            create_plan(provider, "test-model", "Build an app")


if __name__ == "__main__":
    unittest.main()
