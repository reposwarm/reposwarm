"""Model IDs, the Bedrock map and the max_tokens stop (core-1, core-m1, core-6, core-13).

One validator (src/model_ids.py) serves the worker config, the workflow
overrides and the analyzer.
"""

import importlib
import os
import sys
from unittest.mock import MagicMock, Mock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

# Some older unit tests replace temporalio with a MagicMock at import time.
# The activity test below needs the real package.
for _name in [n for n in sys.modules if n == 'temporalio' or n.startswith('temporalio.')]:
    if isinstance(sys.modules[_name], MagicMock):
        del sys.modules[_name]

from temporalio.exceptions import ApplicationError  # noqa: E402
from temporalio.testing import ActivityEnvironment  # noqa: E402

import activities.investigate_activities as acts  # noqa: E402

if isinstance(acts.activity, MagicMock):
    acts = importlib.reload(acts)

import model_ids  # noqa: E402
import anthropic  # noqa: E402
import httpx2  # noqa: E402
from investigator.core.claude_analyzer import (  # noqa: E402
    ClaudeAnalyzer, NonRetryableAnalysisError, TruncatedResponseError,
)
from investigator.core.config import Config  # noqa: E402
from models import (  # noqa: E402
    AnalyzeWithClaudeInput, ClaudeConfigOverrides, PromptContextDict,
)
from workflow_config import WorkflowConfig  # noqa: E402

VALIDATORS = [model_ids.validate_model_id, Config.validate_claude_model, WorkflowConfig.validate_claude_model]

ACCEPTED = [
    # Claude 5 family, Claude API form
    "claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5", "claude-fable-5-2",
    # older IDs that still work
    "claude-sonnet-4-6", "claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8", "claude-sonnet-5",
    "claude-haiku-4-5", "claude-haiku-4-5-20251001", "claude-opus-4-5-20251101",
    # Bedrock forms
    "us.anthropic.claude-sonnet-5-5",
    "global.anthropic.claude-sonnet-4-6",
    "eu.anthropic.claude-haiku-5-5",
    "anthropic.claude-opus-5-5",
    "us.anthropic.claude-opus-4-6-v1",
    "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    "us-gov.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-sonnet-5-5",
    "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/a1b2c3d4e5f6",
    "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-5-5",
    # deprecated aliases (worked on Bedrock through the old map)
    "claude-sonnet-4-6-20260120",
    "claude-opus-4-6-20260120",
]

# Every Anthropic ID in `aws bedrock list-inference-profiles` (us-east-1, eu-west-1,
# ap-northeast-1, ap-southeast-2, ca-central-1, ap-south-1, ap-southeast-1) and
# `list-foundation-models --by-provider anthropic` (us-east-1, eu-west-1), 2026-12-15.
LIVE_BEDROCK_MODELS = [
    "claude-fable-5", "claude-fable-5-1", "claude-fable-5-2", "claude-haiku-4-5-20251001-v1:0",
    "claude-haiku-5-5", "claude-opus-4-1-20250805-v1:0", "claude-opus-4-5-20251101-v1:0",
    "claude-opus-4-6-v1", "claude-opus-4-7", "claude-opus-4-8", "claude-opus-5", "claude-opus-5-5",
    "claude-sonnet-4-5-20250929-v1:0", "claude-sonnet-4-6", "claude-sonnet-5", "claude-sonnet-5-5",
]
LIVE_BEDROCK_PREFIXES = ["us", "eu", "jp", "au", "ca", "in", "global"]
LIVE_BEDROCK_IDS = (
    [f"anthropic.{m}" for m in LIVE_BEDROCK_MODELS]
    + [f"{p}.anthropic.{m}" for p in LIVE_BEDROCK_PREFIXES for m in LIVE_BEDROCK_MODELS]
)

