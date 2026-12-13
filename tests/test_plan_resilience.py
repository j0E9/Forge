import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from task_manager import TaskCoordinator
from task_planner import TaskPlanError, _extract_json

PLAN = {"tasks": [{"id": "task_1", "title": "One", "description": "Do one", "depends_on": []}]}


class ExtractJsonTests(unittest.TestCase):
    def test_trailing_text_and_second_object_are_ignored(self):
        text = json.dumps(PLAN) + ' {"note": "extra"} Hope this helps!'
        self.assertEqual(_extract_json(text), PLAN)

    def test_leading_sentence_and_fence_are_ignored(self):
        self.assertEqual(_extract_json("Here is the plan:\n```json\n" + json.dumps(PLAN) + "\n```"), PLAN)

    def test_no_plan_is_still_an_error(self):
        with self.assertRaises(TaskPlanError):
            _extract_json('{"hello": 1} and then {broken')


class CoordinatorFallbackTests(unittest.TestCase):
    def run_with(self, factory):
        events, ran = [], []
        coordinator = TaskCoordinator(
            object(), "m", "create third.txt", plan_factory=factory, emit=events.append,
            task_runner=lambda task, *a: ran.append(task["title"]) or {"status": "completed", "result": "ok"})
        coordinator.run()
        return events, ran, coordinator

    def test_one_bad_plan_is_retried(self):
        calls = []

        def factory(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise TaskPlanError("Extra data")
            return [dict(PLAN["tasks"][0], status="pending", attempts=0, result="")]

        events, ran, _ = self.run_with(factory)
        self.assertEqual(len(calls), 2)
        self.assertEqual(ran, ["One"])

    def test_two_bad_plans_run_the_request_as_one_task(self):
        def factory(*a, **k):
            raise TaskPlanError("Extra data")

        events, ran, coordinator = self.run_with(factory)
        self.assertEqual(ran, ["Handle the request"])
        self.assertIn("create third.txt", coordinator.plan[0]["description"])
        self.assertTrue(any("unusable plan" in str(e.get("text", "")) for e in events))


if __name__ == "__main__":
    unittest.main()
