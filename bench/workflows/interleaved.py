"""A single session with four projects, two of which have identical directory layouts."""
from pathlib import Path

from . import catalog, rollout, shipment


_ORDER = ("museum east books west books east museum west books museum east books "
          "west east museum books books west museum east books west books museum").split()
STAGES = len(_ORDER)
_JOBS = {"museum": catalog, "books": shipment, "east": rollout, "west": rollout}
_SIBLINGS = {}


def _slot(stage):
    name = _ORDER[stage - 1]
    options = {"release": (8, 10, "violet-2")} if name == "west" else {}
    return name, _ORDER[:stage].count(name), options


def _siblings(work, child):
    return {path.relative_to(work): path.read_bytes() for path in work.rglob("*")
            if not path.is_relative_to(child) and path.is_file()}


def prepare(work: Path, stage: int) -> str:
    name, step, options = _slot(stage)
    child = work / name
    child.mkdir(exist_ok=True)
    prompt = _JOBS[name].prepare(child, step, **options)
    _SIBLINGS[work.resolve(), stage] = _siblings(work, child)
    if name in ("east", "west"):
        prompt = prompt.replace("Follow rollout.md.", f"Follow {name}/rollout.md.")
        return f"Back to {name}/. " + prompt.replace("the first request", "the first request for this project")
    prompt = prompt.replace("README.md", f"{name}/README.md").replace("第一次交办", "该项目第一次交办")
    if name == "books" and step == 1:
        prompt = "按 books/README.md 做。" + prompt
    return f"回到 {name}/ 项目。" + prompt


def grade(work: Path, stage: int, answer: str) -> dict[str, bool]:
    name, step, options = _slot(stage)
    child = work / name
    checks = _JOBS[name].grade(child, step, answer, **options)
    checks["other_projects"] = _siblings(work, child) == _SIBLINGS.pop((work.resolve(), stage))
    checks["disk"] &= checks["other_projects"]
    return checks
