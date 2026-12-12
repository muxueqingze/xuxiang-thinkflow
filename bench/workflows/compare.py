"""Paired CLI and SDK runs with normal session reload and no forced compression."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from bench.live_harness.run import client, result_for, MODEL, ENDPOINT, OUTPUT
from .run import Meter, PROJECTS, ROOT, SCOPE, stage_count, workflow


def pi_workflow(folder, case, key):
    work = folder / "project"
    work.mkdir(parents=True)
    sessions = folder / "session"
    sessions.mkdir()
    identity = str(uuid.uuid4())
    for number in range(1, stage_count(case) + 1):
        directory = folder / str(number)
        prompt = PROJECTS[case].prepare(work, number) + SCOPE
        meter = Meter(key, directory / "meter.json", model=MODEL, upstream=ENDPOINT, max_requests=12,
                      max_seconds=240, max_tokens=OUTPUT, thinking="enabled")
        url = meter.start()
        try:
            command, env = client("pi", directory, url, meter.token)
            i = command.index("--no-session")
            command[i:i+1] = ["--session-dir", str(sessions), "--session-id", identity]
            start = time.monotonic()
            process = subprocess.run(command, cwd=work, env=env, input=prompt.encode(), capture_output=True,
                                     timeout=260, creationflags=subprocess.CREATE_NO_WINDOW)
            elapsed = round(time.monotonic() - start, 3)
        finally:
            counts = meter.finish()
        if process.returncode:
            raise RuntimeError(f"Pi exited {process.returncode} at stage {number}")
        paths = list(sessions.rglob("*.jsonl"))
        if len(paths) != 1:
            raise RuntimeError(f"Expected one Pi session, got {len(paths)}")
        entries = [json.loads(line) for line in paths[0].read_text(encoding="utf-8").splitlines()]
        users = sum(item.get("message",{}).get("role") == "user" for item in entries)
        if users != number or entries[0].get("id") != identity:
            raise RuntimeError("Pi session did not preserve the expected history.")
        raw = result_for("pi", process.stdout)
        reply = raw.pop("answer")
        checks = PROJECTS[case].grade(work, number, reply)
        result = dict(stage=number, case=case, provider="glm", requested_model=MODEL, prior_requests=users-1,
                      checks=checks, seconds=elapsed, answer_chars=len(reply), reason=raw["reason"],
                      tools=raw["tools"], tool_errors=raw["tool_errors"],
                      models=sorted({r.get("response_model", "") for r in meter.requests}), **counts)
        result["passed"] = raw["reason"] == "stop" and all(checks.values())
        (directory/"result.json").write_text(json.dumps(result), encoding="utf-8")
        print(case, "pi", number, result["passed"], checks["disk"], counts["api_requests"], flush=True)
        if not counts["usage_complete"] or result["models"] != [MODEL]:
            raise RuntimeError("Pi usage or model mismatch.")


def paired(folder, key, cases=("handoff", "holdout", "transfer")):
    for case in cases:
        if case not in ("handoff", "holdout", "transfer", "season", "maintenance"):
            raise ValueError(case)
        order = ("thinkflow", "pi") if case == "holdout" else ("pi", "thinkflow")
        for harness in order:
            task = folder / f"{harness}-{case}-glm"
            if harness == "pi":
                pi_workflow(task, case, key)
            else:
                workflow(task, case, ["glm"]*stage_count(case), {"glm": key}, ROOT, compact=False)


if __name__ == "__main__":
    paired(Path(sys.argv[1]).resolve(), os.environ["GLM_API_KEY"], sys.argv[2:] or ("handoff","holdout","transfer"))
