"""
Workflow-safe configuration constants and validation methods.
This module contains only pure Python code with no external dependencies
to avoid Temporal workflow sandbox restrictions.
"""

from model_ids import DEFAULT_MODEL, MAX_NONSTREAMING_TOKENS, validate_model_id


class WorkflowConfig:
    """Configuration constants for workflows - no external dependencies.
    
    NOTE: This config is NOT used for actual Claude API calls.
    The actual model is set in src/investigator/core/config.py (Config class).
    This exists only for Temporal workflow sandbox compatibility.
    """
    
    # Claude API settings (not actually used - see note above)
    CLAUDE_MODEL = DEFAULT_MODEL
    MAX_TOKENS = 16000
    MAX_TOKENS_LIMIT = MAX_NONSTREAMING_TOKENS
    
    # Workflow configuration
    WORKFLOW_CHUNK_SIZE = 8  # Number of sub-workflows to run in parallel 
    WORKFLOW_SLEEP_HOURS = 6  # Hours to sleep between workflow executions
    
    @staticmethod
    def validate_claude_model(model_name: str) -> str:
        """Validate a Claude model ID (Claude API or Bedrock form).

        The same check as Config.validate_claude_model: see
        model_ids.validate_model_id.

        This check stays strict even when the worker has ANTHROPIC_BASE_URL
        (LiteLLM proxy) set, so a proxy-only name is rejected as a per-request
        override. Workflow code runs in the sandbox and must be deterministic:
        it cannot read the worker's environment, and asking an activity would
        add an event to InvestigateReposWorkflow's history (a replay change
        for running workflows). Set a proxy-only name through ANTHROPIC_MODEL
        on the worker instead; the worker resolves that with via_proxy.

        Raises:
            ValueError: If the model ID is empty, retired or unknown
        """
        return validate_model_id(model_name)
    
    @staticmethod
    def validate_max_tokens(tokens: int) -> int:
        """Validate and return max tokens value.
        
        Args:
            tokens: The max tokens value to validate
            
        Returns:
            The validated max tokens value
            
        Raises:
            ValueError: If tokens is not in valid range (100-MAX_TOKENS_LIMIT)
        """
        if not isinstance(tokens, int) or tokens < 100 or tokens > WorkflowConfig.MAX_TOKENS_LIMIT:
            raise ValueError(f"Invalid max_tokens '{tokens}'. Must be integer between 100 and {WorkflowConfig.MAX_TOKENS_LIMIT}")
        return tokens
    
    @staticmethod
    def validate_sleep_hours(hours: float) -> float:
        """Validate and return sleep hours value.
        
        Args:
            hours: The sleep hours value to validate (supports fractional hours)
            
        Returns:
            The validated sleep hours value
            
        Raises:
            ValueError: If hours is not in valid range (0.01-168)
        """
        if not isinstance(hours, (int, float)) or hours < 0.01 or hours > 168:
            raise ValueError(f"Invalid sleep_hours '{hours}'. Must be number between 0.01 and 168 (36 seconds to 1 week)")
        return float(hours)
    
    @staticmethod
    def validate_chunk_size(size: int) -> int:
        """Validate and return chunk size value.
        
        Args:
            size: The chunk size value to validate
            
        Returns:
            The validated chunk size value
            
        Raises:
            ValueError: If size is not in valid range (1-20)
        """
        if not isinstance(size, int) or size < 1 or size > 20:
            raise ValueError(f"Invalid chunk_size '{size}'. Must be integer between 1 and 20")
        return size
