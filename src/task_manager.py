"""Sequential task coordination for Forge."""

from __future__ import annotations

import copy
import json

from task_planner import TaskPlanError, create_plan, single_task


class TaskCoordinator:
    """Plan and execute independent tasks with retries and checkpoints."""

    MAX_ATTEMPTS = 3

    def __init__(
        self,
        provider,
        model,
        request,
        history=None,
        emit=None,
        cancel_event=None,
        plan_factory=None,
        task_runner=None,
        resume_state=None,
    ):
        import threading

        self.provider = provider
        self.model = model
        self.request = request
        self.history = list(history or [])
        self.emit = emit or (lambda event: None)
        self.cancel_event = cancel_event or threading.Event()
        self.plan_factory = plan_factory or create_plan
        self.task_runner = task_runner
        self.resume_state = copy.deepcopy(resume_state)

        self.plan = []
        self.current_index = 0
        self.current_checkpoint = None
        self.results = []

    def _event(self, event_type, **values):
        self.emit({"type": event_type, **values})

    def _save(self):
        state = {
            "version": 1,
            "request": self.request,
            "model": self.model,
            "plan": copy.deepcopy(self.plan),
            "current_index": self.current_index,
            "current_checkpoint": copy.deepcopy(self.current_checkpoint),
            "results": copy.deepcopy(self.results),
        }
        state = json.loads(json.dumps(state, ensure_ascii=False, default=str))
        self._event("task_checkpoint", state=state)
        return state

    def _load(self):
        saved = self.resume_state
        if not isinstance(saved, dict) or saved.get("version") != 1:
            return False

        self.plan = copy.deepcopy(saved.get("plan", []))
        self.current_index = int(saved.get("current_index", 0))
        self.current_checkpoint = copy.deepcopy(
            saved.get("current_checkpoint")
        )
        self.results = copy.deepcopy(saved.get("results", []))

        if not self.plan or not 0 <= self.current_index <= len(self.plan):
            raise ValueError("Invalid saved task coordinator state.")

        self._event("task_plan", tasks=self.plan, resumed=True)
        return True

    def _dependencies_complete(self, task):
        statuses = {item["id"]: item["status"] for item in self.plan}
        return all(
            statuses.get(dep) == "completed"
            for dep in task.get("depends_on", [])
        )

    def run(self):
        if not callable(self.task_runner):
            raise ValueError("A task_runner callback is required.")

        try:
            if not self._load():
                # The current user request is already in history in Forge.
                # Exclude it so the planner does not receive it twice.
                planner_history = self.history[:-1] if self.history else []
                # A garbled plan from the model must not kill the run: retry once, then do the
                # request as a single task.
                for attempt in range(2):
                    try:
                        self.plan = self.plan_factory(
                            self.provider,
                            self.model,
                            self.request,
                            history=planner_history,
                        )
                        break
                    except TaskPlanError as exc:
                        self._event("log", text=(
                            f"The planner returned an unusable plan ({exc}). "
                            + ("Trying once more." if attempt == 0 else "Running the request as one task instead.")))
                else:
                    self.plan = single_task(self.request)
                self.current_index = 0
                self.current_checkpoint = None
                self.results = []
                self._event("task_plan", tasks=self.plan, resumed=False)
                self._save()

            while self.current_index < len(self.plan):
                if self.cancel_event.is_set():
                    self._save()
                    self._event(
                        "final",
                        text="Task run cancelled. Progress has been saved. Type continue to resume.",
                        resumable=True,
                    )
                    return

                task = self.plan[self.current_index]

                if task["status"] in {"completed", "failed", "blocked"}:
                    self.current_index += 1
                    continue

                if not self._dependencies_complete(task):
                    task["status"] = "blocked"
                    task["result"] = "A required dependency did not complete."
                    self.results.append({
                        "id": task["id"],
                        "status": "blocked",
                        "result": task["result"],
                    })
                    self._event("task_update", task=copy.deepcopy(task))
                    self.current_index += 1
                    self._save()
                    continue

                task["status"] = "running"
                self._event("task_update", task=copy.deepcopy(task))

                while task["attempts"] < self.MAX_ATTEMPTS:
                    if self.cancel_event.is_set():
                        self._save()
                        self._event(
                            "final",
                            text="Task run cancelled. Progress has been saved. Type continue to resume.",
                            resumable=True,
                        )
                        return

                    attempt = task["attempts"] + 1
                    task["attempts"] = attempt

                    self._event(
                        "task_attempt",
                        task=copy.deepcopy(task),
                        attempt=attempt,
                        max_attempts=self.MAX_ATTEMPTS,
                    )

                    captured = {}

                    def child_emit(event):
                        event_type = event.get("type")
                        if event_type == "checkpoint":
                            captured["checkpoint"] = event.get("state")
                            self.current_checkpoint = {
                                "task_id": task["id"],
                                "state": event.get("state"),
                            }
                            self._save()
                        elif event_type == "final":
                            captured["final"] = event
                        elif event_type == "error":
                            captured["error"] = event.get("text", "Unknown error")
                        else:
                            # Includes approval events; preserve their payload
                            # and threading.Event object unchanged.
                            self.emit(event)

                    saved_checkpoint = None
                    if (
                        self.current_checkpoint
                        and self.current_checkpoint.get("task_id") == task["id"]
                    ):
                        saved_checkpoint = self.current_checkpoint.get("state")

                    try:
                        plan_by_id = {
                            item.get("id"): item for item in self.plan
                        }
                        dependency_results = []
                        for dependency_id in task.get("depends_on", []):
                            dependency = plan_by_id.get(dependency_id)
                            if dependency and dependency.get("status") == "completed":
                                dependency_results.append({
                                    "id": dependency.get("id", ""),
                                    "title": dependency.get("title", ""),
                                    "result": dependency.get("result", ""),
                                })

                        runner_task = copy.deepcopy(task)
                        runner_task["dependency_results"] = dependency_results

                        outcome = self.task_runner(
                            runner_task,
                            attempt,
                            saved_checkpoint,
                            child_emit,
                        )
                    except Exception as exc:
                        outcome = {
                            "status": "error",
                            "result": f"{type(exc).__name__}: {exc}",
                        }

                    if not isinstance(outcome, dict):
                        outcome = {
                            "status": "error",
                            "result": "Task runner returned an invalid result.",
                        }

                    if outcome.get("resumable"):
                        self.current_checkpoint = {
                            "task_id": task["id"],
                            "state": outcome.get("checkpoint")
                            or captured.get("checkpoint"),
                        }
                        self._save()
                        self._event(
                            "final",
                            text="Task run paused. Progress has been saved. Type continue to resume.",
                            resumable=True,
                        )
                        return

                    status = outcome.get("status", "error")
                    result = str(outcome.get("result", ""))

                    if captured.get("error"):
                        status = "error"
                        result = str(captured["error"])

                    if captured.get("final") and not captured.get("error"):
                        final_event = captured["final"]
                        if final_event.get("resumable"):
                            self.current_checkpoint = {
                                "task_id": task["id"],
                                "state": captured.get("checkpoint"),
                            }
                            self._save()
                            self._event(
                                "final",
                                text="Task run paused. Progress has been saved. Type continue to resume.",
                                resumable=True,
                            )
                            return
                        status = "completed"
                        result = str(final_event.get("text", result))

                    if status == "completed":
                        task["status"] = "completed"
                        task["result"] = result
                        self.current_checkpoint = None
                        break

                    task["result"] = result or "Task failed without a reported error."
                    task["status"] = "retrying" if attempt < self.MAX_ATTEMPTS else "failed"

                    self._event(
                        "task_retry" if attempt < self.MAX_ATTEMPTS else "task_failed",
                        task=copy.deepcopy(task),
                        attempt=attempt,
                        result=task["result"],
                    )
                    self.current_checkpoint = None
                    self._save()

                if task["status"] == "completed":
                    self._event("task_completed", task=copy.deepcopy(task))
                else:
                    task["status"] = "failed"

                self.results.append({
                    "id": task["id"],
                    "status": task["status"],
                    "result": task.get("result", ""),
                })

                self._event("task_update", task=copy.deepcopy(task))
                self.current_index += 1
                self._save()

            summary = []
            for task in self.plan:
                summary.append(
                    f"- {task['status'].upper()}: {task['title']}"
                    + (f" — {task.get('result', '')[:500]}" if task.get("result") else "")
                )

            completed = sum(t["status"] == "completed" for t in self.plan)
            failed = sum(t["status"] == "failed" for t in self.plan)
            blocked = sum(t["status"] == "blocked" for t in self.plan)

            report = (
                f"Task run finished. Completed: {completed}, "
                f"failed: {failed}, blocked: {blocked}.\n\n"
                + "\n".join(summary)
            )

            self._event("final", text=report, resumable=False)

        except Exception as exc:
            self._save()
            self._event("error", text=f"{type(exc).__name__}: {exc}")
