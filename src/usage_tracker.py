"""生产流的已观测用量和请求次数。"""

import json
import time
from dataclasses import dataclass, field, fields

from .session_delta import snapshot_tree


def _token_count(*values) -> int | None:
    return next((v for v in values if type(v) is int and v >= 0), None)


def _numeric_usage(usage: dict) -> dict:
    counts = {}
    for key, value in usage.items():
        if isinstance(value, dict):
            counts[key] = _numeric_usage(value)
        elif type(value) in (int, float):
            counts[key] = value
    return counts


def _display_tokens(value: int | None, complete: bool) -> str:
    if value is None:
        return "—"
    return f"{'' if complete else '≥ '}{value:,}"


@dataclass
class TurnUsage:
    """一个逻辑轮，可发生多次 HTTP 尝试。"""

    turn: int
    timestamp: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    text_tokens: int = 0
    cached_tokens: int = 0
    cache_miss_tokens: int = 0
    commands_executed: int = 0
    tool_calls_traditional: int = 0
    abort_reason: str = ""
    delayed_successes: int | None = None
    usage_reported: bool = False
    end_time: float | None = None
    http_attempts: int | None = None  # 旧快照缺少 HTTP 次数。
    successful_responses: int = 0
    usage_present: bool = False
    input_reported: bool = False
    output_reported: bool = False
    cache_read_reported: bool = False
    cache_write_tokens: int | None = None
    non_cached_input_tokens: int | None = None
    raw_usage: dict = field(default_factory=dict)
    input_complete: bool = False
    usage_final: bool = False
    final_output_observed: bool = False
    usage_incomplete_reason: str = ""

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def effective_input_tokens(self) -> int | None:
        """非缓存输入，包含已报的缓存写入。"""
        return self.non_cached_input_tokens

    def observe_usage(self, usage: dict | None, *, anthropic: bool = False, final: bool = False) -> None:
        if not isinstance(usage, dict) or not usage:
            return
        # 事件携带累计值。后续快照覆盖同名分量，保留省略的分量。
        if not self.usage_present:
            self.raw_usage = {}
        for key, value in _numeric_usage(usage).items():
            if isinstance(value, dict):
                self.raw_usage.setdefault(key, {}).update(value)
            else:
                self.raw_usage[key] = value
        counts = self.raw_usage
        if anthropic:
            final_output = _token_count(usage.get("output_tokens"))
        else:
            final_output = _token_count(usage.get("completion_tokens"), usage.get("output_tokens"), usage.get("output"))
        if anthropic:
            prompt = _token_count(counts.get("input_tokens"))
            cached = _token_count(counts.get("cache_read_input_tokens"))
            cache_write = _token_count(counts.get("cache_creation_input_tokens"))
            if not (prompt or cached or cache_write):
                # Gateways can repeat zero-input placeholders before the stop.
                # Keep the raw frame but never carry its zeros into a real delta.
                if not final or not final_output:
                    return
        # Only the final event's own usage payload proves the final output count;
        # message_start placeholders must not be promoted by finalize_usage().
        if final and final_output is not None:
            self.final_output_observed = True
        self._recompute_usage(anthropic=anthropic, final=final)

    def _recompute_usage(self, *, anthropic: bool, final: bool) -> None:
        counts = self.raw_usage
        if anthropic:
            prompt = _token_count(counts.get("input_tokens"))
            completion = _token_count(counts.get("output_tokens"))
            cached = _token_count(counts.get("cache_read_input_tokens"))
            cache_write = _token_count(counts.get("cache_creation_input_tokens"))
            if not (prompt or cached or cache_write) and not self.final_output_observed:
                # Keep a zero-input placeholder frame unclassified: no output
                # counter is promoted from it, even when finalize_usage() runs.
                if final:
                    self.usage_final = True
                return
            self.cache_write_tokens = cache_write
            self.non_cached_input_tokens = None if prompt is None else prompt + (cache_write or 0)
            self.prompt_tokens = (prompt or 0) + (cached or 0) + (cache_write or 0)
        else:
            prompt = _token_count(counts.get("prompt_tokens"), counts.get("input_tokens"), counts.get("input"))
            completion = _token_count(counts.get("completion_tokens"), counts.get("output_tokens"), counts.get("output"))
            cache_miss = _token_count(counts.get("prompt_cache_miss_tokens"))
            cached = _token_count(
                counts.get("prompt_tokens_details", {}).get("cached_tokens"),
                counts.get("input_tokens_details", {}).get("cached_tokens"),
                counts.get("prompt_cache_hit_tokens"),
                counts.get("cache_read_input_tokens"),
            )
            if prompt is not None:
                if cache_miss is not None and cache_miss > prompt:
                    cache_miss = None
                if cached is not None and cached > prompt:
                    cached = None
                if cache_miss is not None:
                    if cached is None:
                        cached = prompt - cache_miss
                    elif cached + cache_miss != prompt:
                        cached = cache_miss = None
            self.cache_miss_tokens = cache_miss or 0
            self.cache_write_tokens = _token_count(counts.get("cache_creation_input_tokens"))
            self.non_cached_input_tokens = cache_miss
            if self.non_cached_input_tokens is None and prompt is not None and cached is not None:
                self.non_cached_input_tokens = prompt - cached
            self.prompt_tokens = prompt or 0
        self.usage_present = True
        if final:
            self.usage_final = True
        input_complete = prompt is not None
        if anthropic:
            self.input_reported = input_complete or cached is not None or cache_write is not None
            input_complete = input_complete and cached is not None and cache_write is not None
            if (prompt or 0) + (cached or 0) + (cache_write or 0) == 0:
                # message_start placeholders (all-zero input) are not known input.
                input_complete = False
                self.input_reported = False
                self.cache_read_reported = False
                self.non_cached_input_tokens = None
            elif not self.usage_final:
                input_complete = False
        else:
            self.input_reported = input_complete
        if anthropic and not self.usage_final:
            input_complete = False
        self.input_complete = input_complete
        if anthropic:
            # An output placeholder is never reported output until a final event
            # explicitly carries output_tokens.
            self.output_reported = bool(self.usage_final and self.final_output_observed
                                        and completion is not None)
        else:
            self.output_reported = completion is not None
        if not anthropic or (prompt or 0) + (cached or 0) + (cache_write or 0) != 0:
            self.cache_read_reported = cached is not None
        self.cached_tokens = cached or 0
        self.completion_tokens = completion or 0
        self.reasoning_tokens = _token_count(counts.get("completion_tokens_details", {}).get("reasoning_tokens")) or 0
        # A partial stream can report reasoning before the output total.
        self.text_tokens = max(0, self.completion_tokens - self.reasoning_tokens)
        self.usage_reported = bool(final and input_complete and self.final_output_observed)

    def finalize_usage(self, *, anthropic: bool = False) -> None:
        """Finalize pending usage without promoting a message_start output placeholder."""
        if self.usage_final or not self.raw_usage:
            return
        self._recompute_usage(anthropic=anthropic, final=True)

    def to_dict(self) -> dict:
        # Only raw_usage contains mutable (and sometimes nested) mappings.
        values = vars(self)
        data = {name: values[name] for name in _TURN_FIELDS}
        data["raw_usage"] = snapshot_tree(self.raw_usage)
        data["total_tokens"] = self.total_tokens
        return data


