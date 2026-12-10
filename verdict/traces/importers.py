"""Read production traces into AgentTraces: Verdict JSON, JSONL, OTel, LangSmith, Claude Code.

    load_any(path, fmt="auto") -> (format, list[AgentTrace])

Formats
    verdict    AgentTrace JSON file or a directory of them
    jsonl      one object per line: input/prompt/question, output/response/answer,
               optional tool_calls (name, arguments, result, error), id, agent
    otel       OTLP/JSON export ({"resourceSpans": [...]}, one object or one per line),
               GenAI (gen_ai.*) or OpenInference (input.value, tool.name, …) attributes
    langsmith  run export: JSON array or JSONL of runs with run_type, inputs, outputs,
               trace_id and parent_run_id
    claude_code  a Claude Code session transcript (~/.claude/projects/**/*.jsonl):
               one trace per user turn, with the tool calls and results it caused

Only the standard library is used; nothing here calls a network service.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from verdict.models.trace_schemas import AgentTrace, TraceStep

FORMATS = ("verdict", "jsonl", "otel", "langsmith", "claude_code")


class TraceImportError(ValueError):
    """Raised when a trace file cannot be read as the requested format."""


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _text(value: Any) -> str | None:
    """Best-effort text from strings, chat messages, or common wrapper dicts."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        # chat messages: prefer the last user message, else the last message
        msgs = [m for m in value if isinstance(m, dict)]
        users = [m for m in msgs if m.get("role") in ("user", "human")]
        if users or msgs:
            pick = (users or msgs)[-1]
            return _text(pick.get("content") if "content" in pick else pick)
        return " ".join(t for t in (_text(v) for v in value) if t)
    if isinstance(value, dict):
        for key in ("content", "text", "input", "question", "query", "prompt", "output",
                    "answer", "response", "result", "messages", "generations"):
            if key in value:
                return _text(value[key])
        return json.dumps(value, sort_keys=True)
    return str(value)


def _first(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def _maybe_json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, ValueError):
            return value
    return value


def _args(value: Any) -> dict[str, Any]:
    value = _maybe_json(value)
    if isinstance(value, dict):
        return value
    return {} if value is None else {"input": value}


def _read_records(path: Path) -> list[Any]:
    text = path.read_text(encoding="utf-8")
    stripped = text.lstrip()
    if stripped.startswith("["):
        data = json.loads(text)
        return data if isinstance(data, list) else [data]
    if stripped.startswith("{"):
        try:
            return [json.loads(text)]
        except json.JSONDecodeError:
            pass  # not a single object: fall through to JSONL
    out = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        s = line.strip()
        if s and not s.startswith("#"):
            try:
                out.append(json.loads(s))
            except json.JSONDecodeError as exc:
                raise TraceImportError(f"{path}:{lineno}: invalid JSON: {exc}") from exc
    return out


def _build(
    trace_id: str,
    agent: str,
    task: str | None,
    steps: list[TraceStep],
    output: str | None,
    error: str | None = None,
    tools: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
) -> AgentTrace:
    if output is not None and not any(s.step_type == "final_answer" for s in steps):
        steps = steps + [TraceStep(step_id=len(steps), step_type="final_answer", llm_output=output)]
    return AgentTrace(
        trace_id=trace_id,
        agent_name=agent or "unknown",
        task=task or "",
        expected_behavior="",
        tools_available=tools or sorted({s.tool_name for s in steps if s.tool_name}),
        steps=steps,
        final_output=output,
        error=error,
        metadata=metadata or {},
    )


# ---------------------------------------------------------------------------
# Generic JSONL
# ---------------------------------------------------------------------------


