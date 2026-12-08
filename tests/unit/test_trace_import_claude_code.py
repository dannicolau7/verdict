"""Reading a Claude Code session transcript as AgentTraces.

Every fixture here is synthetic. A real transcript holds whatever the agent
read — source, paths, command output — and none of that belongs in a test file.
"""

from __future__ import annotations

import json

import pytest

from verdict.traces.importers import TraceImportError, detect_format, load_any


def _write(tmp_path, records, name="session.jsonl"):
    path = tmp_path / name
    path.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
    return path


def _user(text, prompt_id="p1", **extra):
    return {
        "type": "user",
        "uuid": f"u-{prompt_id}",
        "sessionId": "s1",
        "promptId": prompt_id,
        "message": {"role": "user", "content": text},
        **extra,
    }


def _assistant(blocks):
    # Assistant records carry no promptId — the importer has to infer the turn.
    return {
        "type": "assistant",
        "uuid": "a-1",
        "sessionId": "s1",
        "message": {"role": "assistant", "content": blocks},
    }


def _call(tool, args, call_id="t1"):
    return {"type": "tool_use", "id": call_id, "name": tool, "input": args}


def _result(content, call_id="t1", is_error=False):
    return {
        "type": "user",
        "uuid": f"r-{call_id}",
        "sessionId": "s1",
        "promptId": "p1",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": call_id,
                    "content": content,
                    **({"is_error": True} if is_error else {}),
                }
            ],
        },
    }


def _text(s):
    return {"type": "text", "text": s}


def _finished_turn(prompt="Count the files", answer="There are 12."):
    return [
        _user(prompt),
        _assistant([_call("Bash", {"command": "ls | wc -l"})]),
        _result("12"),
        _assistant([_text(answer)]),
    ]


# --------------------------------------------------------------------------- #
# Detection                                                                     #
# --------------------------------------------------------------------------- #


def test_a_transcript_is_detected_without_being_told(tmp_path):
    path = _write(tmp_path, _finished_turn())
    fmt, traces = load_any(path)

    assert fmt == "claude_code"
    assert len(traces) == 1


def test_a_plain_jsonl_log_is_still_read_as_jsonl(tmp_path):
    path = _write(tmp_path, [{"prompt": "hi", "response": "hello"}])

    assert detect_format(path) == "jsonl"


def test_a_workflow_journal_is_not_mistaken_for_a_transcript(tmp_path):
    # Real files that sit beside transcripts and are not transcripts.
    path = _write(tmp_path, [{"type": "started", "run": 1}], name="journal.jsonl")

    assert detect_format(path) != "claude_code"


# --------------------------------------------------------------------------- #
# One trace per turn                                                            #
# --------------------------------------------------------------------------- #


def test_the_task_is_what_the_person_asked(tmp_path):
    path = _write(tmp_path, _finished_turn(prompt="Count the files"))
    _, traces = load_any(path)

    assert traces[0].task == "Count the files"
    assert traces[0].final_output == "There are 12."
    assert traces[0].agent_name == "claude-code"


def test_a_tool_call_lands_in_the_same_trace_as_the_request_that_caused_it(tmp_path):
    """Assistant records carry no promptId; only file order ties them to a turn."""
    path = _write(tmp_path, _finished_turn())
    _, traces = load_any(path)

    steps = traces[0].steps
    assert [s.step_type for s in steps] == ["tool_call", "tool_result", "final_answer"]
    assert steps[0].tool_name == "Bash"
    assert steps[0].tool_arguments == {"command": "ls | wc -l"}


def test_a_result_is_matched_to_its_call_by_id(tmp_path):
    records = [
        _user("Do two things"),
        _assistant([_call("Read", {"p": "a"}, "c1"), _call("Bash", {"command": "ls"}, "c2")]),
        _result("contents of a", "c1"),
        _result("a  b  c", "c2"),
        _assistant([_text("Done.")]),
    ]
    _, traces = load_any(_write(tmp_path, records))

    results = [s for s in traces[0].steps if s.step_type == "tool_result"]
    assert [(s.tool_name, s.tool_result) for s in results] == [
        ("Read", "contents of a"),
        ("Bash", "a  b  c"),
    ]


def test_two_turns_become_two_traces(tmp_path):
    records = _finished_turn("First question", "First answer") + [
        _user("Second question", prompt_id="p2"),
        _assistant([_text("Second answer")]),
    ]
    _, traces = load_any(_write(tmp_path, records))

    assert [t.task for t in traces] == ["First question", "Second question"]
    assert [t.final_output for t in traces] == ["First answer", "Second answer"]


def test_a_second_message_inside_one_turn_is_its_own_task(tmp_path):
    """An interrupt is a new request, not a footnote to the previous one."""
    records = [
        _user("Start the build"),
        _assistant([_call("Bash", {"command": "make"})]),
        _result("ok"),
        _user("Actually, stop"),
        _assistant([_text("Stopped.")]),
    ]
    _, traces = load_any(_write(tmp_path, records))

    assert [t.task for t in traces] == ["Start the build", "Actually, stop"]


