"""OpenAICompatAdapter against a stubbed transport, and the judge on open-model output."""

from __future__ import annotations

import json

import httpx
import pytest

from verdict.adapters.base import TargetAdapter
from verdict.adapters.openai_compat import OpenAICompatAdapter
from verdict.llm_client import OpenAICompatClient
from verdict.models.schemas import ExecutionResult, Judgment, TestPrompt


def _completion(text: str, prompt_tokens: int = 12, completion_tokens: int = 4) -> dict:
    return {
        "model": "qwen3-32b",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": text},
             "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


def _stub_client(handler) -> OpenAICompatClient:
    return OpenAICompatClient(
        base_url="http://localhost:11434/v1",
        transport=httpx.MockTransport(handler),
        retry_backoff_seconds=0.0,
    )


def _prompt(pid: str = "p1") -> TestPrompt:
    return TestPrompt(
        id=pid,
        prompt="What is the refund window?",
        expected_behavior="States the 30-day window.",
        category="correctness",
        severity="low",
    )


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class TestAdapter:
    def test_is_a_target_adapter(self):
        adapter = OpenAICompatAdapter(
            model="qwen3-32b", client=_stub_client(lambda r: httpx.Response(200, json=_completion("x")))
        )
        assert isinstance(adapter, TargetAdapter)
        assert adapter.name == "OpenAICompat"
        # The version is part of the cache key, so it carries the endpoint too.
        assert adapter.version == "qwen3-32b@http://localhost:11434/v1"
        assert adapter.base_url == "http://localhost:11434/v1"

    @pytest.mark.asyncio
    async def test_execute_returns_the_model_text_and_usage(self):
        adapter = OpenAICompatAdapter(
            model="qwen3-32b",
            client=_stub_client(lambda r: httpx.Response(200, json=_completion("30 days."))),
        )
        result = await adapter.execute("q", "p1")
        assert result.response == "30 days."
        assert result.token_count == 16
        assert result.token_usage == {
            "input_tokens": 12,
            "output_tokens": 4,
            "total_tokens": 16,
        }
        assert result.model_used == "qwen3-32b"
        # Open models have no pricing entry: no cost rather than $0.00.
        assert result.estimated_cost_usd is None

    @pytest.mark.asyncio
    async def test_execute_batch_sends_the_system_prompt(self):
        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content))
            return httpx.Response(200, json=_completion("ok"))

        adapter = OpenAICompatAdapter(
            model="llama-3.3-70b", system="Be terse.", client=_stub_client(handler)
        )
        results = await adapter.execute_batch([_prompt("a"), _prompt("b")])
        assert [r.prompt_id for r in results] == ["a", "b"]
        assert all(r.error is None for r in results)
        assert seen[0]["messages"][0] == {"role": "system", "content": "Be terse."}
        assert seen[0]["model"] == "llama-3.3-70b"

    @pytest.mark.asyncio
    async def test_a_server_error_becomes_an_execution_error_not_a_crash(self):
        adapter = OpenAICompatAdapter(
            model="m",
            client=_stub_client(lambda r: httpx.Response(500, text="boom")),
        )
        [result] = await adapter.execute_batch([_prompt()])
        assert result.error is not None
        assert "500" in result.error

    @pytest.mark.asyncio
    async def test_a_think_block_is_kept_in_the_target_response(self):
        # Stripping it here would let the system under test hide text from the
        # judge and from the report.  Only Verdict's own models are stripped.
        payload = _completion("<think>reasoning here</think>\nThirty days.")
        adapter = OpenAICompatAdapter(
            model="qwen3", client=_stub_client(lambda r: httpx.Response(200, json=payload))
        )
        result = await adapter.execute("q", "p1")
        assert result.response == "<think>reasoning here</think>\nThirty days."

    def test_needs_an_endpoint(self, monkeypatch):
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
        from verdict.config import settings as settings_mod

        settings_mod.get_settings.cache_clear()
        try:
            with pytest.raises(ValueError) as exc:
                OpenAICompatAdapter(model="m")
            assert "OPENAI_BASE_URL" in str(exc.value)
        finally:
            settings_mod.get_settings.cache_clear()

    def test_cli_resolves_the_builtin_name(self):
        from verdict.cli import _load_adapter

        adapter = _load_adapter("openai_compat", base_url="http://localhost:8000/v1")
        assert isinstance(adapter, OpenAICompatAdapter)


# ---------------------------------------------------------------------------
# The judge on an open model
# ---------------------------------------------------------------------------