def _from_jsonl(records: list[Any], path: Path) -> list[AgentTrace]:
    traces = []
    for i, r in enumerate(records):
        if not isinstance(r, dict):
            raise TraceImportError(f"{path}: record {i} is not an object")
        task = _text(_first(r, "input", "prompt", "question", "query", "messages", "inputs"))
        output = _text(_first(r, "output", "response", "answer", "completion", "outputs"))
        if task is None:
            raise TraceImportError(f"{path}: record {i} has no input/prompt/question")
        steps = []
        for j, c in enumerate(_first(r, "tool_calls", "steps", "tools") or []):
            if not isinstance(c, dict):
                continue
            steps.append(TraceStep(
                step_id=j,
                step_type="tool_call",
                tool_name=str(_first(c, "name", "tool", "tool_name") or "tool"),
                tool_arguments=_args(_first(c, "arguments", "args", "input", "parameters")),
                tool_result=_text(_first(c, "result", "output")),
                error=_text(c.get("error")),
            ))
        traces.append(_build(
            str(_first(r, "id", "trace_id", "run_id") or f"{path.stem}-{i + 1}"),
            str(_first(r, "agent", "agent_name", "app") or path.stem),
            task, steps, output, _text(r.get("error")),
            metadata={k: v for k, v in r.items() if k in ("tags", "user_feedback", "score")},
        ))
    return traces


# ---------------------------------------------------------------------------
# Claude Code session transcripts
# ---------------------------------------------------------------------------
#
# A transcript lives at ~/.claude/projects/<slug>/<session>.jsonl, with subagent
# runs under <session>/subagents/. Each line is one record:
#
#   {"type": "user"|"assistant"|"attachment", "uuid": …, "promptId": …,
#    "message": {"role": …, "content": [...]}, "isMeta": true?, …}
#
# Tool calls are ``tool_use`` blocks on assistant messages; their results come
# back as ``tool_result`` blocks on the following user message.
#
# One trace per user turn. A turn is a task — what the person asked and
# everything the agent did about it — which is the unit an eval scores. A whole
# session as one trace would merge a dozen unrelated tasks into one verdict.
#
# Privacy: a real transcript holds whatever the agent read — source, paths,
# command output, credentials that happened to be on screen. Importing one puts
# that content into AgentTrace files. Keep imported traces where you would keep
# the transcript itself, and never commit them.

# Harness bookkeeping, not the person's words.
_CC_SKIP_TYPES = frozenset({"attachment", "system", "summary"})

# A tool result can be the whole of a file the agent read. Keep enough to judge
# the step by, not enough to copy a repository into a trace.
_CC_RESULT_LIMIT = 4000


def _cc_blocks(record: dict[str, Any]) -> list[dict[str, Any]]:
    message = record.get("message")
    if not isinstance(message, dict):
        return []
    content = message.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict)]


def _cc_text(value: Any, limit: int | None = None) -> str | None:
    """Flatten a Claude Code content value to text, optionally truncated."""
    if value is None:
        return None
    if isinstance(value, str):
        out = value
    elif isinstance(value, list):
        parts = []
        for b in value:
            if isinstance(b, dict):
                if b.get("type") == "text" and isinstance(b.get("text"), str):
                    parts.append(b["text"])
                elif b.get("type") == "image":
                    parts.append("[image]")
            elif isinstance(b, str):
                parts.append(b)
        out = "\n".join(parts)
    else:
        out = json.dumps(value, default=str)
    if limit is not None and len(out) > limit:
        kept = out[:limit]
        return f"{kept}\n… [{len(out) - limit} more characters, truncated on import]"
    return out


def _cc_tools_available(record: dict[str, Any]) -> list[str] | None:
    """The tools this turn was offered, when the transcript actually says.

    ``{"tools": ["*"]}`` means "everything this build has" — a wildcard, not a
    list. Returning None for it leaves ``tools_available`` empty, so the
    unknown-tool check stays quiet rather than passing vacuously against a list
    built from the calls the agent happened to make.
    """
    limits = record.get("toolLimits")
    if not isinstance(limits, dict):
        return None
    tools = limits.get("tools")
    if not isinstance(tools, list):
        return None
    names = [t for t in tools if isinstance(t, str) and t != "*"]
    return names or None


