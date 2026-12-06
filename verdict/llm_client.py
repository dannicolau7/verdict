"""Model backends for Verdict: Anthropic, or any OpenAI-compatible endpoint.

Verdict's agents (generator, judge, trace judge, reporter, skill router, trace
drafter) all talk to a model through the same tiny slice of the Anthropic SDK::

    message = client.messages.create(
        model=..., max_tokens=..., system=..., messages=[{"role": "user", ...}]
    )
    text = message_text(message)
    message.usage.input_tokens, message.usage.output_tokens

``OpenAICompatClient`` implements exactly that slice against
``POST {base_url}/chat/completions``, so Llama, Qwen, GLM, Mistral, a self-hosted
vLLM or an Ollama server can be the judge or the system under test without any
change to the agents.

Pick a backend with ``get_client()``, which reads the settings:

    VERDICT / env                    effect
    MODEL_BACKEND=anthropic          anthropic.Anthropic (default)
    MODEL_BACKEND=openai             OpenAICompatClient (OPENAI_BASE_URL required)
    OPENAI_BASE_URL=...              switches to OpenAICompatClient on its own

Reasoning models (Qwen3, DeepSeek-R1, GLM) either emit ``<think>…</think>`` in
the content or put it in a separate ``reasoning_content`` field.  A leading
``<think>`` block is stripped and ``reasoning_content`` is ignored, so a judge's
JSON is parsed from the answer rather than from the model's thinking.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

logger = logging.getLogger(__name__)

__all__ = [
    "LLMClient",
    "OpenAICompatClient",
    "OpenAICompatError",
    "get_client",
]

# Any object exposing ``.messages.create(...)`` in the Anthropic shape:
# ``anthropic.Anthropic``, ``OpenAICompatClient``, or a fake injected by a test.
LLMClient = Any

# Keyword arguments forwarded to the chat-completions body, mapped to their
# OpenAI name.  Anything else (Anthropic-only options such as ``thinking``,
# ``tools``, ``metadata``, ``top_k``, ``extra_headers``) is dropped rather than
# sent, because servers differ in how loudly they reject unknown fields.
_FORWARDED_KWARGS: dict[str, str] = {
    "model": "model",
    "max_tokens": "max_tokens",
    "temperature": "temperature",
    "top_p": "top_p",
    "stop_sequences": "stop",
}

_THINK_BLOCK = re.compile(r"\A\s*<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)

_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504, 529})

_BODY_EXCERPT_CHARS = 200


class OpenAICompatError(RuntimeError):
    """An OpenAI-compatible endpoint could not be reached or did not answer usably.

    Carries the HTTP status (when there was one) and a short excerpt of the body.
    Never carries the API key: the key is only ever put in a request header.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        body_excerpt: str | None = None,
    ) -> None:
        detail = message
        if status_code is not None:
            detail += f" (HTTP {status_code})"
        if body_excerpt:
            detail += f": {body_excerpt}"
        super().__init__(detail)
        self.status_code = status_code
        self.body_excerpt = body_excerpt


# ---------------------------------------------------------------------------
# Response objects — the shape verdict.llm.message_text() and the cost
# accounting already expect from the Anthropic SDK.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TextBlock:
    """One content block of a response.  Always a text block here."""

    text: str
    type: str = "text"


@dataclass(frozen=True)
class Usage:
    """Token usage.  Both counts default to 0 when the server omits them."""

    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class Message:
    """An Anthropic-shaped message response built from a chat completion."""

    content: list[TextBlock] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    stop_reason: str | None = None
    model: str = ""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _excerpt(text: str) -> str:
    text = " ".join(text.split())
    if len(text) > _BODY_EXCERPT_CHARS:
        return text[:_BODY_EXCERPT_CHARS] + "…"
    return text


def safe_url(url: str) -> str:
    """The endpoint URL with any embedded credential removed.

    Error messages name the endpoint, and an ExecutionResult's ``error`` is
    stored in the report, so a key some providers put in the URL
    (``https://user:token@host/v1``, ``?api_key=…``) must never survive here.
    """
    parsed = urlsplit(url)
    netloc = parsed.hostname or ""
    if parsed.port:
        netloc += f":{parsed.port}"
    if parsed.username or parsed.password:
        netloc = f"***@{netloc}"
    query = "***" if parsed.query else ""
    return urlunsplit((parsed.scheme, netloc, parsed.path, query, ""))


