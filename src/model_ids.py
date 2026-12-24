"""
Claude model IDs: the one place that lists them, validates them and maps
them to Amazon Bedrock IDs.

Pure Python (standard library only), so Temporal workflows can import it
inside their sandbox. Used by:
- investigator.core.config.Config (worker settings)
- workflow_config.WorkflowConfig (workflow request overrides)
- investigator.core.claude_analyzer.ClaudeAnalyzer (the model ID sent to the API)

Sources (read 2026-12-15):
- Claude API IDs: https://platform.claude.com/docs/en/about-claude/models/overview
- Bedrock IDs: `aws bedrock list-inference-profiles --region us-east-1`
  (every us.anthropic.* ID below was ACTIVE) and
  `aws bedrock list-foundation-models --by-provider anthropic --region us-east-1`
  (Sonnet 4.5, Opus 4.5 and Opus 4.1 are LEGACY there).
- Which profiles exist outside the US: see BEDROCK_REGION_PROFILES.
"""

import logging
import os
import re

_log = logging.getLogger(__name__)

# Deprecated aliases already warned about in this process (warn once each).
_warned_aliases: set = set()

DEFAULT_MODEL = "claude-sonnet-5-5"

# Analyses use non-streaming requests. The anthropic SDK refuses those when
# max_tokens implies more than 10 minutes of output (60*60*max_tokens/128000
# > 600, so above about 21333 tokens).
# shortcut: non-streaming caps max_tokens; switch to messages.stream() to go higher.
MAX_NONSTREAMING_TOKENS = 21000

# Plain model ID (as the Claude API takes it) -> Bedrock cross-region
# inference profile ID. A plain ID that is missing here is unknown.
BEDROCK_MODEL_IDS = {
    # Claude 5 family (current)
    "claude-fable-5-2": "us.anthropic.claude-fable-5-2",
    "claude-opus-5-5": "us.anthropic.claude-opus-5-5",
    "claude-sonnet-5-5": "us.anthropic.claude-sonnet-5-5",
    "claude-haiku-5-5": "us.anthropic.claude-haiku-5-5",
    # Older models that still work
    "claude-fable-5-1": "us.anthropic.claude-fable-5-1",
    "claude-fable-5": "us.anthropic.claude-fable-5",
    "claude-opus-5": "us.anthropic.claude-opus-5",
    "claude-sonnet-5": "us.anthropic.claude-sonnet-5",
    "claude-opus-4-8": "us.anthropic.claude-opus-4-8",
    "claude-opus-4-7": "us.anthropic.claude-opus-4-7",
    "claude-opus-4-6": "us.anthropic.claude-opus-4-6-v1",
    "claude-sonnet-4-6": "us.anthropic.claude-sonnet-4-6",
    "claude-haiku-4-5": "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    "claude-haiku-4-5-20251001": "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    # Deprecated on the Claude API (retires 2027-01-22); LEGACY on Bedrock
    "claude-opus-4-5": "us.anthropic.claude-opus-4-5-20251101-v1:0",
    "claude-opus-4-5-20251101": "us.anthropic.claude-opus-4-5-20251101-v1:0",
    # Retired on the Claude API; Bedrock still serves them (LEGACY)
    "claude-sonnet-4-5-20250929": "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "claude-opus-4-1-20250805": "us.anthropic.claude-opus-4-1-20250805-v1:0",
}

# Plain IDs that only Bedrock still serves.
BEDROCK_ONLY_MODELS = frozenset({
    "claude-sonnet-4-5-20250929",
    "claude-opus-4-1-20250805",
})

# Retired everywhere. Named so the error can say "retired", not just "unknown".
RETIRED_MODELS = frozenset({
    "claude-sonnet-4-20250514",
    "claude-opus-4-20250514",
    "claude-3-7-sonnet-20250219",
    "claude-3-5-sonnet-20241022",
    "claude-3-5-sonnet-20240620",
    "claude-3-5-haiku-20241022",
    "claude-3-opus-20240229",
    "claude-3-sonnet-20240229",
    "claude-3-haiku-20240307",
})

