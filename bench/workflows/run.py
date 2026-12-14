"""Opt-in live SDK workflows. Launch from the repository root using python -m."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

from bench.harness_benchmark_20260929.adapters import configuration
from bench.harness_benchmark_20260929.meter import Meter
from . import archive, catalog, handoff, holdout, interleaved, maintenance, receipts, reel, rollout, season, shipment, transfer

ROOT = Path(__file__).resolve().parents[2]
PROVIDERS = {
    "glm": ("glm-5.4", "https://open.bigmodel.cn/api/coding/paas/v4"),
    "deepseek": ("deepseek-v4-pro", "https://api.deepseek.com/v1"),
}
PROJECTS = {"handoff": handoff, "holdout": holdout, "transfer": transfer, "season": season, "archive": archive,
            "maintenance": maintenance, "shipment": shipment, "receipts": receipts, "interleaved": interleaved,
            "reel": reel, "reel-public": reel, "rollout": rollout, "catalog": catalog, "catalog-scoped": catalog,
            "contract": holdout, "delivery": holdout, "validate": holdout}
SCOPE = "\n仅使用工作区文件工具，不运行命令、脚本或联网。最终答复不加说明或代码围栏。"


def stage_count(case):
    return getattr(PROJECTS[case], "STAGES", 3)


def _worker(work, env, stage, prompt):
    proc = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("stage.py")), str(stage)],
                          cwd=work, env=env, input=prompt.encode(), capture_output=True, timeout=260,
                          creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0)
    if proc.returncode:
        raise RuntimeError(f"Stage {stage} exited {proc.returncode}. See the local fixture and meter state.")
    return json.loads(proc.stdout.splitlines()[-1])


def workflow(folder: Path, case: str, providers: list[str], keys: dict[str, str], source: Path, *, compact=True):
    if len(providers) != stage_count(case):
        raise ValueError("Supply a provider per stage.")
    work = folder / "project"
    work.mkdir(parents=True)
    session = folder / "session" / "live.json"
    identity = None
    ports = {}
    fixture = PROJECTS[case]
    seed = fixture.seed_requests() if case in ("archive", "receipts") else []
    for number, provider in enumerate(providers, 1):
        directory = folder / str(number)
        prompt = fixture.prepare(work, number) + SCOPE
        model, upstream = PROVIDERS[provider]
        meter = Meter(keys[provider], directory / "meter.json", model=model, upstream=upstream,
                      max_requests=12, max_seconds=240, max_tokens=32768, thinking="enabled")
        # Preserve the actual endpoint identity across process restarts.
        # A new random port would simulate a provider change every stage.
        url = meter.start(port=ports.get(provider, 0))
        ports[provider] = meter.server.server_port
        try:
            _, env = configuration("thinkflow", directory, url, meter.token)
            env.update(BENCH_MODEL=model, BENCH_SOURCE=str(source), BENCH_SESSION=str(session),
                       HOME=str(directory / "profile"), USERPROFILE=str(directory / "profile"))
            env["BENCH_COMPACT"] = str(int(compact and number >= 3))
            env["BENCH_PRESSURE"] = str(int(compact and case in ("season", "archive", "receipts")))
            env["BENCH_RECEIPTS"] = str(int(case == "receipts"))
            env["BENCH_SEED_COUNT"] = str(len(seed))
            if case in ("contract", "delivery", "validate"):
                env["BENCH_REPLY_KEYS"] = ",".join(holdout.REPLY_FIELDS[number])
            else:
                env.pop("BENCH_REPLY_KEYS", None)
            env["BENCH_CHANGED_FILES"] = ",".join(holdout.changed_files(number)) if case in ("delivery", "validate") else ""
            env["BENCH_VALIDATE_JSON"] = str(int(case == "validate"))
            env["BENCH_REEL_PUBLIC"] = str(int(case == "reel-public"))
            env["BENCH_WRITE_TARGET"] = fixture.write_target(number) if case == "catalog-scoped" else ""
            if seed and number == 1:
                saved = _worker(work, env, 0, json.dumps(seed, ensure_ascii=False))
                identity = saved["session_id"]
                assert saved["count"] == len(seed) and saved["compactions"] > 0
            start = time.monotonic()
            result = _worker(work, env, number, prompt)
            elapsed = round(time.monotonic() - start, 3)
        finally:
            counts = meter.finish()
        current = result.pop("session_id")
        if identity is not None and identity != current:
            raise RuntimeError("Session identity changed on reload.")
        identity = current
        reply = result.pop("answer")
        checks = fixture.grade(work, number, reply)
        if case == "receipts":
            checks.update(receipts.trace_grade(number, result.pop("used_refs")))
        result.update(case=case, provider=provider, requested_model=model,
                      models=sorted({r.get("response_model", "") for r in meter.requests}),
                      checks=checks, seconds=elapsed, answer_chars=len(reply), **counts)
        result["passed"] = (result["reason"]=="completed" and not result["error"] and all(checks.values()))
        (directory / "result.json").write_text(json.dumps(result, ensure_ascii=False),encoding="utf8")
        print(json.dumps(result, ensure_ascii=False),flush=True)
        if not counts["usage_complete"] or not counts["successful_requests"] or result["models"] != [model]:
            raise RuntimeError("Missing provider usage or response model mismatch.")


if __name__ == "__main__":
    route = sys.argv[3].split(",")
    if len(route)==1:
        route *= stage_count(sys.argv[2])
    workflow(Path(sys.argv[1]).resolve(), sys.argv[2], route,
             {p: os.environ[p.upper()+"_API_KEY"] for p in set(route)},
             Path(os.environ.get("TF_BENCH_SOURCE",ROOT)).resolve())