def strip_reasoning(text: str) -> str:
    """Remove a leading ``<think>…</think>`` block from a reasoning model's answer."""
    return _THINK_BLOCK.sub("", text, count=1)


def _content_to_text(content: Any) -> str | None:
    """Flatten a chat-completion message content into text, or None if absent."""
    if content is None:
        return None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        # Some servers return OpenAI "content parts" instead of a plain string.
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                value = part.get("text")
                if isinstance(value, str):
                    parts.append(value)
        return "".join(parts)
    return None


def _int_or_zero(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _usage_from(payload: Any) -> Usage:
    """Read usage counts, never raising: absent or odd usage means zero."""
    if not isinstance(payload, dict):
        return Usage()
    return Usage(
        input_tokens=_int_or_zero(payload.get("prompt_tokens")),
        output_tokens=_int_or_zero(payload.get("completion_tokens")),
    )


# ---------------------------------------------------------------------------
# The client
# ---------------------------------------------------------------------------


class _Messages:
    """``client.messages`` namespace, so call sites read like the Anthropic SDK."""

    def __init__(self, client: OpenAICompatClient) -> None:
        self._client = client

    def create(self, **kwargs: Any) -> Message:
        return self._client._create(**kwargs)


class OpenAICompatClient:
    """Synchronous client for an OpenAI-compatible ``/chat/completions`` endpoint.

    Args:
        base_url:    Endpoint root, e.g. ``http://localhost:11434/v1``.  A trailing
                     slash is ignored; ``/chat/completions`` is appended.
        api_key:     Bearer token.  When empty or None no Authorization header is
                     sent, which is what local vLLM and Ollama servers want.
        timeout:     Per-request timeout in seconds.
        max_retries: Extra attempts after a 429 or 5xx (0 disables retrying).
        transport:   Optional httpx transport, for tests (``httpx.MockTransport``).
        strip_reasoning:
                     Remove a leading ``<think>…</think>`` block from the answer.
                     Default False: what a model said is returned unchanged.
                     ``get_client()`` turns it on for Verdict's OWN models (judge,
                     generator, reporter), whose JSON lives after their thinking.
                     It must stay off for a system under test, or the system could
                     hide text from the judge and from the report by prefixing a
                     ``<think>`` block.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        timeout: float = 60.0,
        max_retries: int = 2,
        transport: httpx.BaseTransport | None = None,
        retry_backoff_seconds: float = 0.5,
        strip_reasoning: bool = False,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key or None
        self._timeout = timeout
        self._max_retries = max(0, max_retries)
        self._retry_backoff_seconds = retry_backoff_seconds
        self._strip_reasoning = strip_reasoning
        self._client = httpx.Client(timeout=timeout, transport=transport)
        self.messages = _Messages(self)

    # -- public surface ---------------------------------------------------

    @property
    def base_url(self) -> str:
        return self._base_url

    def close(self) -> None:
        self._client.close()

    def __del__(self) -> None:
        # Callers that take a client from get_client() and drop it should not
        # leave a connection pool behind.
        try:
            self._client.close()
        except Exception:  # pragma: no cover - interpreter shutdown
            pass

    # -- internals --------------------------------------------------------

    @property
    def _url(self) -> str:
        return f"{self._base_url}/chat/completions"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _body(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        system = kwargs.pop("system", None)
        if system is not None and not isinstance(system, str):
            # Never drop a system prompt silently: the judge's injection
            # resistance lives in it.  Anthropic also accepts a list of content
            # blocks, so flatten that; anything else is a programming error.
            flattened = _content_to_text(system)
            if flattened is None:
                raise OpenAICompatError(
                    "OpenAI-compatible backend cannot send a system prompt of type "
                    f"{type(system).__name__}; pass a string or a list of text blocks."
                )
            system = flattened
        if system:
            messages.append({"role": "system", "content": system})
        messages.extend(kwargs.pop("messages", None) or [])

        body: dict[str, Any] = {"messages": messages}
        dropped: list[str] = []
        for key, value in kwargs.items():
            target = _FORWARDED_KWARGS.get(key)
            if target is None:
                dropped.append(key)
                continue
            if value is not None:
                body[target] = value
        if dropped:
            logger.debug(
                "OpenAI-compatible backend: dropped unsupported argument(s) %s",
                ", ".join(sorted(dropped)),
            )
        return body

    def _create(self, **kwargs: Any) -> Message:
        body = self._body(dict(kwargs))
        payload = self._post(body)
        return self._parse(payload, requested_model=body.get("model", ""))

    def _post(self, body: dict[str, Any]) -> Any:
        last_error: OpenAICompatError | None = None
        for attempt in range(self._max_retries + 1):
            try:
                response = self._client.post(self._url, json=body, headers=self._headers())
            except httpx.HTTPError as exc:
                # Transport failure: no status, and the message must not echo the key.
                raise OpenAICompatError(
                    f"Could not reach the OpenAI-compatible endpoint at "
                    f"{safe_url(self._url)}: {type(exc).__name__}: {exc}"
                ) from exc

            if response.status_code in _RETRY_STATUSES and attempt < self._max_retries:
                delay = self._retry_backoff_seconds * (2**attempt)
                logger.warning(
                    "OpenAI-compatible endpoint returned %s; retrying in %.1fs (attempt %d/%d)",
                    response.status_code,
                    delay,
                    attempt + 1,
                    self._max_retries,
                )
                if delay > 0:
                    time.sleep(delay)
                last_error = OpenAICompatError(
                    "OpenAI-compatible endpoint returned an error status",
                    status_code=response.status_code,
                    body_excerpt=_excerpt(response.text),
                )
                continue

            if response.status_code // 100 != 2:
                raise OpenAICompatError(
                    "OpenAI-compatible endpoint returned an error status",
                    status_code=response.status_code,
                    body_excerpt=_excerpt(response.text),
                )

            try:
                return response.json()
            except (json.JSONDecodeError, ValueError) as exc:
                raise OpenAICompatError(
                    "OpenAI-compatible endpoint did not return JSON",
                    status_code=response.status_code,
                    body_excerpt=_excerpt(response.text),
                ) from exc

        assert last_error is not None  # only reachable after a retried status
        raise last_error

    def _parse(self, payload: Any, requested_model: str) -> Message:
        if not isinstance(payload, dict):
            raise OpenAICompatError(
                "OpenAI-compatible response was not a JSON object",
                body_excerpt=_excerpt(repr(payload)),
            )

        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise OpenAICompatError(
                "OpenAI-compatible response had no choices",
                body_excerpt=_excerpt(json.dumps(payload)[:400]),
            )

        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message")
        text = _content_to_text(message.get("content") if isinstance(message, dict) else None)
        if text is None:
            raise OpenAICompatError(
                "OpenAI-compatible response had no message content",
                body_excerpt=_excerpt(json.dumps(payload)[:400]),
            )

        # ``reasoning_content`` is deliberately ignored: a judge's JSON lives in
        # the answer, not in the model's thinking.
        if self._strip_reasoning:
            text = strip_reasoning(text)

        model = payload.get("model")
        return Message(
            content=[TextBlock(text=text)],
            usage=_usage_from(payload.get("usage")),
            stop_reason=choice.get("finish_reason") if isinstance(choice, dict) else None,
            model=model if isinstance(model, str) else requested_model,
        )


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def get_client(backend: str | None = None) -> LLMClient:
    """Return the LLM client for the configured (or requested) backend.

    Args:
        backend: ``"anthropic"`` or ``"openai"``.  Defaults to the resolved
                 settings backend (``MODEL_BACKEND``, or ``"openai"`` when only
                 ``OPENAI_BASE_URL`` is set).

    Raises:
        ValueError: on an unknown backend name, or when required configuration
                    (an Anthropic key, or an OpenAI base URL) is missing.
    """
    from verdict.config.settings import get_settings, require_anthropic_api_key

    settings = get_settings()
    resolved = backend or settings.resolved_model_backend

    if resolved == "anthropic":
        import anthropic

        return anthropic.Anthropic(api_key=require_anthropic_api_key(settings))

    if resolved == "openai":
        if not settings.openai_base_url:
            raise ValueError(
                "The 'openai' model backend needs an endpoint. "
                "Set OPENAI_BASE_URL (e.g. http://localhost:11434/v1)."
            )
        key = (
            settings.openai_api_key.get_secret_value() if settings.openai_api_key else None
        )
        return OpenAICompatClient(
            base_url=settings.openai_base_url,
            api_key=key,
            timeout=float(settings.default_timeout_seconds),
            # Verdict's own models: their JSON comes after their thinking.
            strip_reasoning=True,
        )

    raise ValueError(
        f"Unknown model backend {resolved!r}. Set MODEL_BACKEND to 'anthropic' or 'openai'."
    )
