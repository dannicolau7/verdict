"""Verdict configuration module.

Settings are loaded from environment variables and/or a .env file in the working directory.

Override via .env file:
    Create a `.env` file next to your project root:
        ANTHROPIC_API_KEY=sk-ant-...
        DEFAULT_JUDGE_MODEL=claude-opus-5-5
        MAX_CONCURRENT_EXECUTIONS=10

Open models (any OpenAI-compatible endpoint: vLLM, Ollama, a hosted provider):
        MODEL_BACKEND=openai                      # 'anthropic' (default) or 'openai'
        OPENAI_BASE_URL=http://localhost:11434/v1 # required for the openai backend
        OPENAI_API_KEY=sk-...                     # omit for a local server that needs none
        DEFAULT_JUDGE_MODEL=qwen3-32b             # the model ids are the endpoint's own

    Setting OPENAI_BASE_URL alone switches the backend to 'openai'.  An explicit
    MODEL_BACKEND always wins, so MODEL_BACKEND=anthropic with a base URL set
    keeps using Claude.  ANTHROPIC_API_KEY is only required when the Anthropic
    backend actually makes a call.

Override via direct env vars (takes precedence over .env):
    $ ANTHROPIC_API_KEY=sk-ant-... verdict eval --target my_agent.py

Override in tests (cache_clear pattern):
    def test_something(monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
        monkeypatch.setenv("MAX_CONCURRENT_EXECUTIONS", "1")
        get_settings.cache_clear()          # discard the cached instance
        s = get_settings()                  # fresh Settings from the patched env
        ...
        get_settings.cache_clear()          # clean up after the test

Why SecretStr for API keys:
    pydantic.SecretStr masks the value in repr(), __str__(), and model serialization.
    Accessing the raw key requires an explicit .get_secret_value() call, making
    accidental leaks in logs, tracebacks, or error messages much harder.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application-wide settings loaded from environment / .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ------------------------------------------------------------------ #
    # Model backend                                                        #
    # ------------------------------------------------------------------ #

    anthropic_api_key: SecretStr | None = None
    """Anthropic API key. Required for the 'anthropic' backend, which is the
    default; optional otherwise. Never logged — accessed via .get_secret_value()."""

    model_backend: Literal["anthropic", "openai"] = "anthropic"
    """Which API Verdict's own agents talk to: Anthropic, or an OpenAI-compatible
    endpoint. Setting only openai_base_url switches to 'openai'; setting this
    explicitly always wins."""

    openai_base_url: str | None = None
    """Root URL of an OpenAI-compatible endpoint, e.g. http://localhost:11434/v1.
    Verdict POSTs to {openai_base_url}/chat/completions."""

    openai_api_key: SecretStr | None = None
    """Bearer token for openai_base_url. Leave unset for a local server that
    needs no key — no Authorization header is then sent."""

    # ------------------------------------------------------------------ #
    # Model selection (defaults — all overridable via env)                #
    # ------------------------------------------------------------------ #

    default_generator_model: str = "claude-sonnet-5-5"
    """Model used by the Test Generator agent to produce adversarial prompts."""

    default_executor_model: str = "claude-haiku-5-5"
    """Model used by the Executor agent to run prompts against the target system."""

    default_judge_model: str = "claude-sonnet-5-5"
    """Model used by the Judge agent to evaluate target system responses."""

    default_reporter_model: str = "claude-sonnet-5-5"
    """Model used by the Reporter agent to produce the EvalReport."""

    # ------------------------------------------------------------------ #
    # Concurrency and timeouts                                             #
    # ------------------------------------------------------------------ #

    max_concurrent_executions: int = Field(
        default=5,
        ge=1,
        le=50,
        description="Maximum number of target-system executions running simultaneously.",
    )

    default_timeout_seconds: int = Field(
        default=30,
        ge=1,
        le=600,
        description="Per-execution timeout in seconds. Exceeded calls raise TimeoutError.",
    )

    # ------------------------------------------------------------------ #
    # Paths                                                                #
    # ------------------------------------------------------------------ #

    reports_dir: Path = Path("./reports")
    """Directory where EvalReport JSON and Markdown files are written."""

    # ------------------------------------------------------------------ #
    # Logging                                                              #
    # ------------------------------------------------------------------ #

    log_level: str = "INFO"
    """Python logging level string: DEBUG, INFO, WARNING, ERROR, CRITICAL."""

    # ------------------------------------------------------------------ #
    # Optional integrations                                                #
    # ------------------------------------------------------------------ #

    langsmith_api_key: SecretStr | None = None
    """LangSmith API key for tracing. Optional."""

    langsmith_project: str = "verdict"
    """LangSmith project name to associate traces with."""

    # ------------------------------------------------------------------ #
    # Validation and derived values                                        #
    # ------------------------------------------------------------------ #

    @field_validator("openai_base_url")
    @classmethod
    def _check_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().rstrip("/")
        if not value:
            return None
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(
                "OPENAI_BASE_URL must be an http(s) URL with a host, "
                "e.g. http://localhost:11434/v1 — got "
                f"{value!r}"
            )
        return value

    @model_validator(mode="after")
    def _check_backend(self) -> Settings:
        if self.resolved_model_backend == "openai" and not self.openai_base_url:
            raise ValueError(
                "MODEL_BACKEND=openai needs an endpoint. "
                "Set OPENAI_BASE_URL (e.g. http://localhost:11434/v1)."
            )
        return self

    @property
    def resolved_model_backend(self) -> Literal["anthropic", "openai"]:
        """The backend actually in use.

        An explicitly set MODEL_BACKEND wins. Otherwise an openai_base_url on its
        own means the user wants the OpenAI-compatible backend.
        """
        if "model_backend" in self.model_fields_set:
            return self.model_backend
        if self.openai_base_url:
            return "openai"
        return self.model_backend


def require_anthropic_api_key(settings: Settings | None = None) -> str:
    """Return the Anthropic API key, or raise a clear error naming the variable.

    The key is optional in Settings so that commands which never call a model
    (``verdict flakiness``, ``verdict compliance``, ``verdict review``, …) work
    without one. Every place that does call Anthropic goes through this.
    """
    settings = settings or get_settings()
    if settings.anthropic_api_key is None:
        raise RuntimeError(
            "No Anthropic API key configured. Set ANTHROPIC_API_KEY in your "
            "environment or .env file, or point Verdict at an OpenAI-compatible "
            "endpoint with MODEL_BACKEND=openai and OPENAI_BASE_URL."
        )
    return settings.anthropic_api_key.get_secret_value()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached global Settings instance.

    Uses lru_cache so Settings is parsed from the environment exactly once.
    Call ``get_settings.cache_clear()`` in tests to force re-instantiation.
    """
    return Settings()
