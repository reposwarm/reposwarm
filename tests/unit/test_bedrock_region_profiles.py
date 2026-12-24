"""Bedrock model IDs resolve to an inference profile that exists in the
worker's region (CORE-8).

OBSERVED below is written from `aws bedrock list-inference-profiles
--type-equals SYSTEM_DEFINED --region <r>` (2026-12-15), independently of
the table in src/model_ids.py, so a wrong rule there fails these tests.
DOCUMENTED does the same for the regions read from the Bedrock model cards.
Two profiles are newer than that list and come from the cards too: eu. Fable 5.2
and in. Haiku 5.5.
"""

import os
import sys
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

import model_ids  # noqa: E402
from model_ids import BEDROCK_MODEL_IDS, resolve_model_id  # noqa: E402
from investigator.core.claude_analyzer import ClaudeAnalyzer, NonRetryableAnalysisError  # noqa: E402

# The agreed model table: plain ID -> Bedrock model part.
TABLE = {
    "claude-sonnet-5-5": "anthropic.claude-sonnet-5-5",
    "claude-opus-5-5": "anthropic.claude-opus-5-5",
    "claude-haiku-5-5": "anthropic.claude-haiku-5-5",
    "claude-fable-5-2": "anthropic.claude-fable-5-2",
    "claude-sonnet-4-6": "anthropic.claude-sonnet-4-6",
    "claude-opus-4-6": "anthropic.claude-opus-4-6-v1",
}
# Deprecated aliases the worker still takes, by plain ID.
ALIASES = {"claude-sonnet-4-6": "claude-sonnet-4-6-20260120", "claude-opus-4-6": "claude-opus-4-6-20260120"}

ALL6 = set(TABLE.values())
_US = {m: {"us", "global"} for m in ALL6}
_EU = {m: {"eu", "global"} for m in ALL6}
_AU = {m: {"global"} | ({"au"} if m != "anthropic.claude-fable-5-2" else set()) for m in ALL6}
_JP_HAS = {"anthropic.claude-sonnet-5-5", "anthropic.claude-opus-5-5",
           "anthropic.claude-haiku-5-5", "anthropic.claude-sonnet-4-6"}
_JP = {m: {"global"} | ({"jp"} if m in _JP_HAS else set()) for m in ALL6}
_CA = {m: {"us", "global"} | ({"ca"} if m in {"anthropic.claude-sonnet-5-5", "anthropic.claude-haiku-5-5"} else set())
       for m in ALL6}
_IN = {m: {"global"} | ({"in"} if m == "anthropic.claude-haiku-5-5" else set()) for m in ALL6}
_GLOBAL_ONLY = {m: {"global"} for m in ALL6}

# region -> (own geo prefix, table model -> prefixes that exist there)
OBSERVED = {
    "us-east-1": ("us", _US), "us-east-2": ("us", _US), "us-west-1": ("us", _US), "us-west-2": ("us", _US),
    "ca-central-1": ("ca", _CA),
    "eu-west-1": ("eu", _EU), "eu-west-2": ("eu", _EU), "eu-west-3": ("eu", _EU),
    "eu-central-1": ("eu", _EU), "eu-north-1": ("eu", _EU),
    "ap-southeast-2": ("au", _AU),
    "ap-northeast-1": ("jp", _JP), "ap-northeast-3": ("jp", _JP),
    "ap-south-1": ("in", _IN),
    "ap-northeast-2": (None, _GLOBAL_ONLY), "ap-southeast-1": (None, _GLOBAL_ONLY),
    "sa-east-1": (None, _GLOBAL_ONLY),
}
US_REGIONS = ["us-east-1", "us-east-2", "us-west-1", "us-west-2"]


def _shapes(plain):
    """Every input shape that names this model: plain, alias, us. profile ID."""
    yield plain
    if plain in ALIASES:
        yield ALIASES[plain]
    yield f"us.{TABLE[plain]}"


CASES = [(region, plain, given) for region in OBSERVED for plain in TABLE for given in _shapes(plain)]