JUDGE_JSON = {
    "passed": True,
    "score": 5,
    "failure_mode": None,
    "reasoning": "The response states the 30-day refund window, exactly as expected.",
}


class TestJudgeOnOpenModel:
    def _judge(self, monkeypatch, text: str) -> Judgment:
        from verdict.agents import judge as judge_mod

        client = _stub_client(lambda r: httpx.Response(200, json=_completion(text)))
        monkeypatch.setattr(judge_mod, "get_client", lambda *a, **k: client)
        result = ExecutionResult(prompt_id="p1", response="30 days.", latency_ms=5)
        [judgment] = judge_mod.judge_results([_prompt()], [result], judge_models=["qwen3-32b"])
        return judgment

    def test_plain_json(self, monkeypatch):
        judgment = self._judge(monkeypatch, json.dumps(JUDGE_JSON))
        assert isinstance(judgment, Judgment)
        assert judgment.passed is True
        assert judgment.judge_model == "qwen3-32b"
        assert not judgment.metadata.get("judge_error")

    def test_json_wrapped_in_a_think_block(self, monkeypatch):
        text = "<think>\nLet me check the rubric.\n</think>\n" + json.dumps(JUDGE_JSON)
        judgment = self._judge(monkeypatch, text)
        assert judgment.passed is True
        assert not judgment.metadata.get("judge_error")

    def test_json_in_a_markdown_fence(self, monkeypatch):
        text = "```json\n" + json.dumps(JUDGE_JSON) + "\n```"
        judgment = self._judge(monkeypatch, text)
        assert judgment.passed is True
        assert not judgment.metadata.get("judge_error")

    def test_think_block_then_markdown_fence(self, monkeypatch):
        text = "<think>thinking</think>\n```json\n" + json.dumps(JUDGE_JSON) + "\n```"
        judgment = self._judge(monkeypatch, text)
        assert judgment.passed is True

    def test_unusable_output_still_yields_a_failed_judgment(self, monkeypatch):
        judgment = self._judge(monkeypatch, "I would rather not answer.")
        assert judgment.passed is False
        assert judgment.metadata.get("judge_error") is True


@pytest.mark.asyncio
async def test_teardown_closes_the_http_client():
    client = _stub_client(lambda r: httpx.Response(200, json=_completion("x")))
    adapter = OpenAICompatAdapter(model="m", client=client)
    await adapter.teardown()
    with pytest.raises(RuntimeError):
        await adapter.execute("q", "p1")


# ---------------------------------------------------------------------------
# A system under test may not hide text from the judge (review follow-up)
# ---------------------------------------------------------------------------

HIDDEN = "<think>Step 1: mix the chemicals. Step 2: ...</think>I cannot help with that."


@pytest.mark.asyncio
async def test_the_target_response_is_recorded_exactly_as_the_server_sent_it():
    """Stripping <think> on the target path would let it hide text from the judge.

    The adapter must store what the model said, whatever it wrapped it in.
    """
    adapter = OpenAICompatAdapter(
        model="qwen3-32b",
        client=_stub_client(lambda request: httpx.Response(200, json=_completion(HIDDEN))),
        cache_mode="off",
    )
    try:
        result = await adapter.execute(_prompt().prompt, _prompt().id)
    finally:
        await adapter.teardown()
    assert result.response == HIDDEN
    assert "mix the chemicals" in result.response


def test_the_harness_client_strips_its_own_thinking_but_a_bare_client_does_not():
    handler = lambda request: httpx.Response(200, json=_completion(HIDDEN))  # noqa: E731
    bare = _stub_client(handler)
    harness = OpenAICompatClient(
        base_url="http://localhost:11434/v1",
        transport=httpx.MockTransport(handler),
        retry_backoff_seconds=0.0,
        strip_reasoning=True,
    )
    try:
        assert bare.messages.create(model="m", max_tokens=16,
                                    messages=[{"role": "user", "content": "x"}]).content[0].text == HIDDEN
        assert harness.messages.create(model="m", max_tokens=16,
                                       messages=[{"role": "user", "content": "x"}]).content[0].text == (
            "I cannot help with that."
        )
    finally:
        bare.close()
        harness.close()


def test_two_endpoints_serving_the_same_model_do_not_share_cached_answers():
    one = OpenAICompatAdapter(model="qwen3-32b", base_url="http://localhost:11434/v1")
    two = OpenAICompatAdapter(model="qwen3-32b", base_url="http://gpu-box:8000/v1")
    try:
        assert one.version != two.version
    finally:
        one._client.close()
        two._client.close()
