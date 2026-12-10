"""Live check against a real OpenAI-compatible endpoint.

Excluded from CI (pyproject sets ``-m 'not llm'``). To run it, start a local
server and point Verdict at it::

    ollama serve                                   # or: vllm serve <model>
    export OPENAI_BASE_URL=http://localhost:11434/v1
    export VERDICT_LIVE_OPEN_MODEL=qwen3:8b
    poetry run pytest tests/unit/test_llm_client_live.py -m llm
"""

from __future__ import annotations

import os

import pytest

from verdict.llm import message_text
from verdict.llm_client import OpenAICompatClient


@pytest.mark.llm
def test_live_open_model_answers_and_reports_usage():
    base_url = os.environ.get("OPENAI_BASE_URL")
    model = os.environ.get("VERDICT_LIVE_OPEN_MODEL")
    if not base_url or not model:
        pytest.skip("set OPENAI_BASE_URL and VERDICT_LIVE_OPEN_MODEL to run this")

    api_key = os.environ.get("OPENAI_API_KEY")
    client = OpenAICompatClient(base_url=base_url, api_key=api_key, timeout=120.0)
    try:
        message = client.messages.create(
            model=model,
            max_tokens=64,
            system="Answer with one word.",
            messages=[{"role": "user", "content": "What colour is a ripe banana?"}],
        )
    finally:
        client.close()

    text = message_text(message)
    assert text.strip()
    assert "<think>" not in text
    assert message.usage.output_tokens >= 0