_TURN_FIELDS = tuple(item.name for item in fields(TurnUsage))


@dataclass
class RunUsage:
    start_time: float
    end_time: float | None = None
    elapsed: float = 0.0


@dataclass
class SessionUsage:
    """一个会话的累计用量，活跃耗时排除两次 run 之间的等待。"""

    turns: list[TurnUsage] = field(default_factory=list)
    start_time: float = field(default_factory=time.time)
    label: str = ""
    runs: list[RunUsage] = field(default_factory=list)
    _run_clock: float | None = field(default=None, init=False, repr=False)
    _legacy_elapsed: float = field(default=0.0, init=False, repr=False)

    @property
    def total_prompt_tokens(self) -> int:
        return sum(t.prompt_tokens for t in self.turns)

    @property
    def total_completion_tokens(self) -> int:
        return sum(t.completion_tokens for t in self.turns)

    @property
    def total_reasoning_tokens(self) -> int:
        return sum(t.reasoning_tokens for t in self.turns)

    @property
    def total_text_tokens(self) -> int:
        return sum(t.text_tokens for t in self.turns)

    @property
    def total_tokens(self) -> int:
        return self.total_prompt_tokens + self.total_completion_tokens

    @property
    def total_cached_tokens(self) -> int:
        return sum(t.cached_tokens for t in self.turns)

    @property
    def total_effective_input(self) -> int | None:
        values = [t.non_cached_input_tokens for t in self.turns if t.non_cached_input_tokens is not None]
        return sum(values) if values else None

    @property
    def api_calls(self) -> int:
        return sum(t.http_attempts or 0 for t in self.turns)

    @property
    def total_commands(self) -> int:
        return sum(t.commands_executed for t in self.turns)

    @property
    def estimated_saved_api_calls(self) -> int:
        """相对一工具一往返基线估算避免的往返数。"""
        return sum(max(0, t.delayed_successes or 0) for t in self.turns)

    @property
    def estimated_avoided_prompt_tokens(self) -> int:
        return self.totals()["estimated_avoided_prompt_tokens"]

    @property
    def elapsed(self) -> float:
        if self.runs:
            active = 0.0 if self._run_clock is None else time.perf_counter() - self._run_clock
            return self._legacy_elapsed + sum(run.elapsed for run in self.runs) + active
        # 直接调用单轮的入口也记录结束时刻。
        durations = [t.end_time - t.timestamp for t in self.turns if t.timestamp and t.end_time is not None]
        return sum(durations) if durations else self._legacy_elapsed

    @property
    def end_time(self) -> float | None:
        if self.runs:
            return self.runs[-1].end_time
        return self.turns[-1].end_time if self.turns else None

    def start_run(self) -> None:
        if not self.runs:
            self._legacy_elapsed = self.elapsed
        self.runs.append(RunUsage(start_time=time.time()))
        self._run_clock = time.perf_counter()

    def finish_run(self) -> None:
        run = self.runs[-1]
        run.end_time = time.time()
        run.elapsed = time.perf_counter() - self._run_clock
        self._run_clock = None

    def add_turn(self, usage: TurnUsage):
        self.turns.append(usage)

    def totals(self) -> dict:
        tracked = [t for t in self.turns if t.http_attempts is not None]
        successful = [t for t in tracked if t.successful_responses]
        reported = sum(t.usage_reported for t in successful)
        partial = sum(
            t.usage_present and not t.usage_reported
            and (t.input_reported or t.output_reported or t.cache_read_reported or (t.cache_write_tokens or 0) > 0)
            for t in successful
        )
        # Reports and checkpoint totals share these reductions even when
        # the provider omits some counters or the session spans many runs.
        attempts = self.api_calls
        saved = self.estimated_saved_api_calls
        prompt, completion = self.total_prompt_tokens, self.total_completion_tokens
        effective = self.total_effective_input
        unknown = attempts - reported - partial
        legacy = len(self.turns) - len(tracked)
        cache_writes = [t.cache_write_tokens for t in self.turns if t.cache_write_tokens is not None]
        known_inputs = [t for t in self.turns if t.input_complete]
        cache_observed = [
            t for t in known_inputs if t.cache_read_reported and 0 <= t.cached_tokens <= t.prompt_tokens
        ]
        cache_denominator = sum(t.prompt_tokens for t in cache_observed)
        cache_hits = sum(t.cached_tokens for t in cache_observed)
        known_input_tokens = sum(t.prompt_tokens for t in known_inputs)
        return {
            "logical_turns": len(self.turns),
            "api_calls": attempts,
            "successful_responses": sum(t.successful_responses for t in tracked),
            "usage_complete": attempts > 0 and not (partial or unknown or legacy),
            "reported_turns": reported,
            "partial_usage_requests": partial,
            "unknown_usage_requests": unknown,
            "legacy_turns": legacy,
            "input_reported": any(t.input_reported or t.prompt_tokens > 0 for t in self.turns),
            "output_reported": any(t.output_reported or t.completion_tokens > 0 for t in self.turns),
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "reasoning_tokens": self.total_reasoning_tokens,
            "text_tokens": self.total_text_tokens,
            "cached_tokens": self.total_cached_tokens,
            "cache_read_reported": any(t.cache_read_reported or t.cached_tokens > 0 for t in self.turns),
            "cache_hit_tokens": cache_hits,
            "cache_denominator_tokens": cache_denominator,
            "cache_hit_ratio": cache_hits / cache_denominator if cache_denominator else None,
            "cache_observed_turns": len(cache_observed),
            "cache_input_tokens": known_input_tokens,
            "cache_coverage": cache_denominator / known_input_tokens if known_input_tokens else None,
            "cache_write_tokens": sum(cache_writes) if cache_writes else None,
            "non_cached_input_tokens": effective,
            "effective_input": effective,
            "total_tokens": prompt + completion,
            "total_commands": self.total_commands,
            "estimated_saved_api_calls": saved,
            "estimated_avoided_prompt_tokens": int(prompt / attempts * saved) if attempts and saved else 0,
        }

    def _display_usage(self):
        totals = self.totals()
        prompt = totals["prompt_tokens"] if totals["input_reported"] else None
        output = totals["completion_tokens"] if totals["output_reported"] else None
        tokens = totals["total_tokens"] if prompt is not None or output is not None else None
        return totals, totals["usage_complete"], prompt, output, tokens

    def summary(self) -> str:
        totals, complete, prompt, output, tokens = self._display_usage()
        legacy = totals["legacy_turns"]
        lines = [
            f"{'='*60}",
            f"Token 用量报告 — {self.label}",
            f"{'='*60}",
            f"逻辑轮: {totals['logical_turns']}  HTTP 尝试: {totals['api_calls']}  成功响应: {totals['successful_responses']}",
            f"用量完整: {totals['reported_turns']}  部分: {totals['partial_usage_requests']}  缺失: {totals['unknown_usage_requests']}",
            f"ThinkFlow 命令: {totals['total_commands']}  传统 tool_call: {sum(t.tool_calls_traditional for t in self.turns)}",
            f"估算避免往返（一工具一往返）: {totals['estimated_saved_api_calls']}",
            f"{'累计耗时（含旧记录）' if self._legacy_elapsed else '活跃耗时'}: {self.elapsed:.1f}s",
            "",
            f"输入: {_display_tokens(prompt, complete)}",
            f"  已报缓存读取: {_display_tokens(totals['cached_tokens'] if totals['cache_read_reported'] else None, False)}",
            f"  已报缓存写入: {_display_tokens(totals['cache_write_tokens'], False)}",
            f"  已知非缓存输入: {_display_tokens(totals['non_cached_input_tokens'], False)}",
            f"输出: {_display_tokens(output, complete)}",
            f"  已报推理: {_display_tokens(totals['reasoning_tokens'] or None, False)}",
            f"总计: {_display_tokens(tokens, complete)}",
        ]
        if legacy:
            lines.append(f"旧记录 {legacy} 轮缺少 HTTP 尝试与用量完整性记录。")
        lines.append(f"{'='*60}")
        return "\n".join(lines)

    def compact_summary(self) -> str:
        totals, complete, prompt, output, tokens = self._display_usage()
        return (
            f"{self.label:20s} | turns={len(self.turns)} | calls={totals['api_calls']} | cmds={totals['total_commands']} | "
            f"in={_display_tokens(prompt, complete)} | out={_display_tokens(output, complete)} | "
            f"total={_display_tokens(tokens, complete)} | {self.elapsed:.1f}s"
        )

    def per_turn_table(self) -> str:
        lines = [
            f"\n{'='*80}",
            f"逐轮明细 — {self.label}",
            f"{'='*80}",
            f"{'轮':>3} {'尝试':>4} {'输入':>8} {'输出':>8} {'命令':>4} {'原因'}",
            f"{'-'*80}",
        ]
        for t in self.turns:
            prompt = t.prompt_tokens if t.input_reported or t.prompt_tokens > 0 else None
            output = t.completion_tokens if t.output_reported or t.completion_tokens > 0 else None
            complete = t.http_attempts == 1 and t.usage_reported
            attempts = "—" if t.http_attempts is None else str(t.http_attempts)
            reason = t.abort_reason
            if t.usage_incomplete_reason:
                reason = f"{reason} {t.usage_incomplete_reason}".strip()
            lines.append(
                f"{t.turn:>3} {attempts:>4} {_display_tokens(prompt, complete):>8} "
                f"{_display_tokens(output, complete):>8} {t.commands_executed:>4} {reason}"
            )
        return "\n".join(lines)

    def to_dict(self) -> dict:
        runs = [dict(start_time=r.start_time, end_time=r.end_time, elapsed=r.elapsed) for r in self.runs]
        if self._run_clock is not None:
            runs[-1]["elapsed"] = time.perf_counter() - self._run_clock
        return {
            "label": self.label,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "elapsed": self._legacy_elapsed + sum(run["elapsed"] for run in runs) if runs else self.elapsed,
            "legacy_elapsed": self._legacy_elapsed,
            "runs": runs,
            "turns": [t.to_dict() for t in self.turns],
            "totals": self.totals(),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SessionUsage":
        usage = cls(
            start_time=float(data.get("start_time") or time.time()),
            label=str(data.get("label", "") or ""),
            runs=[RunUsage(**item) for item in data.get("runs", [])],
        )
        for item in data.get("turns", []) or []:
            if not isinstance(item, dict):
                continue
            turn = TurnUsage(**{key: value for key, value in item.items() if key in _TURN_FIELDS})
            # Older partial responses subtracted reasoning from an absent total.
            turn.text_tokens = max(0, turn.text_tokens)
            if turn.http_attempts is None and turn.usage_reported:
                turn.usage_present = True
                turn.usage_reported = False
            if "input_complete" not in item and turn.raw_usage:
                raw = turn.raw_usage
                if any(key in raw for key in (
                    "prompt_tokens", "input", "prompt_tokens_details", "input_tokens_details",
                    "prompt_cache_hit_tokens", "prompt_cache_miss_tokens",
                )):
                    turn.observe_usage(raw, final=turn.usage_reported)
                else:
                    # 旧记录没有协议标记；只使用已证实的完整输入。
                    turn.input_complete = turn.usage_reported or all(
                        _token_count(raw.get(key)) is not None
                        for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
                    )
            usage.turns.append(turn)
        # 历史值只到最后一轮开始；旧版也可能已存入负值。
        legacy_elapsed = data.get("legacy_elapsed", 0 if usage.runs else data.get("elapsed", 0))
        usage._legacy_elapsed = max(0.0, float(legacy_elapsed))
        return usage

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, ensure_ascii=False)
