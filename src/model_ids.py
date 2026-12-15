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
"""

import re
from typing import Optional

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

# us.anthropic.claude-sonnet-5-5, global.anthropic.claude-sonnet-4-6,
# anthropic.claude-haiku-4-5-20251001-v1:0, ...
_BEDROCK_ID = re.compile(r"^(?:[a-z]{2,6}(?:-[a-z]+)?\.)?anthropic\.(claude-[a-z0-9.-]+?)(?:-v\d+(?::\d+)?)?$")
# arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-sonnet-5-5
# arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/abc123
# arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-5-5
_BEDROCK_ARN = re.compile(
    r"^arn:aws[a-z-]*:bedrock:[a-z0-9-]+:\d{0,12}:"
    r"(?:inference-profile|application-inference-profile|foundation-model)/[A-Za-z0-9.:_-]+$"
)


def is_bedrock_model_id(model_name: str) -> bool:
    """True for a Bedrock model ID, inference profile ID or Bedrock ARN."""
    return bool(_BEDROCK_ID.match(model_name) or _BEDROCK_ARN.match(model_name))


def _known_models() -> str:
    return ", ".join(BEDROCK_MODEL_IDS)


def validate_model_id(model_name) -> str:
    """Check that a model ID is one we know, in Claude API or Bedrock form.

    Accepts a plain ID from BEDROCK_MODEL_IDS, a Bedrock model or inference
    profile ID (us./eu./apac./global./... prefix or none), or a Bedrock ARN.
    The provider is not checked here; resolve_model_id() does that.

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
        if _BEDROCK_ARN.match(model_name):
            return model_name
        raise ValueError(f"Invalid Claude model {model_name!r}: not a Bedrock inference profile "
                         f"or foundation model ARN")

    bedrock = _BEDROCK_ID.match(model_name)
    base = bedrock.group(1) if bedrock else model_name
    if base in RETIRED_MODELS or base.startswith(("claude-3-", "claude-2", "claude-instant")):
        raise ValueError(f"Claude model {model_name!r} is retired. Use {DEFAULT_MODEL} "
                         f"or another current model: {_known_models()}")
    if bedrock:
        return model_name
    if model_name in BEDROCK_MODEL_IDS:
        return model_name
    raise ValueError(f"Unknown Claude model {model_name!r}. Known models: {_known_models()} "
                     f"(or a Bedrock ID such as {BEDROCK_MODEL_IDS[DEFAULT_MODEL]})")


def resolve_model_id(model_name: str, use_bedrock: bool) -> str:
    """Return the model ID to send to the provider in use.

    On Bedrock, a plain ID becomes its Bedrock ID and a Bedrock ID is kept.
    On the Claude API, the plain ID is kept and a Bedrock ID is an error.

    Raises:
        ValueError: when the model is invalid or does not fit the provider.
    """
    validate_model_id(model_name)
    if use_bedrock:
        if is_bedrock_model_id(model_name):
            return model_name
        return BEDROCK_MODEL_IDS[model_name]
    if is_bedrock_model_id(model_name):
        raise ValueError(f"Claude model {model_name!r} is a Bedrock ID, but the provider is the "
                         f"Claude API. Set CLAUDE_PROVIDER=bedrock, or use a plain ID such as "
                         f"{DEFAULT_MODEL}")
    if model_name in BEDROCK_ONLY_MODELS:
        raise ValueError(f"Claude model {model_name!r} is retired on the Claude API (only Bedrock "
                         f"still serves it). Use {DEFAULT_MODEL}")
    return model_name


def bedrock_model_id(model_name: str) -> Optional[str]:
    """The Bedrock ID for a plain model ID, or None if there is none."""
    return BEDROCK_MODEL_IDS.get(model_name)