@pytest.mark.parametrize("region,plain,given", CASES)
def test_resolves_to_a_profile_that_exists_in_the_region(region, plain, given):
    geo, have = OBSERVED[region]
    model = TABLE[plain]
    resolved = resolve_model_id(given, use_bedrock=True, region=region)
    prefix, _, part = resolved.partition(".")
    assert part == model, "same model, never a different one"
    assert prefix in have[model], f"{resolved} does not exist in {region}"
    if region in US_REGIONS or "us" in have[model]:
        assert resolved == f"us.{model}", "us. exists here: same as main"
    else:
        assert prefix == (geo if geo in have[model] else "global")


@pytest.mark.parametrize("region", sorted(OBSERVED))
@pytest.mark.parametrize("plain", sorted(BEDROCK_MODEL_IDS))
def test_global_is_never_chosen_while_a_narrower_profile_is_recorded(region, plain):
    model = BEDROCK_MODEL_IDS[plain].split(".", 1)[1]
    recorded = {p for p, models in model_ids.BEDROCK_REGION_PROFILES.get(region, {}).items() if model in models}
    for given in (plain, BEDROCK_MODEL_IDS[plain]):
        try:
            resolved = resolve_model_id(given, use_bedrock=True, region=region)
        except ValueError:
            assert not recorded and model not in model_ids.BEDROCK_GLOBAL_MODELS
            continue
        if recorded or region in US_REGIONS:
            assert not resolved.startswith("global."), f"{given} widened to global. in {region}"


# Regions read from the model cards in the Bedrock User Guide (2026-12-24):
# region -> {prefix: the plain IDs that get it}; every other model gets global.
_NEW_EU = {"eu": {
    "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2", "claude-opus-5",
    "claude-sonnet-5", "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-4-6",
    "claude-haiku-4-5", "claude-haiku-4-5-20251001", "claude-opus-4-5", "claude-opus-4-5-20251101",
    "claude-sonnet-4-5-20250929"}}
DOCUMENTED = {
    "eu-central-2": _NEW_EU, "eu-south-1": _NEW_EU, "eu-south-2": _NEW_EU,
    "ap-southeast-4": {"au": {
        "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5", "claude-sonnet-5",
        "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-4-6", "claude-haiku-4-5",
        "claude-haiku-4-5-20251001", "claude-sonnet-4-5-20250929"}},
    "ap-southeast-6": {"au": {
        "claude-opus-4-6", "claude-sonnet-4-6", "claude-haiku-4-5", "claude-haiku-4-5-20251001",
        "claude-sonnet-4-5-20250929"}},
    "ap-south-2": {"in": {
        "claude-haiku-5-5", "claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5", "claude-haiku-4-5-20251001"}},
    "ca-west-1": {"ca": {"claude-sonnet-5-5", "claude-haiku-5-5"},
                  "us": {"claude-fable-5-2", "claude-fable-5-1", "claude-fable-5", "claude-opus-5-5",
                         "claude-opus-5", "claude-sonnet-5", "claude-opus-4-8", "claude-opus-4-7",
                         "claude-opus-4-6", "claude-sonnet-4-6"}},
}


@pytest.mark.parametrize("region", sorted(DOCUMENTED))
@pytest.mark.parametrize("plain", sorted(set(BEDROCK_MODEL_IDS) - {"claude-opus-4-1-20250805"}))
def test_documented_region_uses_its_own_area_before_global(region, plain):
    us_id = BEDROCK_MODEL_IDS[plain]
    prefix = next((p for p, plains in DOCUMENTED[region].items() if plain in plains), "global")
    for given in (plain, us_id):
        assert resolve_model_id(given, True, region=region) == f"{prefix}.{us_id.split('.', 1)[1]}"


@pytest.mark.parametrize("plain", sorted(BEDROCK_MODEL_IDS))
def test_ca_central_1_equals_main_for_every_mapped_model(plain):
    for given in (plain, BEDROCK_MODEL_IDS[plain]):
        if plain == "claude-opus-4-1-20250805":
            continue  # main sends us. Opus 4.1, which ca-central-1 does not list; it fails either way
        assert resolve_model_id(given, True, region="ca-central-1") == BEDROCK_MODEL_IDS[plain]