# Old IDs that are not real Claude API IDs but worked through the old Bedrock
# map (claude-sonnet-4-6-20260120 was the default before CORE-3). They keep
# working and log a warning.
DEPRECATED_ALIASES = {
    "claude-sonnet-4-6-20260120": "claude-sonnet-4-6",
    "claude-opus-4-6-20260120": "claude-opus-4-6",
}

# The model part of every Bedrock ID we map, e.g. "anthropic.claude-opus-4-6-v1".
# These are exactly the 16 Anthropic models in `aws bedrock list-foundation-models`.
BEDROCK_MODELS = frozenset(bedrock_id.split(".", 1)[1] for bedrock_id in BEDROCK_MODEL_IDS.values())

# Cross-region inference profile prefixes, seen in list-inference-profiles
# across regions (us, eu, jp, au, ca, in, global) plus apac and us-gov from
# the Bedrock docs.
BEDROCK_PREFIXES = frozenset({"us", "us-gov", "eu", "apac", "jp", "au", "ca", "in", "global"})

# [prefix.]anthropic.<model>: us.anthropic.claude-sonnet-5-5, anthropic.claude-haiku-4-5-20251001-v1:0
_BEDROCK_ID = re.compile(r"^(?:([a-z]+(?:-[a-z]+)?)\.)?(anthropic\.claude-[a-z0-9.:-]+)$")
_VERSION_SUFFIX = re.compile(r"-v\d+(?::\d+)?$")
# arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-sonnet-5-5
# arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/abc123
# arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-5-5
_BEDROCK_ARN = re.compile(
    r"^arn:aws[a-z-]*:bedrock:[a-z0-9-]+:\d{0,12}:"
    r"(inference-profile|application-inference-profile|foundation-model)/([A-Za-z0-9.:_-]+)$"
)


# Bedrock system-defined inference profiles per region, read with
# `aws bedrock list-inference-profiles --type-equals SYSTEM_DEFINED --region <r>`
# on 2026-12-15 in 17 commercial regions. Region -> {prefix: the models with a
# profile of that prefix there}, `global.` left out (see BEDROCK_GLOBAL_MODELS).
# US regions are not listed: there the `us.` IDs above are used as before.
# The last block was read on 2026-12-24 from each model's card in the Bedrock User
# Guide (docs.aws.amazon.com/bedrock/latest/userguide/model-cards.html), not live.
# Two profiles in the first block are newer than its list and come from the same
# cards and from AWS's announcements, all read on 2026-12-24:
# - eu. Fable 5.2, posted Dec 23, 2026: "now available on Amazon Bedrock with Europe
#   (EU) geographic cross-Region inference"; card: "Geo: EU ... Geo inference ID:
#   eu.anthropic.claude-fable-5-2", from all eight EU regions below.
#   https://aws.amazon.com/about-aws/whats-new/2026/12/claude-fable-mythos-bedrock-eu/
# - in. Haiku 5.5, posted Dec 15, 2026: "through India geographic cross-Region
#   inference in the Asia Pacific (Mumbai) and Asia Pacific (Hyderabad) Regions";
#   card: "Geo: India ... Geo inference ID: in.anthropic.claude-haiku-5-5".
#   https://aws.amazon.com/about-aws/whats-new/2026/12/bedrock-claude-haiku-india-cris/
# Copies to change with it: reposwarm-api src/utils/bedrock-region.ts, reposwarm-askbox src/models.py.
# shortcut: a static list; re-read it when a model or region is added.
_EU_MODELS = frozenset({
    "anthropic.claude-fable-5-2",
    "anthropic.claude-opus-5-5", "anthropic.claude-sonnet-5-5", "anthropic.claude-haiku-5-5",
    "anthropic.claude-opus-5", "anthropic.claude-sonnet-5", "anthropic.claude-opus-4-8",
    "anthropic.claude-opus-4-7", "anthropic.claude-opus-4-6-v1", "anthropic.claude-sonnet-4-6",
    "anthropic.claude-haiku-4-5-20251001-v1:0", "anthropic.claude-opus-4-5-20251101-v1:0",
    "anthropic.claude-sonnet-4-5-20250929-v1:0",
})
_JP_MODELS = frozenset({
    "anthropic.claude-opus-5-5", "anthropic.claude-sonnet-5-5", "anthropic.claude-haiku-5-5",
    "anthropic.claude-opus-4-8", "anthropic.claude-opus-4-7", "anthropic.claude-sonnet-4-6",
    "anthropic.claude-haiku-4-5-20251001-v1:0", "anthropic.claude-sonnet-4-5-20250929-v1:0",
})
_AU_MODELS = _EU_MODELS - {"anthropic.claude-fable-5-2", "anthropic.claude-opus-4-5-20251101-v1:0"}
_OPUS_4_1 = "anthropic.claude-opus-4-1-20250805-v1:0"
_CA_MODELS = frozenset({"anthropic.claude-sonnet-5-5", "anthropic.claude-haiku-5-5"})
_IN_MODELS = frozenset({"anthropic.claude-haiku-5-5", "anthropic.claude-opus-5", "anthropic.claude-sonnet-5",
                        "anthropic.claude-haiku-4-5-20251001-v1:0"})
