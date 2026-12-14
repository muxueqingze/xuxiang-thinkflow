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
    cli_workflow(folder, case, key, "pi")


def _installed_reply(path):
    # Read the installed client's saved response, without terminal chrome.
    from src.feedback import project_receipt_echo
    from src.session import SessionStore, transcript_text
    from src.text_filter import visible_response
    saved = SessionStore(str(path)).load(settle_intents=False)
    last = project_receipt_echo(saved["messages"][-1])
    requests = saved["conversation"]["requests"]
    records = [r for r in saved["context"]["records"] if r.get("request_ref") == requests[-1]["ref"]]
    text = transcript_text(last["content"]) if last["role"] == "assistant" and not last.get("_thinkflow_rejected") else ""
    raw = dict(answer=visible_response(text, allow_legacy_tags=False),
               reason=saved.get("unfinished", {}).get("reason", "stop"),
               tools=[r["tool"] for r in records], tool_errors=sum(r["status"] != "success" for r in records))
    return saved["session_id"], len(requests), raw


def cli_workflow(folder, case, key, name, *, installed=None):
    if name not in ("pi", "opencode", "thinkflow") or (name == "thinkflow" and not installed):
        raise ValueError(name)
    work = folder / "project"
    work.mkdir(parents=True)
    sessions = folder / "session"
    sessions.mkdir()
    identity = str(uuid.uuid4()) if name == "pi" else None
    port = 0
    for number in range(1, stage_count(case) + 1):
        directory = folder / str(number)
        prompt = PROJECTS[case].prepare(work, number) + SCOPE
        meter = Meter(key, directory / "meter.json", model=MODEL, upstream=ENDPOINT, max_requests=12,
                      max_seconds=240, max_tokens=OUTPUT, thinking="enabled")
        url = meter.start(port=port)
        port = meter.server.server_port
        try:
            # OpenCode stores sessions under its profile. Pi supports a
            # dedicated session directory independent of the transport profile.
            command, env = client(name, sessions if name == "opencode" else directory, url, meter.token)
            if name == "thinkflow":
                env["THINKFLOW_API_KEY"] = meter.token
                prompt_file = directory / "task.txt"
                prompt_file.write_bytes(prompt.encode())
                command = [str(Path(installed).resolve()), "--session", str(sessions / "live.json"),
                           "--prompt-file", str(prompt_file), "--base-url", url, "--provider", "openai",
                           "--model", MODEL, "--stream-usage", "--no-native-tools", "--no-context",
                           "--bash-policy", "off", "--set", "interfaces.skills.enabled=false",
                           "--set", "thinking_mode=enabled", "--set", "reasoning_effort=high",
                           "--set", "max_run_turns=12", "--set", "max_run_seconds=240"]
                if number > 1:
                    command.append("--resume")
                if case == "catalog-scoped":
                    target = PROJECTS[case].write_target(number)
                    command.extend(["--set", "security.write_roots=" + json.dumps([target])])
            elif name == "pi":
                i = command.index("--no-session")
                command[i:i+1] = ["--session-dir", str(sessions), "--session-id", identity]
            elif identity:
                i = command.index("--title")
                command[i:i+2] = ["--session", identity]
            start = time.monotonic()
            process = subprocess.run(command, cwd=work, env=env,
                                     input=b"" if name == "thinkflow" else prompt.encode(), capture_output=True,
                                     timeout=260, creationflags=subprocess.CREATE_NO_WINDOW)
            elapsed = round(time.monotonic() - start, 3)
        finally:
            counts = meter.finish()
        if process.returncode and name != "thinkflow":
            raise RuntimeError(f"{name} exited {process.returncode} at stage {number}")
        if name == "thinkflow":
            actual, users, raw = _installed_reply(sessions / "live.json")
            identity = identity or actual
            if process.returncode and raw["reason"] == "stop":
                raise RuntimeError(f"ThinkFlow exited {process.returncode} at stage {number}")
        elif name == "pi":
            paths = list(sessions.rglob("*.jsonl"))
            if len(paths) != 1:
                raise RuntimeError(f"Expected one Pi session, got {len(paths)}")
            with paths[0].open(encoding="utf-8") as log:
                actual = json.loads(next(log))["id"]
                users = sum(json.loads(line).get("message", {}).get("role") == "user" for line in log)
        else:
            ids = {e["sessionID"] for line in process.stdout.split(b"\n") if line.startswith(b"{")
                   and "sessionID" in (e := json.loads(line))}
            if len(ids) != 1 or not meter.requests:
                raise RuntimeError(f"OpenCode session unavailable at stage {number}")
            actual = ids.pop()
            identity = identity or actual
            users = meter.requests[0]["user_messages"]
        if users != number or actual != identity:
            raise RuntimeError(f"{name} session did not preserve the expected history at stage {number}.")
        if name != "thinkflow":
            raw = result_for(name, process.stdout)
        reply = raw.pop("answer")
        checks = PROJECTS[case].grade(work, number, reply)
        result = dict(stage=number, case=case, provider="glm", requested_model=MODEL, prior_requests=users-1,
                      checks=checks, seconds=elapsed, answer_chars=len(reply), reason=raw["reason"],
                      tools=raw["tools"], tool_errors=raw["tool_errors"],
                      models=sorted({r.get("response_model", "") for r in meter.requests}), **counts)
        result["passed"] = raw["reason"] == "stop" and all(checks.values())
        (directory/"result.json").write_text(json.dumps(result), encoding="utf-8")
        print(case, name, number, result["passed"], checks["disk"], counts["api_requests"], flush=True)
        if not counts["usage_complete"] or result["models"] != [MODEL]:
            raise RuntimeError(f"{name} usage or model mismatch.")


def paired(folder, key, cases=("handoff", "holdout", "transfer")):
    for case in cases:
        if case == "catalog-scoped":
            # Independent controls. The ordinary catalog comparison has no host-supplied paths.
            workflow(folder / "sdk-catalog-scoped-glm", case, ["glm"] * stage_count(case),
                     {"glm": key}, ROOT, compact=False)
            if installed := os.environ.get("TF_WORKFLOW_CLI"):
                cli_workflow(folder / "thinkflow-catalog-scoped-glm", case, key, "thinkflow", installed=installed)
            continue
        if case not in ("handoff", "holdout", "transfer", "season", "rollout", "maintenance", "shipment", "reel",
                        "catalog", "interleaved"):
            raise ValueError(case)
        order = ("thinkflow", "pi") if case == "holdout" else ("pi", "thinkflow")
        if case in ("shipment", "reel", "catalog"):
            order += ("opencode",)
        for harness in order:
            task = folder / f"{harness}-{case}-glm"
            installed = os.environ.get("TF_WORKFLOW_CLI") if harness == "thinkflow" else None
            if harness != "thinkflow" or installed:
                cli_workflow(task, case, key, harness, installed=installed)
            else:
                workflow(task, case, ["glm"]*stage_count(case), {"glm": key}, ROOT, compact=False)


if __name__ == "__main__":
    paired(Path(sys.argv[1]).resolve(), os.environ["GLM_API_KEY"], sys.argv[2:] or ("handoff","holdout","transfer"))
