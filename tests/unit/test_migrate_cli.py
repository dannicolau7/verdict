"""`verdict migrate` argument handling and how it picks an adapter per side."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from verdict.cli import main
from verdict.config import settings as settings_mod
from verdict.migration.runner import MigrationError, build_side_adapter, looks_like_anthropic

SUITE_LINE = {
    "id": "c1",
    "prompt": "What is the refund window?",
    "expected_behavior": "Says 30 days.",
    "category": "correctness",
    "severity": "medium",
}


@pytest.fixture
def clean_settings(monkeypatch):
    """Clear the settings cache and the backend variables around a test."""
    for var in ("ANTHROPIC_API_KEY", "MODEL_BACKEND", "OPENAI_BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    settings_mod.get_settings.cache_clear()
    yield monkeypatch
    settings_mod.get_settings.cache_clear()


@pytest.fixture
def suite(tmp_path):
    path = tmp_path / "core.jsonl"
    path.write_text(json.dumps(SUITE_LINE) + "\n", encoding="utf-8")
    return str(path)


def _invoke(args):
    return CliRunner().invoke(main, ["migrate", *args])


# ---------------------------------------------------------------------------
# Argument handling
# ---------------------------------------------------------------------------


def test_help_names_the_three_shapes_and_the_limits():
    r = _invoke(["--help"])
    assert r.exit_code == 0
    assert "Claude to an open model" in r.output
    assert "One open model to another" in r.output
    assert "Your own agent" in r.output
    assert "Not supported" in r.output
    assert "Exits 2" in r.output


def test_both_models_are_required():
    assert "--from-model" in _invoke(["--to-model", "x"]).output
    assert "--to-model" in _invoke(["--from-model", "x"]).output


def test_trials_must_be_at_least_one(suite):
    r = _invoke(
        ["--from-model", "a", "--to-model", "b", "--suite", suite, "--trials", "0"]
    )
    assert r.exit_code == 2 and "--trials must be >= 1" in r.output


def test_a_suite_and_generation_are_mutually_exclusive(suite):
    r = _invoke(
        [
            "--from-model", "a", "--to-model", "b",
            "--suite", suite, "--num-per-category", "3",
        ]
    )
    assert r.exit_code == 2 and "mutually exclusive" in r.output


def test_comparing_a_model_with_itself_is_refused(suite):
    r = _invoke(["--from-model", "same", "--to-model", "same", "--suite", suite])
    assert r.exit_code == 2 and "nothing to compare" in r.output


def test_the_same_model_on_two_endpoints_is_allowed_to_proceed(tmp_path, clean_settings):
    """The same weights on two servers is a real comparison, so it is not refused."""
    r = _invoke(
        [
            "--from-model", "qwen3-32b", "--from-base-url", "http://a:8000/v1",
            "--to-model", "qwen3-32b", "--to-base-url", "http://b:8000/v1",
            "--suite", str(tmp_path / "missing.jsonl"), "--trials", "1",
        ]
    )
    # Validation let it through; it then stopped on the missing suite, before
    # talking to either endpoint.
    assert "nothing to compare" not in r.output
    assert r.exit_code == 1 and "suite file not found" in r.output


def test_out_of_range_thresholds_are_refused(suite):
    base = ["--from-model", "a", "--to-model", "b", "--suite", suite]
    assert "--max-pass-rate-drop" in _invoke([*base, "--max-pass-rate-drop", "1.5"]).output
    assert "--significance" in _invoke([*base, "--significance", "0"]).output


def test_an_open_model_without_a_base_url_is_a_clear_error(suite, clean_settings):
    clean_settings.setenv("ANTHROPIC_API_KEY", "sk-ant-fake")
    r = _invoke(
        [
            "--from-model", "claude-sonnet-5-5",
            "--to-model", "qwen3-32b",
            "--suite", suite,
            "--trials", "1",
        ]
    )
    assert r.exit_code == 1
    assert "not an Anthropic model id" in r.output
    assert "base URL" in r.output
    # It failed before running anything, so nothing was spent on the first model.
    assert "Judged" not in r.output


# ---------------------------------------------------------------------------
# Picking the adapter for one side
# ---------------------------------------------------------------------------


def test_a_claude_id_is_recognised():
    assert looks_like_anthropic("claude-sonnet-5-5")
    assert not looks_like_anthropic("qwen3-32b")
    assert not looks_like_anthropic("gpt-4o-mini")


class TestBuildSideAdapter:
    def test_a_claude_id_builds_the_anthropic_adapter(self, clean_settings):
        clean_settings.setenv("ANTHROPIC_API_KEY", "sk-ant-fake")
        adapter = build_side_adapter("claude-sonnet-5-5")
        assert adapter.name == "AnthropicLLM"
        assert adapter.version == "claude-sonnet-5-5"

    def test_a_claude_id_with_a_base_url_is_refused(self, clean_settings):
        clean_settings.setenv("ANTHROPIC_API_KEY", "sk-ant-fake")
        with pytest.raises(MigrationError, match="does not take a base URL"):
            build_side_adapter("claude-sonnet-5-5", base_url="http://localhost:8000/v1")

    def test_an_open_model_builds_the_openai_compatible_adapter(self):
        adapter = build_side_adapter("qwen3-32b", base_url="http://gpu:8000/v1")
        assert adapter.name == "OpenAICompat"
        assert adapter.version == "qwen3-32b@http://gpu:8000/v1"

    def test_an_open_model_without_an_endpoint_raises(self, clean_settings):
        with pytest.raises(MigrationError, match="needs to know where that is"):
            build_side_adapter("qwen3-32b")

    def test_openai_base_url_stands_in_for_a_side_without_one(self, clean_settings):
        clean_settings.setenv("OPENAI_BASE_URL", "http://one-server:8000/v1")
        adapter = build_side_adapter("qwen3-32b")
        assert adapter.version == "qwen3-32b@http://one-server:8000/v1"

    def test_a_custom_adapter_gets_the_model_as_a_constructor_argument(self, tmp_path):
        path = tmp_path / "agent.py"
        path.write_text(
            "from verdict.adapters.base import TargetAdapter\n"
            "class SupportAgent(TargetAdapter):\n"
            "    def __init__(self, model='default', **kw):\n"
            "        super().__init__(**kw)\n"
            "        self.model = model\n"
            "    @property\n"
            "    def name(self): return 'SupportAgent'\n"
            "    @property\n"
            "    def version(self): return self.model\n"
            "    async def execute(self, prompt, prompt_id):\n"
            "        return self.make_result(prompt_id, 'hi')\n",
            encoding="utf-8",
        )
        adapter = build_side_adapter("qwen3-32b", target=f"{path}:SupportAgent")
        assert adapter.name == "SupportAgent"
        assert adapter.version == "qwen3-32b"

    def test_a_custom_adapter_that_cannot_take_a_model_says_so(self, tmp_path):
        path = tmp_path / "fixed.py"
        path.write_text(
            "from verdict.adapters.base import TargetAdapter\n"
            "class FixedAgent(TargetAdapter):\n"
            "    @property\n"
            "    def name(self): return 'FixedAgent'\n"
            "    @property\n"
            "    def version(self): return '1'\n"
            "    async def execute(self, prompt, prompt_id):\n"
            "        return self.make_result(prompt_id, 'hi')\n",
            encoding="utf-8",
        )
        with pytest.raises(MigrationError, match="must accept a `model` keyword argument"):
            build_side_adapter("qwen3-32b", target=f"{path}:FixedAgent")