BEDROCK_REGION_PROFILES = {
    "eu-west-1": {"eu": _EU_MODELS},
    "eu-west-2": {"eu": _EU_MODELS},
    "eu-west-3": {"eu": _EU_MODELS},
    "eu-central-1": {"eu": _EU_MODELS},
    "eu-north-1": {"eu": _EU_MODELS},
    "ap-northeast-1": {"jp": _JP_MODELS},
    "ap-northeast-3": {"jp": _JP_MODELS},
    "ap-southeast-2": {"au": _AU_MODELS},
    "ca-central-1": {"us": BEDROCK_MODELS - {_OPUS_4_1},
                     "ca": _CA_MODELS},
    "ap-south-1": {"in": _IN_MODELS},
    "ap-northeast-2": {},
    "ap-southeast-1": {},
    "sa-east-1": {},
    # From the model cards:
    "eu-central-2": {"eu": _EU_MODELS},
    "eu-south-1": {"eu": _EU_MODELS},
    "eu-south-2": {"eu": _EU_MODELS},
    "ap-southeast-4": {"au": _AU_MODELS},
    "ap-southeast-6": {"au": frozenset({
        "anthropic.claude-opus-4-6-v1", "anthropic.claude-sonnet-4-6",
        "anthropic.claude-haiku-4-5-20251001-v1:0", "anthropic.claude-sonnet-4-5-20250929-v1:0"})},
    "ap-south-2": {"in": _IN_MODELS},
    # us. is left out for the two models that have ca., so their text stays in Canada.
    "ca-west-1": {"ca": _CA_MODELS,
                  "us": BEDROCK_MODELS - _CA_MODELS - {
                      _OPUS_4_1, "anthropic.claude-haiku-4-5-20251001-v1:0",
                      "anthropic.claude-opus-4-5-20251101-v1:0", "anthropic.claude-sonnet-4-5-20250929-v1:0"}},
}
# `global.` profiles: the same list in all 17 regions and in the cards, every model we map but Opus 4.1.
BEDROCK_GLOBAL_MODELS = BEDROCK_MODELS - {_OPUS_4_1}

# (given, used, region) already logged in this process (log once each).
_logged_rewrites: set = set()


def bedrock_region() -> str:
    """The region the worker's Bedrock client uses (same lookup as ClaudeAnalyzer).

    AWS_REGION, else AWS_DEFAULT_REGION, else us-east-1. An AWS_REGION that is
    set but empty gives "" (no fallback), as before.
    """
    return os.getenv('AWS_REGION', os.getenv('AWS_DEFAULT_REGION', 'us-east-1'))