REJECTED = [
    ("", "non-empty"),
    (None, "non-empty"),
    (42, "non-empty"),
    ("Claude-Sonnet-5-5", "lowercase"),
    ("US.ANTHROPIC.CLAUDE-SONNET-5-5", "lowercase"),
    (" claude-sonnet-5-5", "spaces"),
    ("claude-sonnet-5-5\n", "spaces"),
    ("claude-3-opus-20240229", "retired"),
    ("claude-sonnet-4-20250514", "retired"),
    ("claude-opus-4-20250514", "retired"),
    ("us.anthropic.claude-3-5-sonnet-20241022-v2:0", "retired"),
    ("us.anthropic.claude-sonnet-4-20250514-v1:0", "retired"),
    ("claude-sonnet", "Unknown"),
    ("gpt-4o", "Unknown"),
    ("arn:aws:iam::123456789012:role/x", "ARN"),
    # too-loose Bedrock forms found by the independent test (M3)
    ("us.anthropic.claude-garbage", "not a known Bedrock model"),
    ("us.anthropic.claude-x", "not a known Bedrock model"),
    ("zzzzzz.anthropic.claude-sonnet-5-5", "region prefix"),
    ("anthropic.claude-sonnet-5-5..", "not a known Bedrock model"),
    ("us.anthropic.claude-sonnet-5-5-v99:99", "not a known Bedrock model"),
    ("us.anthropic.claude-haiku-3-5-20241022-v1:0", "not a known Bedrock model"),
    ("arn:aws:bedrock:us-east-1::foundation-model/meta.llama3-70b-instruct-v1:0", "not an Anthropic"),
    ("arn:aws:bedrock:us-east-1::foundation-model/us.anthropic.claude-sonnet-5-5", "region prefix"),
    ("arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-garbage",
     "not a known Bedrock model"),
    ("us.anthropic.claude-opus-4-6", "not a known Bedrock model"),  # needs -v1
]


class TestValidator:
    @pytest.mark.parametrize("validate", VALIDATORS)
    @pytest.mark.parametrize("model", ACCEPTED)
    def test_accepts(self, validate, model):
        assert validate(model) == model

    @pytest.mark.parametrize("validate", VALIDATORS)
    @pytest.mark.parametrize("model,reason", REJECTED)
    def test_rejects_with_reason(self, validate, model, reason):
        with pytest.raises(ValueError, match=reason):
            validate(model)

    @pytest.mark.parametrize("bedrock_id", LIVE_BEDROCK_IDS)
    def test_every_live_bedrock_id_passes(self, bedrock_id):
        assert model_ids.validate_model_id(bedrock_id) == bedrock_id
        arn_kind = "foundation-model" if bedrock_id.startswith("anthropic.") else "inference-profile"
        arn = f"arn:aws:bedrock:us-east-1:123456789012:{arn_kind}/{bedrock_id}"
        assert model_ids.validate_model_id(arn) == arn

    def test_map_covers_exactly_the_live_models(self):
        assert model_ids.BEDROCK_MODELS == {f"anthropic.{m}" for m in LIVE_BEDROCK_MODELS}

    def test_unknown_model_error_lists_known_ids(self):
        with pytest.raises(ValueError) as err:
            model_ids.validate_model_id("claude-sonnet-9")
        assert "claude-sonnet-5-5" in str(err.value)
        assert "us.anthropic.claude-sonnet-5-5" in str(err.value)

    def test_workflow_config_has_no_copy_of_the_list(self):
        assert not hasattr(WorkflowConfig, "VALID_CLAUDE_MODELS")
        assert not hasattr(Config, "VALID_CLAUDE_MODELS")

    def test_default_is_sonnet_5_5_and_valid(self):
        assert model_ids.DEFAULT_MODEL == "claude-sonnet-5-5"
        assert WorkflowConfig.CLAUDE_MODEL == "claude-sonnet-5-5"
        model_ids.validate_model_id(model_ids.DEFAULT_MODEL)

    def test_max_tokens_default_and_limit_agree(self):
        assert Config.validate_max_tokens(16000) == 16000
        assert WorkflowConfig.validate_max_tokens(16000) == 16000
        for validate in (Config.validate_max_tokens, WorkflowConfig.validate_max_tokens):
            with pytest.raises(ValueError):
                validate(model_ids.MAX_NONSTREAMING_TOKENS + 1)


