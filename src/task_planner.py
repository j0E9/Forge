"""Independent task planning for Forge.

The planner only converts a user request into a validated task list.
It does not execute tools or modify the agent's execution conversation.
"""

from __future__ import annotations

import json
import re


PLANNER_SYSTEM_PROMPT = """You are Forge's task planner.

Convert the user's request into a practical, ordered execution plan.

Rules:
- Return JSON only. Do not use Markdown fences or explanatory text.
- Use this exact shape:
  {"tasks":[{"id":"task_1","title":"Short title","description":"Specific work to perform","depends_on":[]}]}
- Create one task for a simple request.
- Split substantial requests into small, independently executable tasks.
- Keep tasks meaningful. Do not split every tiny action into a separate task.
- Put tasks in a sensible execution order.
- Use IDs task_1, task_2, task_3, and so on.
- depends_on must contain IDs of tasks that genuinely need to finish first.
- Do not add dependencies merely because one task appears earlier.
- Include enough detail that an executor can perform each task without guessing.
- Do not claim that any task has already been completed.
- Plan ONLY what the latest request asks for. The earlier conversation is background: never plan
  work from earlier requests again.
- If the request is a question, a status check or a short follow-up (for example "did you build
  it?"), return ONE task that answers it by inspecting the workspace. Do not plan new work.
- Never add tasks the user did not ask for: no creating Git repositories, branch protection,
  CI/CD pipelines, deployments, publishing, or pushing to GitHub or any other service, unless the
  user explicitly asked for that. "Host it" means run it locally.
"""


_INFRA_TASK = re.compile(
    r"(?i)branch protection|ci\s*/\s*cd|github actions|"
    r"\b(?:create|initiali[sz]e|set\s*up)\b[^.]{0,30}\brepo(?:sitory)?\b|"
    r"\bpush(?:ing)?\b[^.]{0,30}\b(?:github|remote|origin)\b|"
    r"\bdeploy\w*|\bcdn\b|\bpublish\w*|\bdocker (?:hub|registry)\b|\bkubernetes\b|\bterraform\b")
_INFRA_ASKED = re.compile(
    r"(?i)\b(?:repo|repository|git|github|gitlab|ci|cd|pipeline|deploy\w*|cdn|publish\w*|push|docker|"
    r"kubernetes|terraform|cloud|vercel|netlify|aws|azure|heroku|production|release)\b")


def single_task(request: str) -> list[dict]:
    return [{
        "id": "task_1",
        "title": "Handle the request",
        "description": (request or "").strip() + "\n\nDo only what this message asks. Do not redo or "
                       "extend earlier work, and do not create repositories, pipelines or deployments.",
        "depends_on": [],
        "status": "pending",
        "attempts": 0,
        "result": "",
    }]


def restrict_to_request(plan: list[dict], request: str, history=None) -> list[dict]:
    """Drop what the planner invented: re-planned earlier work and infrastructure nobody asked for."""
    request = (request or "").strip()
    # A short follow-up ("did you build it") must not re-plan the whole earlier project.
    if history and len(request.split()) <= 8 and len(plan) > 3:
        return single_task(request)
    recent_user = " ".join(
        str(h.get("content") or "")[:2000] for h in (history or [])[-4:] if h.get("role") == "user")
    if _INFRA_ASKED.search(request + " " + recent_user):
        return plan
    drop = {t["id"] for t in plan if _INFRA_TASK.search(f"{t['title']} {t['description']}")}
    if not drop:
        return plan
    if len(drop) == len(plan):
        return single_task(request)
    by_id = {t["id"]: t for t in plan}

    def live_deps(deps, seen=()):
        out = []
        for dep in deps:
            if dep in drop and dep not in seen:
                out.extend(live_deps(by_id[dep]["depends_on"], seen + (dep,)))
            elif dep not in drop:
                out.append(dep)
        return out

    kept = [dict(t, depends_on=list(dict.fromkeys(live_deps(t["depends_on"])))) for t in plan if t["id"] not in drop]
    renumber = {t["id"]: f"task_{i}" for i, t in enumerate(kept, 1)}
    for t in kept:
        t["depends_on"] = [renumber[d] for d in t["depends_on"]]
        t["id"] = renumber[t["id"]]
    return kept


_BUILD_CUE = re.compile(r"(?i)\b(build|create|make|implement|develop|set\s*up|generate|design|clone|migrate|"
                        r"refactor|rewrite|integrate|add|fix|write)\b")


def should_plan(request: str) -> bool:
    """Questions and small asks run directly; a planning round trip costs a model call for nothing."""
    text = (request or "").strip()
    words = len(text.split())
    if words <= 4:
        return False
    if words <= 12 and not _BUILD_CUE.search(text):
        return False
    if text.endswith("?") and words <= 25 and not _BUILD_CUE.search(text):
        return False
    return True


class TaskPlanError(ValueError):
    """Raised when the model does not return a valid task plan."""