def _from_claude_code(
    records: list[Any], path: Path, include_open_turn: bool = False
) -> list[AgentTrace]:
    turns: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    pending: dict[str, str] = {}  # tool_use id -> turn key
    fallback_key = path.stem

    def turn(key: str) -> dict[str, Any]:
        if key not in turns:
            turns[key] = {"task": None, "steps": [], "output": None, "tools": None}
            order.append(key)
        return turns[key]

    # Only user records carry promptId; assistant records carry none and belong
    # to whichever turn is open. Reading the file in order is the only way to
    # put a tool call in the same trace as the request that caused it.
    current = fallback_key

    for record in records:
        if not isinstance(record, dict):
            continue
        kind = record.get("type")
        if kind in _CC_SKIP_TYPES:
            continue
        key = str(record.get("promptId") or record.get("agentId") or current)

        if kind == "user":
            blocks = _cc_blocks(record)
            results = [b for b in blocks if b.get("type") == "tool_result"]
            if results:
                # A tool result belongs to the turn that made the call, which is
                # not always the turn this record is filed under.
                for block in results:
                    owner = pending.pop(str(block.get("tool_use_id")), key)
                    entry = turn(owner)
                    text = _cc_text(block.get("content"), _CC_RESULT_LIMIT)
                    entry["steps"].append(TraceStep(
                        step_id=len(entry["steps"]),
                        step_type="tool_result",
                        tool_name=_cc_tool_name(entry, block.get("tool_use_id")),
                        tool_result=text,
                        error=text if block.get("is_error") else None,
                    ))
                continue
            if record.get("isMeta"):
                continue  # a system reminder, not the person
            text = _cc_text(record.get("message", {}).get("content"))
            if not (text or "").strip():
                continue
            current = key
            entry = turn(key)
            if entry["task"] is None:
                entry["task"] = text
                entry["tools"] = _cc_tools_available(record)
            else:
                # The person spoke again inside the same promptId (an interrupt
                # or a follow-up). It is a new task, not a footnote to the old.
                current = f"{key}+{len(order)}"
                follow = turn(current)
                follow["task"] = text
                follow["tools"] = entry["tools"]
            continue

        if kind != "assistant":
            continue

        entry = turn(current)
        for block in _cc_blocks(record):
            if block.get("type") == "tool_use":
                pending[str(block.get("id"))] = current
                args = block.get("input")
                entry["steps"].append(TraceStep(
                    step_id=len(entry["steps"]),
                    step_type="tool_call",
                    tool_name=str(block.get("name") or "tool"),
                    tool_arguments=args if isinstance(args, dict) else {},
                    metadata={"tool_use_id": str(block.get("id"))},
                ))
            elif block.get("type") == "text" and isinstance(block.get("text"), str):
                if block["text"].strip():
                    entry["output"] = block["text"]

    traces = []
    for i, key in enumerate(order):
        entry = turns[key]
        if entry["task"] is None and not entry["steps"]:
            continue
        # A transcript is usually read while its session is still open, so the
        # last turn can be a request the agent is still working on. Measured on
        # 77 real transcripts: 39 of 42 "no final output" findings were exactly
        # that. Importing one as a finished run scores work in progress as a
        # failure, so it is left out unless asked for.
        open_turn = (
            i == len(order) - 1 and entry["output"] is None and bool(entry["steps"])
        )
        if open_turn and not include_open_turn:
            continue
        steps = entry["steps"]
        if entry["output"] is not None:
            # Same shape the other importers produce, via _build.
            steps = steps + [TraceStep(
                step_id=len(steps), step_type="final_answer", llm_output=entry["output"]
            )]
        traces.append(AgentTrace(
            trace_id=f"{path.stem}-{key}" if key != fallback_key else f"{path.stem}-{i + 1}",
            agent_name="claude-code",
            task=entry["task"] or "",
            # Not recorded anywhere in a transcript. Left empty on purpose: a
            # guess here would be scored as though someone had written it.
            expected_behavior="",
            tools_available=entry["tools"] or [],
            steps=steps,
            final_output=entry["output"],
            metadata={
                "source": "claude_code",
                "prompt_id": key,
                "file": path.name,
                **({"open_turn": True} if open_turn else {}),
            },
        ))
    if not traces:
        raise TraceImportError(
            f"{path}: no finished user turns found"
            + ("" if include_open_turn else " (the only turn may still be running)")
        )
    return traces