class TestBedrockMap:
    def test_current_ids(self):
        # Each value is ACTIVE in `aws bedrock list-inference-profiles --region us-east-1` (2026-12-15).
        assert model_ids.BEDROCK_MODEL_IDS["claude-sonnet-5-5"] == "us.anthropic.claude-sonnet-5-5"
        assert model_ids.BEDROCK_MODEL_IDS["claude-opus-5-5"] == "us.anthropic.claude-opus-5-5"
        assert model_ids.BEDROCK_MODEL_IDS["claude-haiku-5-5"] == "us.anthropic.claude-haiku-5-5"
        assert model_ids.BEDROCK_MODEL_IDS["claude-fable-5-2"] == "us.anthropic.claude-fable-5-2"

    def test_opus_4_6_has_v1_suffix_and_opus_4_is_gone(self):
        assert model_ids.BEDROCK_MODEL_IDS["claude-opus-4-6"] == "us.anthropic.claude-opus-4-6-v1"
        assert "claude-opus-4-20250514" not in model_ids.BEDROCK_MODEL_IDS

    def test_every_mapped_value_is_a_bedrock_id(self):
        for plain, bedrock in model_ids.BEDROCK_MODEL_IDS.items():
            assert not model_ids.is_bedrock_model_id(plain)
            assert model_ids.is_bedrock_model_id(bedrock)
            model_ids.validate_model_id(bedrock)

    def test_analyzer_uses_the_same_map(self):
        assert ClaudeAnalyzer.BEDROCK_MODEL_MAPPING is model_ids.BEDROCK_MODEL_IDS


class TestResolve:
    def test_bedrock_maps_plain_ids(self):
        assert model_ids.resolve_model_id("claude-sonnet-5-5", True) == "us.anthropic.claude-sonnet-5-5"

    @pytest.mark.parametrize("model", [
        "global.anthropic.claude-sonnet-5-5",
        "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/a1b2c3d4e5f6",
    ])
    def test_bedrock_keeps_bedrock_ids(self, model):
        assert model_ids.resolve_model_id(model, True) == model

    def test_api_keeps_plain_ids(self):
        assert model_ids.resolve_model_id("claude-sonnet-5-5", False) == "claude-sonnet-5-5"

    def test_api_rejects_bedrock_ids(self):
        with pytest.raises(ValueError, match="CLAUDE_PROVIDER=bedrock"):
            model_ids.resolve_model_id("us.anthropic.claude-sonnet-5-5", False)

    @pytest.mark.parametrize("alias,bedrock_id,api_id", [
        ("claude-sonnet-4-6-20260120", "us.anthropic.claude-sonnet-4-6", "claude-sonnet-4-6"),
        ("claude-opus-4-6-20260120", "us.anthropic.claude-opus-4-6-v1", "claude-opus-4-6"),
    ])
    def test_deprecated_alias_resolves_with_warning(self, alias, bedrock_id, api_id, caplog, monkeypatch):
        monkeypatch.setattr(model_ids, "_warned_aliases", set())
        with caplog.at_level("WARNING", logger="model_ids"):
            assert model_ids.resolve_model_id(alias, True) == bedrock_id
        assert "deprecated" in caplog.text
        assert model_ids.resolve_model_id(alias, False) == api_id

    def test_deprecated_alias_warns_once_per_process(self, caplog, monkeypatch):
        monkeypatch.setattr(model_ids, "_warned_aliases", set())
        with caplog.at_level("WARNING", logger="model_ids"):
            for _ in range(3):
                model_ids.resolve_model_id("claude-sonnet-4-6-20260120", True)
            model_ids.resolve_model_id("claude-sonnet-4-6-20260120", False)
            model_ids.resolve_model_id("claude-opus-4-6-20260120", True)
        warnings = [r for r in caplog.records if "deprecated" in r.getMessage()]
        assert [r.getMessage().split("'")[1] for r in warnings] == [
            "claude-sonnet-4-6-20260120", "claude-opus-4-6-20260120"]

    @pytest.mark.parametrize("name", ["claude-sonnet-4-20250514", "my-proxy-sonnet", "bedrock/claude"])
    def test_proxy_names_pass_through(self, name):
        # ANTHROPIC_BASE_URL (LiteLLM proxy): the proxy owns the model names.
        assert model_ids.resolve_model_id(name, False, via_proxy=True) == name

    @pytest.mark.parametrize("name", ["", None, " x"])
    def test_proxy_still_rejects_empty_or_padded(self, name):
        with pytest.raises(ValueError):
            model_ids.resolve_model_id(name, False, via_proxy=True)

    def test_proxy_flag_ignored_on_bedrock(self):
        with pytest.raises(ValueError):
            model_ids.resolve_model_id("my-proxy-sonnet", True, via_proxy=True)

    def test_api_rejects_bedrock_only_models(self):
        with pytest.raises(ValueError, match="only Bedrock"):
            model_ids.resolve_model_id("claude-sonnet-4-5-20250929", False)
        assert model_ids.resolve_model_id("claude-sonnet-4-5-20250929", True).startswith("us.anthropic.")


