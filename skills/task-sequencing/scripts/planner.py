"""Validate a task dependency graph and derive work eligible from supplied outcomes."""
from __future__ import annotations

import re

MAX_TASKS = 1000
MAX_DEPENDENCIES = 10000
STATES = frozenset({"pending", "running", "completed", "failed", "cancelled"})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_UNSET = object()


def _object(value, allowed, required, name):
    if type(value) is not dict:
        raise ValueError(f"{name} must be an object")
    if set(value) - allowed:
        raise ValueError(f"{name} has unknown fields")
    if required - set(value):
        raise ValueError(f"{name} is missing required fields")


def _id(value, name):
    if type(value) is not str or not _ID.fullmatch(value):
        raise ValueError(f"{name} must be a plain identifier of 1 to 128 characters")
    return value


def _graph(plan):
    _object(plan, {"version", "tasks"}, {"version", "tasks"}, "plan")
    if type(plan["version"]) is not int or plan["version"] != 1:
        raise ValueError("plan.version must be 1")
    tasks = plan["tasks"]
    if type(tasks) is not list or not 1 <= len(tasks) <= MAX_TASKS:
        raise ValueError(f"plan.tasks must contain 1 to {MAX_TASKS} tasks")
    dependencies = {}
    edge_count = 0
    for index, task in enumerate(tasks):
        name = f"tasks[{index}]"
        _object(task, {"id", "depends_on"}, {"id"}, name)
        task_id = _id(task["id"], name + ".id")
        if task_id in dependencies:
            raise ValueError(f"duplicate task id: {task_id}")
        deps = task.get("depends_on", [])
        if type(deps) is not list:
            raise ValueError(f"{name}.depends_on must be a list")
        checked = [_id(dep, name + ".depends_on entry") for dep in deps]
        if len(set(checked)) != len(checked):
            raise ValueError(f"duplicate dependency for task: {task_id}")
        if task_id in checked:
            raise ValueError(f"task depends on itself: {task_id}")
        edge_count += len(checked)
        if edge_count > MAX_DEPENDENCIES:
            raise ValueError(f"plan exceeds {MAX_DEPENDENCIES} dependencies")
        dependencies[task_id] = checked
    for task_id, deps in dependencies.items():
        for dep in deps:
            if dep not in dependencies:
                raise ValueError(f"unknown dependency {dep} for task {task_id}")
    return dependencies


def _waves(dependencies):
    rank = {task_id: index for index, task_id in enumerate(dependencies)}
    children = {task_id: [] for task_id in dependencies}
    remaining = {task_id: len(deps) for task_id, deps in dependencies.items()}
    for task_id, deps in dependencies.items():
        for dep in deps:
            children[dep].append(task_id)
    frontier = [task_id for task_id in dependencies if not remaining[task_id]]
    waves = []
    while frontier:
        waves.append(frontier)
        following = []
        for task_id in frontier:
            for child in children[task_id]:
                remaining[child] -= 1
                if remaining[child] == 0:
                    following.append(child)
        frontier = sorted(following, key=rank.__getitem__)
    if sum(map(len, waves)) != len(dependencies):
        raise ValueError("dependency cycle prevents ordering the plan")
    return waves


def _target_tasks(dependencies, targets):
    if type(targets) not in (list, tuple) or not targets:
        raise ValueError("targets must be a nonempty list or tuple of task ids")
    selected = set()
    for value in targets:
        task_id = _id(value, "target")
        if task_id not in dependencies:
            raise ValueError(f"unknown target task: {task_id}")
        if task_id in selected:
            raise ValueError(f"duplicate target task: {task_id}")
        selected.add(task_id)
    pending = list(selected)
    while pending:
        for dep in dependencies[pending.pop()]:
            if dep not in selected:
                selected.add(dep)
                pending.append(dep)
    return selected


def plan_sequence(plan, outcomes=_UNSET, *, targets=None, retry_ids=()):
    """Return a read-only dependency frontier; outcomes are observations, not execution proof."""
    dependencies = _graph(plan)
    waves = _waves(dependencies)
    outcomes = {} if outcomes is _UNSET else outcomes
    if type(outcomes) is not dict:
        raise ValueError("outcomes must be an object mapping task ids to states")
    states = dict.fromkeys(dependencies, "pending")
    for task_id, state in outcomes.items():
        _id(task_id, "outcomes key")
        if task_id not in dependencies:
            raise ValueError(f"outcomes names an unknown task: {task_id}")
        if type(state) is not str or state not in STATES:
            raise ValueError(f"unknown outcome state for task: {task_id}")
        states[task_id] = state
    for task_id, deps in dependencies.items():
        if states[task_id] in {"running", "completed"}:
            if any(states[dep] != "completed" for dep in deps):
                raise ValueError(f"{task_id} is {states[task_id]} before its dependencies completed")
    if targets is not None:
        selected = _target_tasks(dependencies, targets)
        dependencies = {task_id: deps for task_id, deps in dependencies.items() if task_id in selected}
        waves = [[task_id for task_id in wave if task_id in selected] for wave in waves]
        waves = [wave for wave in waves if wave]
    if not isinstance(retry_ids, (list, tuple)):
        raise ValueError("retry_ids must be a list or tuple of task ids")
    retries = set()
    for value in retry_ids:
        task_id = _id(value, "retry task")
        if states.get(task_id) != "failed":
            raise ValueError(f"retry task must be reported failed in outcomes: {task_id}")
        if task_id not in dependencies:
            raise ValueError(f"retry task is outside the selected targets and prerequisites: {task_id}")
        if task_id in retries:
            raise ValueError(f"duplicate retry task: {task_id}")
        retries.add(task_id)
    states.update(dict.fromkeys(retries, "pending"))

    order = [task_id for wave in waves for task_id in wave]
    failed = {}
    for task_id in order:
        failed[task_id] = {task_id} if states[task_id] in {"failed", "cancelled"} else set()
        for dep in dependencies[task_id]:
            failed[task_id].update(failed[dep])
    result = {"version": 1, "ready": [], "running": [], "completed": [],
              "failed": [], "cancelled": [], "blocked": [], "order": order, "waves": waves}
    if retries:
        result["retry_requested"] = [task_id for task_id in dependencies if task_id in retries]
    rank = {task_id: index for index, task_id in enumerate(dependencies)}
    for task_id, deps in dependencies.items():
        state = states[task_id]
        if state != "pending":
            result[state].append(task_id)
        elif all(states[dep] == "completed" for dep in deps):
            result["ready"].append(task_id)
        else:
            result["blocked"].append({
                "id": task_id,
                "waiting_for": [dep for dep in deps if states[dep] != "completed"],
                "blocked_by": sorted(failed[task_id], key=rank.__getitem__),
            })
    return result