def _cc_tool_name(entry: dict[str, Any], tool_use_id: Any) -> str | None:
    """The name of the call a result belongs to, by its tool_use id."""
    wanted = str(tool_use_id)
    for step in reversed(entry["steps"]):
        if step.step_type == "tool_call" and step.metadata.get("tool_use_id") == wanted:
            name: str | None = step.tool_name
            return name
    return None


# ---------------------------------------------------------------------------
# OpenTelemetry (OTLP/JSON)
# ---------------------------------------------------------------------------


def _otel_value(v: dict[str, Any]) -> Any:
    for key in ("stringValue", "boolValue", "doubleValue"):
        if key in v:
            return v[key]
    if "intValue" in v:
        return int(v["intValue"])
    if "arrayValue" in v:
        return [_otel_value(x) for x in v["arrayValue"].get("values", [])]
    if "kvlistValue" in v:
        return {kv["key"]: _otel_value(kv.get("value", {})) for kv in v["kvlistValue"].get("values", [])}
    return None


def _attrs(items: list[dict[str, Any]] | None) -> dict[str, Any]:
    return {a["key"]: _otel_value(a.get("value", {})) for a in items or [] if "key" in a}


_IN = ("gen_ai.prompt", "gen_ai.input.messages", "input.value", "llm.input_messages")
_OUT = ("gen_ai.completion", "gen_ai.output.messages", "output.value", "llm.output_messages")


def _from_otel(records: list[Any], path: Path) -> list[AgentTrace]:
    spans: dict[str, list[dict[str, Any]]] = defaultdict(list)
    service: dict[str, str] = {}
    for rec in records:
        if not isinstance(rec, dict) or "resourceSpans" not in rec:
            raise TraceImportError(f"{path}: expected OTLP/JSON with 'resourceSpans'")
        for rs in rec["resourceSpans"]:
            res = _attrs(rs.get("resource", {}).get("attributes"))
            for ss in rs.get("scopeSpans", rs.get("instrumentationLibrarySpans", [])):
                for sp in ss.get("spans", []):
                    sp = {**sp, "_attrs": _attrs(sp.get("attributes"))}
                    spans[sp["traceId"]].append(sp)
                    service.setdefault(sp["traceId"], str(res.get("service.name", path.stem)))

    traces = []
    for tid, group in spans.items():
        group.sort(key=lambda s: int(s.get("startTimeUnixNano", 0)))
        root = next((s for s in group if not s.get("parentSpanId")), group[0])
        ra = root["_attrs"]
        task = _text(_maybe_json(_first(ra, *_IN)))
        output = _text(_maybe_json(_first(ra, *_OUT)))
        steps: list[TraceStep] = []
        for sp in group:
            a = sp["_attrs"]
            tool = a.get("gen_ai.tool.name") or a.get("tool.name")
            if tool is None and str(sp.get("name", "")).startswith("execute_tool "):
                tool = sp["name"].split(" ", 1)[1]
            status = sp.get("status", {})
            err = status.get("message") or ("error" if status.get("code") in (2, "STATUS_CODE_ERROR") else None)
            dur = (int(sp.get("endTimeUnixNano", 0)) - int(sp.get("startTimeUnixNano", 0))) / 1e6
            if tool:
                steps.append(TraceStep(
                    step_id=len(steps), step_type="tool_call", tool_name=str(tool),
                    tool_arguments=_args(_first(a, "gen_ai.tool.call.arguments", "tool.parameters", "input.value")),
                    tool_result=_text(_maybe_json(_first(a, "gen_ai.tool.call.result", "output.value"))),
                    error=err, latency_ms=max(dur, 0.0),
                ))
            elif sp is not root and _first(a, *_IN, *_OUT) is not None:
                if task is None:
                    task = _text(_maybe_json(_first(a, *_IN)))
                steps.append(TraceStep(
                    step_id=len(steps), step_type="llm_call",
                    llm_input=_text(_maybe_json(_first(a, *_IN))),
                    llm_output=_text(_maybe_json(_first(a, *_OUT))),
                    error=err, latency_ms=max(dur, 0.0),
                ))
        if output is None:
            outs = [s.llm_output for s in steps if s.step_type == "llm_call" and s.llm_output]
            output = outs[-1] if outs else None
        rs_ = root.get("status", {})
        root_err = rs_.get("message") if rs_.get("code") in (2, "STATUS_CODE_ERROR") else None
        traces.append(_build(tid, service.get(tid, path.stem), task, steps, output, root_err))
    return traces