def make_response(stop_reason, *blocks):
    response = Mock()
    response.stop_reason = stop_reason
    response.content = list(blocks)
    return response


def api_error(error_class, status):
    request = httpx2.Request("POST", "https://api.example/v1/messages")
    return error_class("boom", response=httpx2.Response(status, request=request), body=None)


def text_block(text):
    return Mock(type="text", text=text)


def thinking_block():
    block = Mock(type="thinking", thinking="")
    del block.text
    return block


class TestAnalyzerStopReason:
    @pytest.fixture
    def analyzer(self, monkeypatch):
        monkeypatch.delenv("CLAUDE_PROVIDER", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)
        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
        # Config reads ANTHROPIC_MODEL at import: pin it so the host env cannot leak in.
        monkeypatch.setattr("investigator.core.config.Config.CLAUDE_MODEL", model_ids.DEFAULT_MODEL)
        with patch("anthropic.Anthropic"):
            analyzer = ClaudeAnalyzer("test-key", Mock())
        analyzer.client = Mock()
        return analyzer

    def test_max_tokens_stop_raises(self, analyzer):
        analyzer.client.messages.create.return_value = make_response("max_tokens", text_block("half an ans"))

        with pytest.raises(TruncatedResponseError, match="max_tokens"):
            analyzer.analyze_with_context("p {repo_structure}", "s")

    @pytest.mark.parametrize("stop_reason", ["refusal", "model_context_window_exceeded", "pause_turn", "tool_use"])
    def test_other_stop_reasons_are_non_retryable(self, analyzer, stop_reason):
        analyzer.client.messages.create.return_value = make_response(stop_reason, text_block("x"))

        with pytest.raises(NonRetryableAnalysisError, match=stop_reason):
            analyzer.analyze_with_context("p {repo_structure}", "s")

    @pytest.mark.parametrize("status,error_class", [
        (400, anthropic.BadRequestError), (404, anthropic.NotFoundError),
        (401, anthropic.AuthenticationError), (403, anthropic.PermissionDeniedError),
    ])
    def test_request_errors_are_non_retryable(self, analyzer, status, error_class):
        analyzer.client.messages.create.side_effect = api_error(error_class, status)

        with pytest.raises(NonRetryableAnalysisError):
            analyzer.analyze_with_context("p {repo_structure}", "s")

    @pytest.mark.parametrize("error", [
        lambda: api_error(anthropic.RateLimitError, 429),
        lambda: api_error(anthropic.InternalServerError, 500),
        lambda: anthropic.APIConnectionError(request=httpx2.Request("POST", "https://x")),
        lambda: RuntimeError("socket closed"),
    ])
    def test_transient_errors_stay_retryable(self, analyzer, error):
        analyzer.client.messages.create.side_effect = error()

        with pytest.raises(Exception) as err:
            analyzer.analyze_with_context("p {repo_structure}", "s")
        assert not isinstance(err.value, NonRetryableAnalysisError)

    def test_thinking_block_first_is_skipped(self, analyzer):
        analyzer.client.messages.create.return_value = make_response(
            "end_turn", thinking_block(), text_block("part 1 "), text_block("part 2"))

        assert analyzer.analyze_with_context("p {repo_structure}", "s") == "part 1 part 2"

    def test_unknown_model_fails_before_any_call(self, analyzer):
        with pytest.raises(NonRetryableAnalysisError, match="Unknown"):
            analyzer.analyze_with_context("p {repo_structure}", "s",
                                          config_overrides={"claude_model": "claude-nope"})
        analyzer.client.messages.create.assert_not_called()


