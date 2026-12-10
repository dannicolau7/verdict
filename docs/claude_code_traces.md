# Importing Claude Code transcripts

Claude Code writes a JSONL transcript for every session and subagent under
`~/.claude/projects/<project>/`. Those are real agent runs — real tool calls,
real failures, real recoveries — and they are the cheapest real data most teams
already have.

```bash
verdict import ~/.claude/projects/my-repo/<session>.jsonl --no-llm
verdict trajectory --traces-dir ./traces
```

`--no-llm` matters: trajectory checks are deterministic, so reading a transcript
and scoring tool use costs nothing and calls no model.

## One trace per turn

A turn — what the person asked, and everything the agent did about it — is the
unit an eval scores. A whole session as one trace would merge a dozen unrelated
tasks into one verdict.

Only user records carry a `promptId`; assistant records carry none, so the
importer reads the file in order to tie a tool call to the request that caused
it. A second message inside one turn (an interrupt, a follow-up) starts a new
trace rather than being appended to the old task.

## Unfinished turns are left out

A transcript is usually read while its session is still open, so the last turn
can be a request the agent is still working on. Importing it as a finished run
scores work in progress as a failure.

Measured across 77 real transcripts: **39 of 42** "no final output" findings
were exactly that. The last turn is dropped when it has tool calls and no
answer yet; pass `include_open_turn=True` to `load_any` to keep it, and it
arrives marked `metadata["open_turn"]`.

## What a transcript does not know

- **`expected_behavior` is empty.** No transcript records what the agent was
  *supposed* to do. A guess here would be scored as though a person had written
  it, so the field is left blank and `verdict review` is where a person fills it
  in.
- **`tools_available` is usually empty.** Transcripts record `{"tools": ["*"]}`
  — "everything this build has", not a list. Building the list from the calls
  the agent happened to make would make the unknown-tool check pass vacuously,
  so it stays empty and the check stays quiet. When a transcript does name
  specific tools, they are kept.

## Tool results are truncated

A tool result can be a whole file the agent read. Results are capped at 4,000
characters with a marker, so a trace stays something you can judge a step by
rather than a copy of a repository.

## Privacy

A real transcript holds whatever the agent read: source, paths, command output,
and any credential that happened to be on screen. Importing one puts that
content into AgentTrace files. **Keep imported traces where you would keep the
transcript itself, and don't commit them.** Every fixture in Verdict's own tests
for this importer is synthetic for that reason.

## What this found

Run against 77 real transcripts — 403 traces, 251 with tool calls:

| | |
| --- | ---: |
| Runs failing their trajectory checks | 6 (2.4%) |
| Warnings | 45 |

The six failures are genuine: two agents killed by a usage limit mid-run, one
command denied by a permission classifier whose final answer never mentioned
it, and three turns that ended with nothing.

Getting there found two defects, both only visible on real data:

1. **`error_swallowed` fired on recovery.** An agent whose `WebFetch` failed,
   who then used `WebSearch` and answered correctly, was reported as having
   swallowed an error. 54 of 61 findings were this. It is now
   `error_worked_around`, a warning.
2. **Open turns were scored as failures.** Fixed in the importer, above.

Before those fixes: 20% of runs failed. After: 2.4%.
