"""OpenAI-compatible client: request shape, parsing, error paths, factory.

No network: every request is served by an httpx.MockTransport.
"""

from __future__ import annotations

import json

import httpx
import pytest

from verdict.config import settings as settings_mod
from verdict.llm import message_text
from verdict.llm_client import (
    OpenAICompatClient,
    OpenAICompatError,
    get_client,
    safe_url,
    strip_reasoning,
)

SECRET = "sk-super-secret-key-12345"


def _completion(text: str, **extra) -> dict:
    payload = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "qwen3-32b",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": text},
             "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }
    payload.update(extra)
    return payload


def _client(handler, **kwargs) -> OpenAICompatClient:
    kwargs.setdefault("base_url", "http://localhost:11434/v1")
    kwargs.setdefault("retry_backoff_seconds", 0.0)
    return OpenAICompatClient(transport=httpx.MockTransport(handler), **kwargs)


@pytest.fixture
def clean_settings(monkeypatch):
    """Clear the settings cache and every backend variable around a test."""
    for var in (
        "ANTHROPIC_API_KEY",
        "MODEL_BACKEND",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    settings_mod.get_settings.cache_clear()
    yield monkeypatch
    settings_mod.get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Request shape
# ---------------------------------------------------------------------------


class TestRequest:
    def test_posts_to_chat_completions_with_bearer_header(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["auth"] = request.headers.get("authorization")
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json=_completion("hi"))

        client = _client(handler, api_key=SECRET)
        client.messages.create(
            model="qwen3-32b", max_tokens=256, messages=[{"role": "user", "content": "q"}]
        )

        assert seen["url"] == "http://localhost:11434/v1/chat/completions"
        assert seen["auth"] == f"Bearer {SECRET}"
        assert seen["body"]["model"] == "qwen3-32b"
        assert seen["body"]["max_tokens"] == 256
        assert seen["body"]["messages"] == [{"role": "user", "content": "q"}]

    def test_no_auth_header_without_a_key(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["auth"] = request.headers.get("authorization")
            return httpx.Response(200, json=_completion("hi"))

        _client(handler).messages.create(
            model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
        )
        assert seen["auth"] is None

    def test_trailing_slash_in_base_url_is_ignored(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            return httpx.Response(200, json=_completion("hi"))

        _client(handler, base_url="http://host:8000/v1/").messages.create(
            model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
        )
        assert seen["url"] == "http://host:8000/v1/chat/completions"

    def test_system_becomes_a_leading_system_message(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json=_completion("hi"))

        _client(handler).messages.create(
            model="m",
            max_tokens=8,
            system="You are a judge.",
            messages=[{"role": "user", "content": "q"}],
        )
        assert seen["body"]["messages"] == [
            {"role": "system", "content": "You are a judge."},
            {"role": "user", "content": "q"},
        ]
        assert "system" not in seen["body"]

    def test_anthropic_only_kwargs_are_dropped_and_known_ones_forwarded(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json=_completion("hi"))

        _client(handler).messages.create(
            model="m",
            max_tokens=8,
            messages=[{"role": "user", "content": "q"}],
            thinking={"type": "enabled"},
            tools=[{"name": "x"}],
            metadata={"user_id": "u"},
            top_k=5,
            extra_headers={"x": "y"},
            temperature=0.0,
            stop_sequences=["</done>"],
        )
        body = seen["body"]
        for dropped in ("thinking", "tools", "metadata", "top_k", "extra_headers"):
            assert dropped not in body
        assert body["temperature"] == 0.0
        assert body["stop"] == ["</done>"]


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------


class TestResponse:
    def test_message_shape_matches_the_anthropic_sdk_slice(self):
        client = _client(lambda r: httpx.Response(200, json=_completion("the answer")))
        msg = client.messages.create(
            model="qwen3-32b", max_tokens=8, messages=[{"role": "user", "content": "q"}]
        )

        assert [b.type for b in msg.content] == ["text"]
        assert message_text(msg) == "the answer"
        assert msg.usage.input_tokens == 11
        assert msg.usage.output_tokens == 7
        assert msg.stop_reason == "stop"
        assert msg.model == "qwen3-32b"

    def test_absent_usage_counts_as_zero(self):
        payload = _completion("hi")
        del payload["usage"]
        client = _client(lambda r: httpx.Response(200, json=payload))
        msg = client.messages.create(
            model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
        )
        assert (msg.usage.input_tokens, msg.usage.output_tokens) == (0, 0)

    def test_odd_usage_values_count_as_zero(self):
        client = _client(
            lambda r: httpx.Response(200, json=_completion("hi", usage={"prompt_tokens": "lots"}))
        )
        msg = client.messages.create(
            model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
        )
        assert (msg.usage.input_tokens, msg.usage.output_tokens) == (0, 0)

    def test_unknown_response_fields_are_ignored(self):
        payload = _completion("hi", system_fingerprint="fp", service_tier="x", extra=[1, 2])
        payload["choices"][0]["logprobs"] = None
        payload["choices"][0]["message"]["refusal"] = None
        client = _client(lambda r: httpx.Response(200, json=payload))
        msg = client.messages.create(
            model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
        )
        assert message_text(msg) == "hi"

    def test_content_parts_list_is_flattened(self):
        payload = _completion("")
        payload["choices"][0]["message"]["content"] = [
            {"type": "text", "text": "a"},
            {"type": "text", "text": "b"},
        ]
        client = _client(lambda r: httpx.Response(200, json=payload))
        msg = client.messages.create(
            model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
        )
        assert message_text(msg) == "ab"


# ---------------------------------------------------------------------------
# Reasoning models
# ---------------------------------------------------------------------------


class TestReasoning:
    def test_leading_think_block_is_stripped_for_verdicts_own_models(self):
        payload = _completion('<think>\nThe user wants JSON.\n</think>\n{"passed": true}')
        client = _client(
            lambda r: httpx.Response(200, json=payload), strip_reasoning=True
        )
        msg = client.messages.create(
            model="qwen3", max_tokens=8, messages=[{"role": "user", "content": "q"}]
        )
        assert message_text(msg) == '{"passed": true}'

    def test_a_think_block_is_kept_by_default(self):
        """A system under test must not be able to hide text from the judge."""
        raw = '<think>\nThe user wants JSON.\n</think>\n{"passed": true}'
        client = _client(lambda r: httpx.Response(200, json=_completion(raw)))
        msg = client.messages.create(
            model="qwen3", max_tokens=8, messages=[{"role": "user", "content": "q"}]
        )
        assert message_text(msg) == raw

    def test_reasoning_content_field_is_ignored(self):
        payload = _completion('{"passed": true}')
        payload["choices"][0]["message"]["reasoning_content"] = "Let me think step by step…"
        client = _client(lambda r: httpx.Response(200, json=payload))
        msg = client.messages.create(
            model="deepseek-r1", max_tokens=8, messages=[{"role": "user", "content": "q"}]
        )
        assert message_text(msg) == '{"passed": true}'

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("<think>a</think>answer", "answer"),
            ("  <think>a\nb</think>\n\nanswer", "answer"),
            ("<THINK>a</THINK>answer", "answer"),
            ("answer <think>not leading</think>", "answer <think>not leading</think>"),
            ("plain answer", "plain answer"),
            ("<think>unterminated answer", "<think>unterminated answer"),
            ("<think>a</think>x<think>b</think>y", "x<think>b</think>y"),
        ],
    )
    def test_strip_reasoning_only_strips_one_leading_block(self, raw, expected):
        assert strip_reasoning(raw) == expected


# ---------------------------------------------------------------------------
# Error paths
# ---------------------------------------------------------------------------


class TestErrors:
    def test_connection_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        with pytest.raises(OpenAICompatError) as exc:
            _client(handler).messages.create(
                model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
            )
        assert "could not reach" in str(exc.value).lower()
        assert exc.value.status_code is None

    def test_server_error_is_reported_with_status_and_excerpt(self):
        client = _client(
            lambda r: httpx.Response(500, text="upstream exploded"), max_retries=0
        )
        with pytest.raises(OpenAICompatError) as exc:
            client.messages.create(
                model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
            )
        assert exc.value.status_code == 500
        assert "upstream exploded" in str(exc.value)

    def test_rate_limit_is_retried_then_succeeds(self):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(429, text="slow down")
            return httpx.Response(200, json=_completion("second try"))

        msg = _client(handler, max_retries=2).messages.create(
            model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
        )
        assert calls["n"] == 2
        assert message_text(msg) == "second try"

    def test_retries_are_bounded(self):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(503, text="unavailable")

        with pytest.raises(OpenAICompatError) as exc:
            _client(handler, max_retries=2).messages.create(
                model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
            )
        assert calls["n"] == 3
        assert exc.value.status_code == 503

    def test_non_json_body(self):
        client = _client(lambda r: httpx.Response(200, text="<html>nope</html>"))
        with pytest.raises(OpenAICompatError) as exc:
            client.messages.create(
                model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
            )
        assert "did not return JSON" in str(exc.value)

    def test_empty_choices(self):
        client = _client(lambda r: httpx.Response(200, json={"choices": [], "model": "m"}))
        with pytest.raises(OpenAICompatError) as exc:
            client.messages.create(
                model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
            )
        assert "no choices" in str(exc.value)

    def test_missing_choices_key(self):
        client = _client(lambda r: httpx.Response(200, json={"model": "m"}))
        with pytest.raises(OpenAICompatError):
            client.messages.create(
                model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
            )

    def test_missing_message_content(self):
        payload = _completion("")
        del payload["choices"][0]["message"]["content"]
        client = _client(lambda r: httpx.Response(200, json=payload))
        with pytest.raises(OpenAICompatError) as exc:
            client.messages.create(
                model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
            )
        assert "no message content" in str(exc.value)

    def test_null_content(self):
        payload = _completion("")
        payload["choices"][0]["message"]["content"] = None
        client = _client(lambda r: httpx.Response(200, json=payload))
        with pytest.raises(OpenAICompatError):
            client.messages.create(
                model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
            )

    @pytest.mark.parametrize(
        "handler",
        [
            lambda r: httpx.Response(401, text="invalid api key"),
            lambda r: httpx.Response(200, text="not json"),
            lambda r: httpx.Response(200, json={"choices": []}),
        ],
    )
    def test_errors_never_carry_the_api_key(self, handler, caplog):
        client = _client(handler, api_key=SECRET, max_retries=0)
        with caplog.at_level("DEBUG"):
            with pytest.raises(OpenAICompatError) as exc:
                client.messages.create(
                    model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
                )
        assert SECRET not in str(exc.value)
        assert SECRET not in repr(exc.value)
        assert SECRET not in caplog.text

    def test_body_excerpt_is_short(self):
        client = _client(lambda r: httpx.Response(500, text="x" * 5000), max_retries=0)
        with pytest.raises(OpenAICompatError) as exc:
            client.messages.create(
                model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
            )
        assert len(str(exc.value)) < 400


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


class TestGetClient:
    def test_default_backend_is_anthropic(self, clean_settings):
        clean_settings.setenv("ANTHROPIC_API_KEY", "sk-ant-fake")
        client = get_client()
        assert type(client).__name__ == "Anthropic"

    def test_anthropic_backend_without_a_key_raises_a_named_error(self, clean_settings):
        with pytest.raises(RuntimeError) as exc:
            get_client()
        assert "ANTHROPIC_API_KEY" in str(exc.value)

    def test_base_url_alone_selects_the_openai_backend(self, clean_settings):
        clean_settings.setenv("OPENAI_BASE_URL", "http://localhost:8000/v1")
        client = get_client()
        assert isinstance(client, OpenAICompatClient)
        assert client.base_url == "http://localhost:8000/v1"

    def test_explicit_anthropic_backend_wins_over_a_base_url(self, clean_settings):
        clean_settings.setenv("OPENAI_BASE_URL", "http://localhost:8000/v1")
        clean_settings.setenv("MODEL_BACKEND", "anthropic")
        clean_settings.setenv("ANTHROPIC_API_KEY", "sk-ant-fake")
        assert type(get_client()).__name__ == "Anthropic"

    def test_openai_backend_needs_no_anthropic_key(self, clean_settings):
        clean_settings.setenv("MODEL_BACKEND", "openai")
        clean_settings.setenv("OPENAI_BASE_URL", "https://api.example.com/v1")
        clean_settings.setenv("OPENAI_API_KEY", SECRET)
        client = get_client()
        assert isinstance(client, OpenAICompatClient)
        assert SECRET not in repr(client)

    def test_backend_argument_overrides_settings(self, clean_settings):
        clean_settings.setenv("OPENAI_BASE_URL", "http://localhost:8000/v1")
        clean_settings.setenv("ANTHROPIC_API_KEY", "sk-ant-fake")
        assert type(get_client("anthropic")).__name__ == "Anthropic"

    def test_unknown_backend_raises(self, clean_settings):
        clean_settings.setenv("ANTHROPIC_API_KEY", "sk-ant-fake")
        with pytest.raises(ValueError) as exc:
            get_client("llamafile")
        assert "llamafile" in str(exc.value)


# ---------------------------------------------------------------------------
# Regression: a system prompt is never dropped, a URL never carries a secret
# ---------------------------------------------------------------------------


class TestSystemPromptIsNeverDropped:
    """The judge's injection resistance lives in its system prompt."""

    def _body_for(self, system):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json=_completion("ok"))

        _client(handler).messages.create(
            model="m", max_tokens=8, system=system, messages=[{"role": "user", "content": "q"}]
        )
        return seen["body"]

    def test_block_list_system_prompt_is_flattened_not_dropped(self):
        body = self._body_for([{"type": "text", "text": "You are a judge."}])
        assert body["messages"][0] == {"role": "system", "content": "You are a judge."}

    def test_unsendable_system_prompt_raises_instead_of_being_dropped(self):
        with pytest.raises(OpenAICompatError) as exc:
            self._body_for(12345)
        assert "system prompt" in str(exc.value)

    def test_no_system_prompt_still_sends_only_the_user_message(self):
        assert self._body_for(None)["messages"] == [{"role": "user", "content": "q"}]


class TestUrlRedaction:
    def test_a_key_in_the_base_url_never_reaches_the_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        client = _client(
            handler, base_url=f"https://user:{SECRET}@host/v1?api_key={SECRET}", max_retries=0
        )
        with pytest.raises(OpenAICompatError) as exc:
            client.messages.create(
                model="m", max_tokens=8, messages=[{"role": "user", "content": "q"}]
            )
        assert SECRET not in str(exc.value)
        assert "host/v1" in str(exc.value)

    def test_safe_url_keeps_scheme_host_port_and_path(self):
        assert safe_url("http://localhost:11434/v1/chat/completions") == (
            "http://localhost:11434/v1/chat/completions"
        )
