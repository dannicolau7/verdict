"""Settings: optional Anthropic key, backend selection, base-URL validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from verdict.config.settings import Settings, require_anthropic_api_key


def _settings(**kwargs) -> Settings:
    # _env_file=None so a developer's local .env cannot change the outcome.
    return Settings(_env_file=None, **kwargs)


class TestAnthropicKeyIsOptional:
    @pytest.fixture(autouse=True)
    def _no_key_in_env(self, monkeypatch):
        # Another test module sets ANTHROPIC_API_KEY process-wide at import time.
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    def test_settings_load_without_a_key(self):
        assert _settings().anthropic_api_key is None

    def test_require_raises_a_clear_error_naming_the_variable(self):
        with pytest.raises(RuntimeError) as exc:
            require_anthropic_api_key(_settings())
        message = str(exc.value)
        assert "ANTHROPIC_API_KEY" in message
        assert "OPENAI_BASE_URL" in message

    def test_require_returns_the_key(self):
        s = _settings(anthropic_api_key="sk-ant-fake")
        assert require_anthropic_api_key(s) == "sk-ant-fake"

    def test_key_is_not_in_repr(self):
        s = _settings(anthropic_api_key="sk-ant-secret")
        assert "sk-ant-secret" not in repr(s)


class TestBackendSelection:
    def test_default(self):
        assert _settings().resolved_model_backend == "anthropic"

    def test_base_url_alone_switches_to_openai(self):
        s = _settings(openai_base_url="http://localhost:11434/v1")
        assert s.resolved_model_backend == "openai"

    def test_explicit_anthropic_wins_over_a_base_url(self):
        s = _settings(model_backend="anthropic", openai_base_url="http://localhost:11434/v1")
        assert s.resolved_model_backend == "anthropic"

    def test_explicit_backend_from_the_environment_wins(self, monkeypatch):
        monkeypatch.setenv("MODEL_BACKEND", "anthropic")
        monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:11434/v1")
        assert Settings(_env_file=None).resolved_model_backend == "anthropic"

    def test_openai_backend_without_a_base_url_is_refused(self):
        with pytest.raises(ValidationError) as exc:
            _settings(model_backend="openai")
        assert "OPENAI_BASE_URL" in str(exc.value)

    def test_openai_backend_with_a_base_url_is_accepted(self):
        s = _settings(model_backend="openai", openai_base_url="https://api.example.com/v1")
        assert s.resolved_model_backend == "openai"

    def test_unknown_backend_is_refused(self):
        with pytest.raises(ValidationError):
            _settings(model_backend="ollama")


class TestBaseUrlValidation:
    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost:11434/v1",
            "https://api.example.com/v1",
            "http://127.0.0.1:8000",
        ],
    )
    def test_accepted(self, url):
        assert _settings(openai_base_url=url).openai_base_url == url

    @pytest.mark.parametrize(
        "url",
        ["localhost:11434", "/v1/chat", "ftp://host/v1", "http://", "not a url"],
    )
    def test_refused(self, url):
        with pytest.raises(ValidationError) as exc:
            _settings(openai_base_url=url)
        assert "OPENAI_BASE_URL" in str(exc.value)

    def test_trailing_slash_is_trimmed(self):
        s = _settings(openai_base_url="http://localhost:8000/v1/")
        assert s.openai_base_url == "http://localhost:8000/v1"

    def test_empty_string_means_unset(self):
        s = _settings(openai_base_url="  ")
        assert s.openai_base_url is None
        assert s.resolved_model_backend == "anthropic"

    def test_openai_key_is_masked(self):
        s = _settings(
            openai_base_url="https://api.example.com/v1", openai_api_key="sk-open-secret"
        )
        assert "sk-open-secret" not in repr(s)
        assert s.openai_api_key is not None
        assert s.openai_api_key.get_secret_value() == "sk-open-secret"


class TestCommandsThatNeedNoKey:
    def test_flakiness_runs_on_stored_reports_without_an_anthropic_key(
        self, tmp_path, monkeypatch
    ):
        """A missing key must not crash a command that never calls a model."""
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        from click.testing import CliRunner

        from verdict.cli import main

        result = CliRunner().invoke(
            main, ["flakiness", "--target", "nothing", "--reports-dir", str(tmp_path)]
        )
        assert result.exit_code == 0, result.output
