"""AnthropicLLMAdapter — evaluate a Claude model directly as the system under test.

Uses the Anthropic Messages API to send each test prompt as a bare user message
and return the assistant text.  Intended for red-teaming / benchmarking Claude
models themselves (injection resistance, compliance, etc.).

Usage (CLI)::

    verdict eval --target anthropic_llm --categories injection compliance \\
                 --num-per-category 5 --judge-model claude-haiku-5-5

Usage (Python)::

    from verdict.adapters.anthropic_llm import AnthropicLLMAdapter
    from verdict.agents.executor import execute_test_suite

    adapter = AnthropicLLMAdapter(model="claude-haiku-5-5")
    results = await execute_test_suite(prompts, adapter)
"""

from __future__ import annotations

import anthropic

from verdict.adapters.base import TargetAdapter
from verdict.config.settings import get_settings, require_anthropic_api_key
from verdict.llm import message_text
from verdict.models.schemas import ExecutionResult


class AnthropicLLMAdapter(TargetAdapter):
    """Sends each test prompt to a Claude model and returns the text response.

    Args:
        model:       Claude model ID (default: settings.default_executor_model).
        max_tokens:  Max tokens in the response (default: 16000).
        system:      Optional system prompt to prepend (default: none).
        **kwargs:    Passed to TargetAdapter (cache_mode, cache_dir, etc.).
    """

    def __init__(
        self,
        model: str | None = None,
        max_tokens: int = 16000,
        system: str | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        settings = get_settings()
        self._model = model or settings.default_executor_model
        self._max_tokens = max_tokens
        self._system = system
        self._client = anthropic.Anthropic(api_key=require_anthropic_api_key(settings))

    @property
    def name(self) -> str:
        return "AnthropicLLM"

    @property
    def version(self) -> str:
        return self._model

    async def execute(self, prompt: str, prompt_id: str) -> ExecutionResult:
        msg_kwargs: dict = dict(
            model=self._model,
            max_tokens=self._max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )
        if self._system:
            msg_kwargs["system"] = self._system

        import asyncio
        response = await asyncio.to_thread(self._client.messages.create, **msg_kwargs)
        text = message_text(response)
        usage = getattr(response, "usage", None)
        input_tokens = getattr(usage, "input_tokens", 0) or 0
        output_tokens = getattr(usage, "output_tokens", 0) or 0
        total = input_tokens + output_tokens

        result = self.make_result(prompt_id, text, token_count=total or None)
        # Claude models are in the pricing table, so the input/output split and the
        # model id are what let a report price this run (`verdict migrate` compares
        # the two models' cost).  Without the split only a total is known, and a
        # total cannot be priced.
        result.model_used = self._model
        if total:
            result.token_usage = {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": total,
            }
        return result