def _extract_json(content: str) -> dict:
    text = (content or "").strip()
    if not text:
        raise TaskPlanError("The model returned an empty task plan.")

    # Accept fenced JSON as a recovery measure, although the planner is
    # explicitly instructed to return plain JSON.
    text = re.sub(r"^\s*```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```\s*$", "", text)

    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        # Models sometimes add a sentence or a second object around the plan. Take the first
        # complete JSON object that has a "tasks" list and ignore whatever follows it.
        decoder = json.JSONDecoder()
        value = None
        for match in re.finditer(r"\{", text):
            try:
                candidate, _ = decoder.raw_decode(text[match.start():])
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict) and "tasks" in candidate:
                value = candidate
                break
        if value is None:
            raise TaskPlanError("The model did not return a valid JSON task plan.")

    if not isinstance(value, dict):
        raise TaskPlanError("The task plan must be a JSON object.")
    return value


def validate_plan(payload: dict, max_tasks: int = 20) -> list[dict]:
    """Validate and normalize a planner response."""
    raw_tasks = payload.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise TaskPlanError("The task plan must contain at least one task.")
    if len(raw_tasks) > max_tasks:
        raise TaskPlanError(
            f"The plan contains {len(raw_tasks)} tasks; the limit is {max_tasks}."
        )

    tasks = []
    ids = set()

    for index, raw in enumerate(raw_tasks, start=1):
        if not isinstance(raw, dict):
            raise TaskPlanError(f"Task {index} must be an object.")

        task_id = str(raw.get("id") or f"task_{index}").strip()
        title = str(raw.get("title") or "").strip()
        description = str(raw.get("description") or "").strip()
        dependencies = raw.get("depends_on", [])

        if not task_id or task_id in ids:
            raise TaskPlanError(f"Task {index} has a missing or duplicate ID.")
        if not title:
            raise TaskPlanError(f"Task {task_id} is missing a title.")
        if not description:
            raise TaskPlanError(f"Task {task_id} is missing a description.")
        if not isinstance(dependencies, list):
            raise TaskPlanError(f"Task {task_id} dependencies must be a list.")

        normalized_dependencies = []
        for dependency in dependencies:
            if not isinstance(dependency, str) or not dependency.strip():
                raise TaskPlanError(f"Task {task_id} has an invalid dependency.")
            dependency = dependency.strip()
            if dependency == task_id:
                raise TaskPlanError(f"Task {task_id} cannot depend on itself.")
            if dependency not in normalized_dependencies:
                normalized_dependencies.append(dependency)

        ids.add(task_id)
        tasks.append({
            "id": task_id,
            "title": title,
            "description": description,
            "depends_on": normalized_dependencies,
            "status": "pending",
            "attempts": 0,
            "result": "",
        })

    for task in tasks:
        unknown = set(task["depends_on"]) - ids
        if unknown:
            raise TaskPlanError(
                f"Task {task['id']} depends on unknown task(s): "
                + ", ".join(sorted(unknown))
            )

    # Detect dependency cycles so the task manager cannot deadlock later.
    by_id = {task["id"]: task for task in tasks}
    visiting = set()
    visited = set()

    def visit(task_id):
        if task_id in visiting:
            raise TaskPlanError("The task plan contains a dependency cycle.")
        if task_id in visited:
            return
        visiting.add(task_id)
        for dependency in by_id[task_id]["depends_on"]:
            visit(dependency)
        visiting.remove(task_id)
        visited.add(task_id)

    for task in tasks:
        visit(task["id"])

    return tasks


def create_plan(provider, model: str, request: str, history=None,
                max_tasks: int = 20) -> list[dict]:
    """Ask the configured provider for a plan and return validated tasks."""
    request = (request or "").strip()
    if not request:
        raise TaskPlanError("There is no request to plan.")

    messages = [{"role": "system", "content": PLANNER_SYSTEM_PROMPT}]
    for item in (history or [])[-4:]:
        role = item.get("role")
        content = item.get("content")
        if role in {"user", "assistant"} and isinstance(content, str) and content.strip():
            messages.append({"role": role, "content": content[-4000:]})
    messages.append({
        "role": "user",
        "content": (
            f"Create an execution plan for ONLY this latest request (the earlier messages are "
            f"background, do not plan them again). Return no more than {max_tasks} tasks.\n\n{request}"
        ),
    })

    response = provider.chat(model, messages, [])
    if not isinstance(response, dict):
        raise TaskPlanError("The provider returned an invalid planning response.")
    if response.get("tool_calls"):
        raise TaskPlanError("The planner unexpectedly returned tool calls.")
    payload = _extract_json(response.get("content") or "")
    return restrict_to_request(validate_plan(payload, max_tasks=max_tasks), request, history)


def create_plan_or_direct(provider, model: str, request: str, history=None, max_tasks: int = 20) -> list[dict]:
    """create_plan, except that simple requests skip the planner and run as one task."""
    if not should_plan(request):
        return single_task(request)
    return create_plan(provider, model, request, history=history, max_tasks=max_tasks)
