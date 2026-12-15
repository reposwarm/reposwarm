"""
Claude API integration for the Claude Investigator.
"""

import os
import re
from typing import Optional
from .config import Config

try:
    from model_ids import BEDROCK_MODEL_IDS, bedrock_region, resolve_model_id
except ImportError:  # imported as src.investigator... without src on sys.path
    from src.model_ids import BEDROCK_MODEL_IDS, bedrock_region, resolve_model_id


CONTEXT_PLACEHOLDER = "{previous_context}"

# The shared prompts end with this block. A missing context placeholder is
# put before it, so the context comes before the repository data.
REPO_STRUCTURE_SECTION = "\n---\n\n## Repository Structure and Files"


class NonRetryableAnalysisError(Exception):
    """An analysis error that the same request cannot fix on a retry.

    The activity reports these to Temporal as non-retryable.
    """


class TruncatedResponseError(NonRetryableAnalysisError):
    """Claude stopped at max_tokens, so the analysis is incomplete.

    Retrying with the same max_tokens is likely to stop again, so the
    activity reports this as non-retryable instead of saving the text.
    """


# API errors that a retry of the same request cannot fix (bad request, unknown
# model, bad credentials, no access). Rate limits, 5xx and timeouts stay
# retryable.
_NON_RETRYABLE_API_ERRORS = ("BadRequestError", "NotFoundError", "AuthenticationError",
                             "PermissionDeniedError", "UnprocessableEntityError")


def ensure_context_placeholder(prompt_template: str, previous_context: Optional[str],
                               logger=None) -> str:
    """
    Make sure that a prompt template can receive the previous context.

    A step can declare "context" in prompts.json, but its prompt file can
    have no {previous_context} placeholder. Before this function, the context
    was then dropped with no message. If there is context and no placeholder,
    this function adds the placeholder before the repository structure
    section, or at the end of the template if that section is not found.

    Args:
        prompt_template: Prompt template (version line already removed)
        previous_context: Previous analysis results, or None
        logger: Optional logger for a warning

    Returns:
        The template, with a {previous_context} placeholder if it needs one
    """
    if not previous_context or not prompt_template or CONTEXT_PLACEHOLDER in prompt_template:
        return prompt_template

    if logger is not None:
        logger.warning(
            "Prompt has context but no {previous_context} placeholder; "
            "adding the context before the repository structure"
        )

    index = prompt_template.rfind(REPO_STRUCTURE_SECTION)
    if index == -1:
        return f"{prompt_template.rstrip()}\n\n{CONTEXT_PLACEHOLDER}\n"
    return f"{prompt_template[:index]}\n{CONTEXT_PLACEHOLDER}\n{prompt_template[index:]}"