@pytest.fixture
def fresh_log():
    model_ids._logged_rewrites.clear()
    yield
    model_ids._logged_rewrites.clear()


@pytest.mark.parametrize("given,region,expect_log", [
    ("us.anthropic.claude-sonnet-5-5", "eu-west-1", True),    # explicit us. rewritten
    ("claude-fable-5-1", "eu-west-1", True),                  # global. chosen
    ("claude-sonnet-5-5", "me-central-1", True),              # global. chosen (unlisted region)
    ("claude-sonnet-5-5", "eu-west-1", False),                # plain -> eu.: no widening
    ("us.anthropic.claude-opus-5-5", "ca-central-1", False),  # unchanged
    ("claude-sonnet-5-5", "us-east-1", False),
    ("eu.anthropic.claude-sonnet-5-5", "eu-west-1", False),
])
def test_rewrite_or_global_logs_one_line(fresh_log, caplog, given, region, expect_log):
    with caplog.at_level("WARNING", logger="model_ids"):
        for _ in range(3):
            used = resolve_model_id(given, True, region=region)
    lines = [r.getMessage() for r in caplog.records if r.name == "model_ids"]
    if expect_log:
        assert len(lines) == 1, lines
        assert given in lines[0] and used in lines[0] and region in lines[0]
    else:
        assert lines == []


@pytest.mark.parametrize("region", US_REGIONS + ["", None, "us-gov-west-1", "us-gov-east-1", "cn-north-1",
                                                 "cn-northwest-1"])
@pytest.mark.parametrize("plain", sorted(BEDROCK_MODEL_IDS))
def test_us_govcloud_china_and_no_region_keep_mains_output(region, plain):
    assert resolve_model_id(plain, use_bedrock=True, region=region) == BEDROCK_MODEL_IDS[plain]
    us_id = BEDROCK_MODEL_IDS[plain]
    assert resolve_model_id(us_id, use_bedrock=True, region=region) == us_id


def test_default_region_argument_is_mains_behaviour():
    assert resolve_model_id("claude-sonnet-5-5", use_bedrock=True) == "us.anthropic.claude-sonnet-5-5"


@pytest.mark.parametrize("given", [
    "eu.anthropic.claude-sonnet-5-5",
    "global.anthropic.claude-fable-5-2",
    "apac.anthropic.claude-sonnet-4-6",
    "anthropic.claude-sonnet-5-5",
    "arn:aws:bedrock:eu-west-1:123456789012:inference-profile/us.anthropic.claude-sonnet-5-5",
    "arn:aws:bedrock:eu-west-1:123456789012:application-inference-profile/abc123",
    "arn:aws:bedrock:eu-west-1::foundation-model/anthropic.claude-sonnet-5-5",
])
def test_explicit_prefix_or_arn_is_passed_through(given):
    assert resolve_model_id(given, use_bedrock=True, region="eu-west-1") == given


def test_upper_case_and_padded_region_are_read_as_lower_case():
    assert resolve_model_id("claude-sonnet-5-5", True, region=" EU-WEST-1 ") == "eu.anthropic.claude-sonnet-5-5"


def test_ca_central_1_keeps_us_for_plain_and_us_ids():
    assert resolve_model_id("us.anthropic.claude-opus-5-5", True, region="ca-central-1") == "us.anthropic.claude-opus-5-5"
    assert resolve_model_id("claude-sonnet-4-6", True, region="ca-central-1") == "us.anthropic.claude-sonnet-4-6"
    assert resolve_model_id("claude-sonnet-5-5", True, region="ca-central-1") == "us.anthropic.claude-sonnet-5-5"


def test_unknown_commercial_region_gets_global():
    assert resolve_model_id("claude-sonnet-5-5", True, region="me-central-1") == "global.anthropic.claude-sonnet-5-5"


