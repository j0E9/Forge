import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import app
import task_planner as tp


def task(i, title, desc="", deps=()):
    return {"id": f"task_{i}", "title": title, "description": desc or title, "depends_on": list(deps),
            "status": "pending", "attempts": 0, "result": ""}


BIG_PLAN = [
    task(1, "Initialize repository and CI/CD pipeline", "Create a new Git repository, set up branch protection"),
    task(2, "Set up frontend scaffold", deps=["task_1"]),
    task(3, "Build chat UI", deps=["task_2"]),
    task(4, "Set up backend", deps=["task_1"]),
    task(5, "Deploy frontend to CDN", deps=["task_3"]),
]
HISTORY = [{"role": "user", "content": "build a web with scrolling animation and a backend like slack"},
           {"role": "assistant", "content": "Task run finished."}]


class PlannerScopeTests(unittest.TestCase):
    def test_short_follow_up_does_not_replan_the_project(self):
        plan = tp.restrict_to_request(BIG_PLAN, "did you build it", HISTORY)
        self.assertEqual(len(plan), 1)
        self.assertIn("did you build it", plan[0]["description"])

    def test_unrequested_repo_ci_and_deploy_tasks_are_dropped(self):
        plan = tp.restrict_to_request(
            BIG_PLAN, "now build the slack clone with a scrolling animation, a login page and a message store", HISTORY)
        titles = [t["title"] for t in plan]
        self.assertEqual(titles, ["Set up frontend scaffold", "Build chat UI", "Set up backend"])
        self.assertEqual([t["id"] for t in plan], ["task_1", "task_2", "task_3"])
        self.assertEqual(plan[0]["depends_on"], [])          # inherited from the dropped repo task
        self.assertEqual(plan[1]["depends_on"], ["task_1"])  # renumbered link kept

    def test_infra_tasks_stay_when_the_user_asked_for_them(self):
        asked = "build the app, create a github repo and add a CI pipeline, then deploy it"
        self.assertEqual(tp.restrict_to_request(BIG_PLAN, asked, HISTORY), BIG_PLAN)

    def test_plain_plan_is_untouched(self):
        plan = [task(1, "Write the page"), task(2, "Test the page", deps=["task_1"])]
        self.assertEqual(tp.restrict_to_request(plan, "build a landing page", None), plan)


class RiskGateTests(unittest.TestCase):
    def worker(self, workspace):
        return app.AgentWorker(object(), "m", "t", Path(workspace), lambda e: None,
                               threading.Event(), lambda: False, auto_approve=lambda: True)

    def test_github_changes_always_ask(self):
        w = self.worker(tempfile.mkdtemp())
        for cmd in (
            "gh api -X PUT /repos/o/r/branches/main/protection -f enforce_admins=true",
            "gh api repos/o/r/issues -f title=x",
            "gh repo create my-app --public",
            "gh repo delete o/r --yes",
            "gh secret set TOKEN",
            "git remote set-url origin https://github.com/o/r.git",
            "git remote add origin git@github.com:o/r.git",
            "git push https://github.com/o/r.git main",
        ):
            self.assertTrue(w._high_risk("command", cmd), cmd)

    def test_read_only_and_local_commands_do_not_ask(self):
        w = self.worker(tempfile.mkdtemp())
        for cmd in ("gh auth status", "gh api repos/o/r", "gh repo view o/r", "git status", "git remote -v",
                    "git commit -m x", "python3 app.py", "ls -la"):
            self.assertFalse(w._high_risk("command", cmd), cmd)

    def test_push_asks_only_when_the_remote_is_online(self):
        online, local = tempfile.mkdtemp(), tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", online], check=True)
        subprocess.run(["git", "remote", "add", "origin", "https://github.com/o/r.git"], cwd=online, check=True)
        bare = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
        subprocess.run(["git", "init", "-q", local], check=True)
        subprocess.run(["git", "remote", "add", "origin", bare], cwd=local, check=True)
        self.assertTrue(self.worker(online)._high_risk("command", "git push -u origin main"))
        self.assertFalse(self.worker(local)._high_risk("command", "git push -u origin main"))


if __name__ == "__main__":
    unittest.main()