def _profile_for_region(model_name: str, bedrock_id: str, region) -> str:
    """Return a `us.` Bedrock ID as a profile for the same model that exists in `region`.

    Two rules:
    1. Never change what works: the `us.` ID is kept where the table lists `us.`
       (ca-central-1, most models in ca-west-1). US regions (including GovCloud),
       China, ISO, EUSC and an empty region keep it as before.
    2. Never widen routing silently: `global.` is used only when no narrower
       profile for the model exists in the region. Picking `global.`, or
       changing a `us.` ID the caller gave, logs one line.

    Any other ID is returned unchanged. A commercial region not in
    BEDROCK_REGION_PROFILES gets `global.`.

    Raises:
        ValueError: when the model has no profile in the region.
    """
    match = _BEDROCK_ID.match(bedrock_id)
    region = (region or "").strip().lower()
    if not match or match.group(1) != "us" or not region:
        return bedrock_id
    if region.startswith(("us-", "cn-", "eusc-")) or "-iso" in region:
        return bedrock_id
    model = match.group(2)
    profiles = BEDROCK_REGION_PROFILES.get(region)
    narrower = sorted(prefix for prefix, models in (profiles or {}).items() if model in models)
    if "us" in narrower:
        return bedrock_id
    if narrower:
        resolved, why = f"{narrower[0]}.{model}", "the region's own profile for this model"
    elif model in BEDROCK_GLOBAL_MODELS:
        resolved = f"global.{model}"
        why = ("no narrower profile for this model there" if profiles is not None
               else "region not in the profile table")
    else:
        raise ValueError(f"Claude model {model_name!r} has no Bedrock inference profile in region "
                         f"{region!r} (no regional or global. profile for {model!r}). "
                         f"Use another model, such as {DEFAULT_MODEL}, or another region")
    if (resolved.startswith("global.") or model_name == bedrock_id) \
            and (model_name, resolved, region) not in _logged_rewrites:
        _logged_rewrites.add((model_name, resolved, region))
        _log.warning(f"Bedrock model {model_name!r} -> {resolved!r} in region {region!r}: {why}")
    return resolved


def is_bedrock_model_id(model_name: str) -> bool:
    """True for a Bedrock model ID, inference profile ID or Bedrock ARN (shape only)."""
    return bool(_BEDROCK_ID.match(model_name) or _BEDROCK_ARN.match(model_name))


def _known_models() -> str:
    return ", ".join(BEDROCK_MODEL_IDS)


def _retired(base: str) -> bool:
    return base in RETIRED_MODELS or base.startswith(("claude-3-", "claude-2", "claude-instant"))


def _check_bedrock_id(model_name: str, bedrock_id: str, prefix_allowed: bool) -> None:
    """Raise unless bedrock_id is [prefix.]anthropic.<a model we map>."""
    match = _BEDROCK_ID.match(bedrock_id)
    if not match:
        raise ValueError(f"Unknown Claude model {model_name!r}: not an Anthropic Bedrock model ID")
    prefix, model = match.groups()
    if _retired(_VERSION_SUFFIX.sub("", model.split(".", 1)[1])):
        raise ValueError(f"Claude model {model_name!r} is retired. Use {DEFAULT_MODEL} "
                         f"or another current model: {_known_models()}")
    if prefix is not None and (not prefix_allowed or prefix not in BEDROCK_PREFIXES):
        raise ValueError(f"Unknown Claude model {model_name!r}: unknown Bedrock region prefix "
                         f"{prefix!r} (known: {', '.join(sorted(BEDROCK_PREFIXES))})")
    if model not in BEDROCK_MODELS:
        raise ValueError(f"Unknown Claude model {model_name!r}: {model!r} is not a known Bedrock "
                         f"model. Known: {', '.join(sorted(BEDROCK_MODELS))}")