def test_model_with_no_profile_in_region_fails_naming_model_and_region():
    # Opus 4.1 has only us. profiles (no eu. and no global.).
    with pytest.raises(ValueError) as err:
        resolve_model_id("claude-opus-4-1-20250805", True, region="eu-west-1")
    assert "claude-opus-4-1-20250805" in str(err.value) and "eu-west-1" in str(err.value)


def test_opus_4_1_has_no_profile_in_calgary():
    with pytest.raises(ValueError, match="ca-west-1"):
        resolve_model_id("claude-opus-4-1-20250805", True, region="ca-west-1")


def test_calgary_log_does_not_say_the_us_profile_is_missing(fresh_log, caplog):
    with caplog.at_level("WARNING", logger="model_ids"):
        resolve_model_id("us.anthropic.claude-haiku-5-5", True, region="ca-west-1")
    assert "ca.anthropic.claude-haiku-5-5" in caplog.text and "does not exist" not in caplog.text


def test_claude_api_and_proxy_ignore_the_region():
    assert resolve_model_id("claude-sonnet-5-5", False, region="eu-west-1") == "claude-sonnet-5-5"
    with pytest.raises(ValueError, match="Bedrock ID"):
        resolve_model_id("us.anthropic.claude-sonnet-5-5", False, region="eu-west-1")
    assert resolve_model_id("claude-sonnet-5-5", False, via_proxy=True, region="eu-west-1") == "claude-sonnet-5-5"
    assert resolve_model_id("us.anthropic.claude-sonnet-5-5", False, via_proxy=True,
                            region="eu-west-1") == "us.anthropic.claude-sonnet-5-5"


@pytest.mark.parametrize("env,expected", [
    ({"AWS_REGION": "eu-west-1"}, "eu.anthropic.claude-sonnet-5-5"),
    ({"AWS_DEFAULT_REGION": "ap-southeast-2"}, "au.anthropic.claude-sonnet-5-5"),
    ({"AWS_REGION": "sa-east-1", "AWS_DEFAULT_REGION": "eu-west-1"}, "global.anthropic.claude-sonnet-5-5"),
    ({}, "us.anthropic.claude-sonnet-5-5"),
])
def test_analyzer_uses_the_bedrock_client_region(env, expected):
    with patch.dict(os.environ, {"CLAUDE_CODE_USE_BEDROCK": "1", **env}, clear=True):
        with patch("anthropic.AnthropicBedrock") as bedrock:
            analyzer = ClaudeAnalyzer("unused", Mock())
            assert analyzer._get_model_id("claude-sonnet-5-5") == expected
            bedrock.assert_called_once_with(aws_region=model_ids.bedrock_region())


def test_analyzer_fails_once_when_no_profile_exists():
    with patch.dict(os.environ, {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "eu-west-1"}, clear=True):
        with patch("anthropic.AnthropicBedrock"):
            analyzer = ClaudeAnalyzer("unused", Mock())
            with patch.object(analyzer, "client") as client:
                with pytest.raises(NonRetryableAnalysisError, match="eu-west-1"):
                    analyzer.analyze_with_context("p {repo_structure}", "s",
                                                  config_overrides={"claude_model": "claude-opus-4-1-20250805"})
                client.messages.create.assert_not_called()


def _validate(env):
    import worker
    with patch.dict(os.environ, {"CLAUDE_CODE_USE_BEDROCK": "1", "ANTHROPIC_MODEL": "claude-sonnet-5-5", **env},
                    clear=True):
        with patch("boto3.client"):
            _errors, warnings = worker.validate_environment()
    return [w for w in warnings if "region" in w.lower() or "REGION" in w]


def test_worker_region_message_names_what_bedrock_really_uses():
    assert _validate({"AWS_REGION": "eu-west-1", "AWS_DEFAULT_REGION": "eu-west-1"}) == []
    assert _validate({"AWS_REGION": "eu-west-1"}) == []  # the table falls back to AWS_REGION
    assert any("Bedrock uses 'us-east-1'" in w for w in _validate({}))
    assert "AWS_DEFAULT_REGION and AWS_REGION not set: DynamoDB uses 'us-east-1'" in _validate({})
    assert any("set but empty" in w for w in _validate({"AWS_REGION": ""}))