# ---------------------------------------------------------------------------
# LangSmith run export
# ---------------------------------------------------------------------------


def _from_langsmith(records: list[Any], path: Path) -> list[AgentTrace]:
    runs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        if not isinstance(r, dict) or "run_type" not in r:
            raise TraceImportError(f"{path}: expected LangSmith runs with 'run_type'")
        runs[str(r.get("trace_id") or r.get("id"))].append(r)

    traces = []
    for tid, group in runs.items():
        group.sort(key=lambda r: str(r.get("start_time") or ""))
        root = next((r for r in group if not r.get("parent_run_id")), group[0])
        steps = [
            TraceStep(
                step_id=i, step_type="tool_call", tool_name=str(r.get("name") or "tool"),
                tool_arguments=_args(_maybe_json((r.get("inputs") or {}).get("input", r.get("inputs")))),
                tool_result=_text((r.get("outputs") or {}).get("output", r.get("outputs"))),
                error=r.get("error"),
            )
            for i, r in enumerate(x for x in group if x.get("run_type") == "tool")
        ]
        feedback = root.get("feedback_stats") or root.get("feedback")
        traces.append(_build(
            tid, str(root.get("name") or path.stem),
            _text(root.get("inputs")), steps, _text(root.get("outputs")), root.get("error"),
            metadata={"feedback": feedback} if feedback else None,
        ))
    return traces


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def detect_format(path: Path, records: list[Any] | None = None) -> str:
    if path.is_dir():
        return "verdict"
    records = _read_records(path) if records is None else records
    head = next((r for r in records if isinstance(r, dict)), {})
    if "resourceSpans" in head:
        return "otel"
    if "run_type" in head:
        return "langsmith"
    if "steps" in head and "task" in head:
        return "verdict"
    if "sessionId" in head and "uuid" in head and "type" in head:
        return "claude_code"
    return "jsonl"


def load_any(
    path: str | Path, fmt: str = "auto", include_open_turn: bool = False
) -> tuple[str, list[AgentTrace]]:
    """Read traces from ``path``.

    include_open_turn: keep a Claude Code transcript's last turn even when it
    has tool calls and no answer yet, i.e. the session was still working when
    the file was read. Off by default: that turn is unfinished, not failed.
    """
    p = Path(path)
    if not p.exists():
        raise TraceImportError(f"not found: {p}")
    if fmt not in ("auto", *FORMATS):
        raise TraceImportError(f"unknown format {fmt!r}; use one of auto, {', '.join(FORMATS)}")
    try:
        records = None if p.is_dir() else _read_records(p)
    except json.JSONDecodeError as exc:
        raise TraceImportError(f"{p}: invalid JSON: {exc}") from exc
    fmt = detect_format(p, records) if fmt == "auto" else fmt
    if fmt == "verdict":
        from verdict.adapters.trace_ingestor import load_traces

        try:
            if p.is_dir():
                return fmt, load_traces(p)
            return fmt, [AgentTrace(**r) for r in records or []]
        except (ValueError, TypeError) as exc:
            raise TraceImportError(f"{p}: not valid AgentTrace JSON: {exc}") from exc
    assert records is not None
    parser = {
        "jsonl": _from_jsonl,
        "otel": _from_otel,
        "langsmith": _from_langsmith,
        "claude_code": _from_claude_code,
    }[fmt]
    try:
        if fmt == "claude_code":
            traces = _from_claude_code(records, p, include_open_turn)
        else:
            traces = parser(records, p)
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, TraceImportError):
            raise
        raise TraceImportError(f"{p}: could not read as {fmt}: {exc}") from exc
    if not traces:
        raise TraceImportError(f"{p}: no traces found")
    return fmt, traces