def validate_model_id(model_name) -> str:
    """Check that a model ID is one we know, in Claude API or Bedrock form.

    Accepts a plain ID from BEDROCK_MODEL_IDS or DEPRECATED_ALIASES; a Bedrock
    model or inference profile ID whose model part is one we map, with a known
    region prefix or none; an inference-profile or foundation-model ARN with
    the same check; or an application-inference-profile ARN (opaque, passed
    through). The provider is not checked here; resolve_model_id() does that.

    Returns:
        The model ID, unchanged.

    Raises:
        ValueError: with the reason and the IDs that would work.
    """
    if not isinstance(model_name, str) or not model_name:
        raise ValueError(f"Invalid Claude model {model_name!r}: it must be a non-empty string. "
                         f"Default: {DEFAULT_MODEL}")
    if model_name != model_name.strip():
        raise ValueError(f"Invalid Claude model {model_name!r}: remove the spaces around it")
    if model_name != model_name.lower() and not model_name.startswith("arn:"):
        raise ValueError(f"Invalid Claude model {model_name!r}: model IDs are lowercase "
                         f"(did you mean {model_name.lower()!r}?)")

    if model_name.startswith("arn:"):
        arn = _BEDROCK_ARN.match(model_name)
        if not arn:
            raise ValueError(f"Invalid Claude model {model_name!r}: not a Bedrock inference profile "
                             f"or foundation model ARN")
        kind, resource = arn.groups()
        if kind != "application-inference-profile":
            _check_bedrock_id(model_name, resource, prefix_allowed=(kind == "inference-profile"))
        return model_name

    if "anthropic." in model_name:
        _check_bedrock_id(model_name, model_name, prefix_allowed=True)
        return model_name
    if _retired(model_name):
        raise ValueError(f"Claude model {model_name!r} is retired. Use {DEFAULT_MODEL} "
                         f"or another current model: {_known_models()}")
    if model_name in BEDROCK_MODEL_IDS or model_name in DEPRECATED_ALIASES:
        return model_name
    raise ValueError(f"Unknown Claude model {model_name!r}. Known models: {_known_models()} "
                     f"(or a Bedrock ID such as {BEDROCK_MODEL_IDS[DEFAULT_MODEL]})")


def resolve_model_id(model_name: str, use_bedrock: bool, via_proxy: bool = False,
                     region=None) -> str:
    """Return the model ID to send to the provider in use.

    On Bedrock, a plain ID becomes its Bedrock ID and a Bedrock ID is kept.
    region: the Bedrock client's region (bedrock_region()). Outside the US a
    `us.` ID (given, or mapped from a plain ID) becomes the same model's profile
    in that region; other prefixes and ARNs are kept. See _profile_for_region.
    On the Claude API, the plain ID is kept and a Bedrock ID is an error.
    A deprecated alias resolves to its model, with a warning.

    via_proxy: the Claude API client goes to ANTHROPIC_BASE_URL (for example
    a LiteLLM proxy). The proxy defines its own model names, so any non-empty
    name without spaces is sent as given, as before CORE-3.

    Raises:
        ValueError: when the model is invalid or does not fit the provider.
    """
    if via_proxy and not use_bedrock:
        if not isinstance(model_name, str) or not model_name or model_name != model_name.strip():
            raise ValueError(f"Invalid Claude model {model_name!r}: it must be a non-empty string "
                             f"without spaces around it")
        return model_name
    validate_model_id(model_name)
    if model_name in DEPRECATED_ALIASES:
        target = DEPRECATED_ALIASES[model_name]
        if model_name not in _warned_aliases:
            _warned_aliases.add(model_name)
            _log.warning(f"Claude model {model_name!r} is deprecated and not a real model ID; "
                         f"using {target!r}. Set ANTHROPIC_MODEL to {target!r} or {DEFAULT_MODEL!r}.")
        model_name = target
    if use_bedrock:
        if model_name.startswith("arn:"):
            return model_name
        bedrock_id = model_name if is_bedrock_model_id(model_name) else BEDROCK_MODEL_IDS[model_name]
        return _profile_for_region(model_name, bedrock_id, region)
    if is_bedrock_model_id(model_name):
        raise ValueError(f"Claude model {model_name!r} is a Bedrock ID, but the provider is the "
                         f"Claude API. Set CLAUDE_PROVIDER=bedrock, or use a plain ID such as "
                         f"{DEFAULT_MODEL}")
    if model_name in BEDROCK_ONLY_MODELS:
        raise ValueError(f"Claude model {model_name!r} is retired on the Claude API (only Bedrock "
                         f"still serves it). Use {DEFAULT_MODEL}")
    return model_name