class TestActivityDoesNotSaveTruncated:
    """A max_tokens stop fails the step as non-retryable and nothing is cached."""

    @pytest.fixture(params=["max_tokens", "refusal"])
    def cache(self, request, monkeypatch):
        monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "file")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
        monkeypatch.delenv("CLAUDE_PROVIDER", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)
        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
        # Config reads ANTHROPIC_MODEL at import: pin it so the host env cannot leak in.
        monkeypatch.setattr("investigator.core.config.Config.CLAUDE_MODEL", model_ids.DEFAULT_MODEL)

        cache = MagicMock()
        cache.save_prompt_result.return_value = {"status": "success", "cache_key": "k"}
        context = MagicMock()
        context.get_prompt_and_context.return_value = {
            "prompt_content": "p {repo_structure}", "repo_structure": "s", "context": "",
        }
        client = Mock()
        client.messages.create.return_value = make_response(request.param, text_block("cut off"))

        with patch("activities.investigation_cache.InvestigationCache", return_value=cache), \
             patch("utils.prompt_context.create_prompt_context_manager"), \
             patch("utils.prompt_context.create_prompt_context_from_dict", return_value=context), \
             patch("anthropic.Anthropic", return_value=client):
            yield cache

    async def test_truncated_result_is_not_saved(self, cache):
        request = AnalyzeWithClaudeInput(
            context_dict=PromptContextDict(repo_name="demo", step_name="hl_overview"),
            config_overrides=ClaudeConfigOverrides(force_section="__all__"),
            latest_commit="abcdef1234567",
        )

        with pytest.raises(ApplicationError) as err:
            await ActivityEnvironment().run(acts.analyze_with_claude_context, request)

        assert err.value.non_retryable
        assert "stop" in str(err.value)
        cache.save_prompt_result.assert_not_called()



class TestMissingApiKeyFailsFast:
    """No ANTHROPIC_API_KEY and no Bedrock: a retry reads the same env, so no retry (CORE-11)."""

    async def test_missing_key_is_non_retryable(self, monkeypatch):
        for name in ("ANTHROPIC_API_KEY", "CLAUDE_PROVIDER", "CLAUDE_CODE_USE_BEDROCK"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "file")
        context = MagicMock()
        context.get_prompt_and_context.return_value = {
            "prompt_content": "p {repo_structure}", "repo_structure": "s", "context": "",
        }
        request = AnalyzeWithClaudeInput(
            context_dict=PromptContextDict(repo_name="demo", step_name="hl_overview"),
            config_overrides=ClaudeConfigOverrides(force_section="__all__"),
            latest_commit="abcdef1234567",
        )
        with patch("activities.investigation_cache.InvestigationCache"), \
             patch("utils.prompt_context.create_prompt_context_manager"), \
             patch("utils.prompt_context.create_prompt_context_from_dict", return_value=context):
            with pytest.raises(ApplicationError) as err:
                await ActivityEnvironment().run(acts.analyze_with_claude_context, request)

        assert err.value.non_retryable
        assert "Claude API key not configured" in str(err.value)