class ClaudeAnalyzer:
    """Handles Claude API interactions for analysis."""

    # Plain model ID -> Bedrock ID. One table for the whole repo: src/model_ids.py
    BEDROCK_MODEL_MAPPING = BEDROCK_MODEL_IDS

    def __init__(self, api_key: str, logger):
        self.logger = logger
        self.use_bedrock = (
            os.getenv('CLAUDE_PROVIDER') == 'bedrock' or
            os.getenv('CLAUDE_CODE_USE_BEDROCK') == '1'
        )

        if self.use_bedrock:
            from anthropic import AnthropicBedrock
            aws_region = bedrock_region()
            self.aws_region = aws_region
            self.client = AnthropicBedrock(aws_region=aws_region)
            self.logger.info(f"Using Bedrock provider in region {aws_region}")
        else:
            self.aws_region = None
            from anthropic import Anthropic
            self.client = Anthropic(api_key=api_key)
            self.logger.info("Using standard Anthropic API")
    
    def _get_model_id(self, model_name: str) -> str:
        """
        Get the model ID to send to the current provider.

        On Bedrock, a plain Claude model ID becomes its Bedrock ID and a
        Bedrock ID or ARN is kept. On the Claude API, the plain ID is kept.

        Raises:
            ValueError: If the model is unknown, retired, or does not fit the
                provider (no silent fallback to the name as given)
        """
        model_id = resolve_model_id(model_name, self.use_bedrock,
                                    via_proxy=bool(os.getenv('ANTHROPIC_BASE_URL')),
                                    region=self.aws_region)
        if model_id != model_name:
            self.logger.debug(f"Mapped {model_name} to Bedrock model {model_id}")
        return model_id

    def clean_prompt(self, prompt_template: str) -> str:
        """
        Clean the prompt template by removing version lines and other metadata.
        
        Args:
            prompt_template: Raw prompt template that may contain version headers
            
        Returns:
            Cleaned prompt template ready for Claude
        """
        if not prompt_template:
            return prompt_template
        
        lines = prompt_template.split('\n')
        
        # Only clean if version line exists at the beginning
        if lines and lines[0].startswith('version'):
            lines = lines[1:]
            self.logger.debug("Removed version line from prompt")
            
            # Remove any leading empty lines after version removal
            while lines and lines[0].strip() == '':
                lines = lines[1:]
            
            cleaned_prompt = '\n'.join(lines)
            self.logger.debug(f"Cleaned prompt ({len(cleaned_prompt)} characters)")
            
            return cleaned_prompt
        else:
            # No version line found, return as-is
            return prompt_template
    
    def ensure_context_placeholder(self, prompt_template: str,
                                   previous_context: Optional[str]) -> str:
        """Add a {previous_context} placeholder if the template needs one."""
        return ensure_context_placeholder(prompt_template, previous_context, self.logger)

    def analyze_with_context(self, prompt_template: str, repo_structure: str, 
                           previous_context: Optional[str] = None,
                           config_overrides: Optional[dict] = None) -> str:
        """
        Analyze using Claude with optional context from previous analyses.
        
        Args:
            prompt_template: Prompt template to use
            repo_structure: Repository structure string
            previous_context: Previous analysis results to include as context
            config_overrides: Optional dict with claude_model, max_tokens overrides
            
        Returns:
            Analysis result from Claude
        """
        if config_overrides is None:
            config_overrides = {}
        
        # Clean the prompt template first (remove version lines, etc.)
        cleaned_template = self.clean_prompt(prompt_template)
        cleaned_template = self.ensure_context_placeholder(cleaned_template, previous_context)
        
        # Fill both placeholders in one pass over the template: repository file
        # text is untrusted, and a "{previous_context}" written inside a file
        # must stay as text, not receive the context.
        context_section = (f"\n\n## Previous Analysis Context\n\n{previous_context}\n\n"
                           if previous_context else "")
        values = {"{repo_structure}": repo_structure, CONTEXT_PLACEHOLDER: context_section}
        prompt = re.sub(r"\{repo_structure\}|\{previous_context\}",
                        lambda m: values[m.group(0)], cleaned_template)
        
        self.logger.debug(f"Prompt created ({len(prompt)} characters)")
        self.logger.debug(f"Prompt preview (first 1000 chars): {prompt[:1000]}...")
        
        # Use config overrides or defaults
        claude_model = config_overrides.get("claude_model") or Config.CLAUDE_MODEL
        max_tokens = config_overrides.get("max_tokens") or Config.MAX_TOKENS

        # Get the appropriate model ID for the current provider
        try:
            model_id = self._get_model_id(claude_model)
        except ValueError as e:
            raise NonRetryableAnalysisError(str(e)) from e

        try:
            self.logger.info("Sending analysis request to Claude API")
            self.logger.debug(f"Using model: {model_id}, max_tokens: {max_tokens}")

            response = self.client.messages.create(
                model=model_id,
                max_tokens=max_tokens,
                messages=[{"role": "user", "content": prompt}]
            )
        except Exception as e:
            self.logger.error(f"Claude API request failed: {str(e)}")
            import anthropic
            if isinstance(e, tuple(getattr(anthropic, name) for name in _NON_RETRYABLE_API_ERRORS)):
                raise NonRetryableAnalysisError(f"Failed to get analysis from Claude: {str(e)}") from e
            raise Exception(f"Failed to get analysis from Claude: {str(e)}") from e

        # Read only the text blocks: a response can also hold thinking blocks.
        analysis_text = "".join(
            block.text for block in response.content if getattr(block, "type", None) == "text"
        )

        if response.stop_reason == "max_tokens":
            message = (
                f"Claude stopped at max_tokens={max_tokens} (model {model_id}); the analysis is "
                f"incomplete ({len(analysis_text)} characters) and was not saved. "
                f"Raise MAX_TOKENS (or the max_tokens override) and run the step again."
            )
            self.logger.error(message)
            self.logger.debug(f"Truncated text (first 1000 chars): {analysis_text[:1000]}")
            raise TruncatedResponseError(message)

        if response.stop_reason not in ("end_turn", "stop_sequence"):
            # refusal, model_context_window_exceeded, pause_turn, tool_use: the
            # same request would stop the same way.
            message = f"Claude stopped with stop_reason={response.stop_reason!r} (model {model_id}); no analysis saved."
            self.logger.error(message)
            raise NonRetryableAnalysisError(message)

        if not analysis_text:
            raise NonRetryableAnalysisError(
                f"Claude returned no text (model {model_id}, stop_reason {response.stop_reason!r})")

        self.logger.info(f"Received analysis from Claude ({len(analysis_text)} characters)")
        self.logger.debug(f"Analysis preview (first 1000 chars): {analysis_text[:1000]}...")

        return analysis_text
    
    def analyze_structure(self, repo_structure: str, prompt_template: str) -> str:
        """
        Analyze repository structure using Claude.
        
        Args:
            repo_structure: Repository structure string
            prompt_template: Prompt template to use
            
        Returns:
            Analysis result from Claude
        """
        return self.analyze_with_context(prompt_template, repo_structure, None) 