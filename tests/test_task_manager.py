import threading
import unittest

from task_manager import TaskCoordinator


def make_plan(*items):
    return [
        {
            "id": f"task_{i}",
            "title": title,
            "description": f"Do {title}",
            "depends_on": dependencies,
            "status": "pending",
            "attempts": 0,
            "result": "",
        }
        for i, (title, dependencies) in enumerate(items, 1)
    ]


class TaskCoordinatorTests(unittest.TestCase):

    def test_planner_does_not_receive_current_request_twice(self):
        seen = {}

        def planner(provider, model, request, history=None):
            seen["history"] = history
            return make_plan(("One", []))

        coordinator = TaskCoordinator(
            object(), "model", "current request",
            history=[
                {"role": "user", "content": "earlier"},
                {"role": "assistant", "content": "earlier answer"},
                {"role": "user", "content": "current request"},
            ],
            plan_factory=planner,
            task_runner=lambda *args: {"status": "completed", "result": "done"},
        )
        coordinator.run()

        self.assertEqual(len(seen["history"]), 2)
        self.assertEqual(seen["history"][-1]["content"], "earlier answer")

    def test_retries_then_completes(self):
        calls = []

        def runner(task, attempt, checkpoint, emit):
            calls.append(attempt)
            if attempt == 1:
                return {"status": "error", "result": "temporary failure"}
            return {"status": "completed", "result": "verified"}

        coordinator = TaskCoordinator(
            object(), "model", "request",
            plan_factory=lambda *a, **k: make_plan(("One", [])),
            task_runner=runner,
        )
        coordinator.run()

        self.assertEqual(calls, [1, 2])
        self.assertEqual(coordinator.plan[0]["status"], "completed")
        self.assertEqual(coordinator.plan[0]["attempts"], 2)

    def test_three_failures_continue_independent_tasks_and_block_dependencies(self):
        calls = []

        def runner(task, attempt, checkpoint, emit):
            calls.append((task["id"], attempt))
            if task["id"] == "task_1":
                return {"status": "error", "result": "persistent failure"}
            return {"status": "completed", "result": "done"}

        coordinator = TaskCoordinator(
            object(), "model", "request",
            plan_factory=lambda *a, **k: make_plan(
                ("Fails", []),
                ("Independent", []),
                ("Depends on failure", ["task_1"]),
            ),
            task_runner=runner,
        )
        coordinator.run()

        self.assertEqual(calls, [
            ("task_1", 1), ("task_1", 2), ("task_1", 3),
            ("task_2", 1),
        ])
        self.assertEqual(
            [t["status"] for t in coordinator.plan],
            ["failed", "completed", "blocked"],
        )
        self.assertEqual(coordinator.plan[0]["attempts"], 3)

    def test_task_runner_receives_completed_dependency_results(self):
        received = {}

        def runner(task, attempt, checkpoint, emit):
            if task["id"] == "task_2":
                received["dependencies"] = task.get("dependency_results")
            if task["id"] == "task_1":
                return {
                    "status": "completed",
                    "result": "README path: /Users/joe/Forge/README.md",
                }
            return {"status": "completed", "result": "README read"}

        coordinator = TaskCoordinator(
            object(), "model", "request",
            plan_factory=lambda *a, **k: make_plan(
                ("Locate README", []),
                ("Read README", ["task_1"]),
            ),
            task_runner=runner,
        )
        coordinator.run()

        self.assertEqual(received["dependencies"], [{
            "id": "task_1",
            "title": "Locate README",
            "result": "README path: /Users/joe/Forge/README.md",
        }])

    def test_independent_task_receives_no_unrelated_results(self):
        received = {}

        def runner(task, attempt, checkpoint, emit):
            received[task["id"]] = task.get("dependency_results")
            return {"status": "completed", "result": "done"}

        coordinator = TaskCoordinator(
            object(), "model", "request",
            plan_factory=lambda *a, **k: make_plan(
                ("First independent task", []),
                ("Second independent task", []),
            ),
            task_runner=runner,
        )
        coordinator.run()

        self.assertEqual(received["task_2"], [])

    def test_approval_payload_is_forwarded_unchanged(self):
        events = []
        approval_signal = threading.Event()
        payload = {"approved": None, "event": approval_signal}

        def runner(task, attempt, checkpoint, emit):
            emit({"type": "approval", "payload": payload})
            return {"status": "completed", "result": "done"}

        coordinator = TaskCoordinator(
            object(), "model", "request", emit=events.append,
            plan_factory=lambda *a, **k: make_plan(("Approval", [])),
            task_runner=runner,
        )
        coordinator.run()

        approval = next(e for e in events if e["type"] == "approval")
        self.assertIs(approval["payload"], payload)
        self.assertIs(approval["payload"]["event"], approval_signal)

    def test_checkpoint_can_resume_current_task(self):
        events = []
        child_checkpoint = {"messages": [{"role": "assistant", "content": "continue"}],
                            "completed_steps": 4}

        def first_runner(task, attempt, checkpoint, emit):
            emit({"type": "checkpoint", "state": child_checkpoint})
            return {"resumable": True, "checkpoint": child_checkpoint}

        first = TaskCoordinator(
            object(), "model", "request", emit=events.append,
            plan_factory=lambda *a, **k: make_plan(("Long task", [])),
            task_runner=first_runner,
        )
        first.run()

        saved = [
            e["state"] for e in events if e["type"] == "task_checkpoint"
        ][-1]
        self.assertEqual(saved["current_checkpoint"]["task_id"], "task_1")

        received = {}

        def resumed_runner(task, attempt, checkpoint, emit):
            received["checkpoint"] = checkpoint
            return {"status": "completed", "result": "finished"}

        resumed = TaskCoordinator(
            object(), "model", "request", resume_state=saved,
            plan_factory=lambda *a, **k: self.fail("Planner must not run on resume"),
            task_runner=resumed_runner,
        )
        resumed.run()

        self.assertEqual(received["checkpoint"], child_checkpoint)
        self.assertEqual(resumed.plan[0]["status"], "completed")

    def test_cancel_saves_state_before_running_task(self):
        events = []
        cancel = threading.Event()
        cancel.set()

        coordinator = TaskCoordinator(
            object(), "model", "request",
            emit=events.append,
            cancel_event=cancel,
            plan_factory=lambda *a, **k: make_plan(("Not started", [])),
            task_runner=lambda *a: self.fail("Task must not run after cancellation"),
        )
        coordinator.run()

        self.assertTrue(any(e["type"] == "task_checkpoint" for e in events))
        self.assertTrue(any(
            e["type"] == "final" and e.get("resumable") for e in events
        ))


    def test_error_event_cannot_be_overridden_by_later_final_event(self):
        def runner(task, attempt, checkpoint, emit):
            emit({"type": "error", "text": "reported child failure"})
            emit({"type": "final", "text": "misleading success"})
            return {"status": "error", "result": "reported child failure"}

        coordinator = TaskCoordinator(
            object(), "model", "request",
            plan_factory=lambda *a, **k: make_plan(("Conflicting events", [])),
            task_runner=runner,
        )

        coordinator.run()

        self.assertEqual(coordinator.plan[0]["status"], "failed")
        self.assertEqual(
            coordinator.plan[0]["result"], "reported child failure"
        )


if __name__ == "__main__":
    unittest.main()