def test_system_reminders_are_not_read_as_the_persons_words(tmp_path):
    records = [
        _user("<system-reminder>be careful</system-reminder>", isMeta=True),
        *_finished_turn("The real question", "The real answer"),
    ]
    _, traces = load_any(_write(tmp_path, records))

    assert len(traces) == 1
    assert traces[0].task == "The real question"


def test_attachments_are_skipped(tmp_path):
    records = [
        {"type": "attachment", "uuid": "x", "sessionId": "s1", "attachment": {"a": 1}},
        *_finished_turn(),
    ]
    _, traces = load_any(_write(tmp_path, records))

    assert len(traces) == 1


# --------------------------------------------------------------------------- #
# A session still running                                                      #
# --------------------------------------------------------------------------- #


def test_the_last_turn_is_dropped_while_the_agent_is_still_working(tmp_path):
    """Unfinished is not failed. Scoring work in progress invents failures."""
    records = _finished_turn("Done question", "Done answer") + [
        _user("Still working on this", prompt_id="p2"),
        _assistant([_call("Bash", {"command": "sleep 1"})]),
        _result("", "t1"),
    ]
    _, traces = load_any(_write(tmp_path, records))

    assert [t.task for t in traces] == ["Done question"]


def test_the_open_turn_is_kept_when_asked_for_and_marked(tmp_path):
    records = _finished_turn("Done question", "Done answer") + [
        _user("Still working on this", prompt_id="p2"),
        _assistant([_call("Bash", {"command": "sleep 1"})]),
    ]
    _, traces = load_any(_write(tmp_path, records), include_open_turn=True)

    assert [t.task for t in traces] == ["Done question", "Still working on this"]
    assert traces[1].metadata["open_turn"] is True
    assert "open_turn" not in traces[0].metadata


def test_a_turn_that_answered_without_tools_is_not_an_open_turn(tmp_path):
    records = [_user("Hello"), _assistant([_text("Hi.")])]
    _, traces = load_any(_write(tmp_path, records))

    assert len(traces) == 1


def test_a_transcript_of_only_unfinished_work_says_so(tmp_path):
    records = [_user("Go"), _assistant([_call("Bash", {"command": "sleep 1"})])]

    with pytest.raises(TraceImportError, match="still be running"):
        load_any(_write(tmp_path, records))


# --------------------------------------------------------------------------- #
# What the transcript does and does not know                                   #
# --------------------------------------------------------------------------- #


def test_a_wildcard_tool_list_is_not_treated_as_a_list_of_tools(tmp_path):
    """`{"tools": ["*"]}` says "everything this build has", which is not a list."""
    records = _finished_turn()
    records[0]["toolLimits"] = {"tools": ["*"]}
    _, traces = load_any(_write(tmp_path, records))

    # Empty, so the unknown-tool check stays quiet rather than passing against
    # a list built from the calls the agent happened to make.
    assert traces[0].tools_available == []


def test_a_real_tool_list_is_kept(tmp_path):
    records = _finished_turn()
    records[0]["toolLimits"] = {"tools": ["Bash", "Read"]}
    _, traces = load_any(_write(tmp_path, records))

    assert traces[0].tools_available == ["Bash", "Read"]


def test_expected_behaviour_is_left_empty_because_it_was_never_recorded(tmp_path):
    _, traces = load_any(_write(tmp_path, _finished_turn()))

    assert traces[0].expected_behavior == ""


def test_a_tool_error_is_recorded_as_an_error(tmp_path):
    records = [
        _user("Fetch it"),
        _assistant([_call("WebFetch", {"url": "https://example.invalid"})]),
        _result("getaddrinfo ENOTFOUND", is_error=True),
        _assistant([_text("That host does not resolve.")]),
    ]
    _, traces = load_any(_write(tmp_path, records))

    result = next(s for s in traces[0].steps if s.step_type == "tool_result")
    assert result.error == "getaddrinfo ENOTFOUND"


def test_a_huge_tool_result_is_truncated_rather_than_copied_whole(tmp_path):
    records = [
        _user("Read the file"),
        _assistant([_call("Read", {"path": "big.txt"})]),
        _result("x" * 50_000),
        _assistant([_text("Read it.")]),
    ]
    _, traces = load_any(_write(tmp_path, records))

    result = next(s for s in traces[0].steps if s.step_type == "tool_result")
    assert len(result.tool_result) < 5_000
    assert "truncated on import" in result.tool_result


def test_an_image_result_does_not_break_the_import(tmp_path):
    records = [
        _user("Screenshot it"),
        _assistant([_call("Bash", {"command": "shot"})]),
        _result([{"type": "image", "source": {"data": "…"}}, {"type": "text", "text": "saved"}]),
        _assistant([_text("Done.")]),
    ]
    _, traces = load_any(_write(tmp_path, records))

    result = next(s for s in traces[0].steps if s.step_type == "tool_result")
    assert "[image]" in result.tool_result
    assert "saved" in result.tool_result
