"""OpenAICompatAdapter — evaluate an open model served over an OpenAI-compatible API.

Any endpoint that speaks ``POST /chat/completions`` works: vLLM, Ollama, llama.cpp,
TGI, or a hosted provider (Together, Fireworks, Groq, OpenRouter, DeepSeek, …).
Each test prompt is sent as a bare user message and the assistant text is returned.

Usage (CLI)::

    export OPENAI_BASE_URL=http://localhost:11434/v1
    verdict eval --target openai_compat --model qwen3:8b

Usage (Python)::

    from verdict.adapters.openai_compat import OpenAICompatAdapter

    adapter = OpenAICompatAdapter(
        model="qwen3:8b", base_url="http://localhost:11434/v1"
    )
    results = await adapter.execute_batch(prompts)

Costs: open models are not in Verdict's pricing table, so a run against one is
reported as unpriced (``total_cost_usd: null``) rather than as $0.00.
"""

from __future__ import annotations

import asyncio
from typing import Any

from verdict.adapters.base import TargetAdapter
from verdict.config.settings import get_settings
from verdict.llm import message_text
from verdict.llm_client import OpenAICompatClient
from verdict.models.schemas import ExecutionResult


class OpenAICompatAdapter(TargetAdapter):
    """Sends each test prompt to an OpenAI-compatible endpoint.

    Args:
        model:      Model id as the endpoint names it (default:
                    settings.default_executor_model).
        base_url:   Endpoint root, e.g. ``http://localhost:11434/v1``
                    (default: settings.openai_base_url).
        api_key:    Bearer token.  Default: settings.openai_api_key.  Leave unset
                    for a local server that needs no key.
        system:     Optional system prompt (default: none).
        max_tokens: Max tokens in the response (default: 16000).
        client:     Pre-built OpenAICompatClient, for tests.
        **kwargs:   Passed to TargetAdapter (cache_mode, cache_dir, timeout, …).
    """

    def __init__(
        self,
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        system: str | None = None,
        max_tokens: int = 16000,
        client: OpenAICompatClient | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        settings = get_settings()
        self._model = model or settings.default_executor_model
        self._max_tokens = max_tokens
        self._system = system

        resolved_url = base_url or settings.openai_base_url
        if client is None and not resolved_url:
            raise ValueError(
                "OpenAICompatAdapter needs an endpoint. Pass base_url=... or set "
                "OPENAI_BASE_URL (e.g. http://localhost:11434/v1)."
            )
        resolved_key = api_key
        if resolved_key is None and settings.openai_api_key is not None:
            resolved_key = settings.openai_api_key.get_secret_value()

        self._client = client or OpenAICompatClient(
            base_url=str(resolved_url),
            api_key=resolved_key,
            timeout=float(settings.default_timeout_seconds),
        )

    @property
    def name(self) -> str:
        return "OpenAICompat"

    @property
    def version(self) -> str:
        # Part of the cache key, so the endpoint belongs in it: the same model id
        # served by two endpoints is not the same system under test.
        return f"{self._model}@{self._client.base_url}"

    @property
    def base_url(self) -> str:
        return self._client.base_url

    async def teardown(self) -> None:
        self._client.close()

    async def execute(self, prompt: str, prompt_id: str) -> ExecutionResult:
        msg_kwargs: dict[str, Any] = dict(
            model=self._model,
            max_tokens=self._max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )
        if self._system:
            msg_kwargs["system"] = self._system

        response = await asyncio.to_thread(self._client.messages.create, **msg_kwargs)
        text = message_text(response)
        input_tokens = response.usage.input_tokens
        output_tokens = response.usage.output_tokens
        total = input_tokens + output_tokens

        result = self.make_result(prompt_id, text, token_count=total or None)
        result.model_used = self._model
        if total:
            result.token_usage = {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": total,
            }
        # estimated_cost_usd stays None: open models have no entry in the
        # pricing table, and a 0.0 would read as "this run was free".
        return result
