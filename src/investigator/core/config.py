"""
Configuration constants for the Claude Investigator.
"""

import os

try:
    from model_ids import DEFAULT_MODEL, MAX_NONSTREAMING_TOKENS, validate_model_id
except ImportError:  # imported as src.investigator... without src on sys.path
    from src.model_ids import DEFAULT_MODEL, MAX_NONSTREAMING_TOKENS, validate_model_id


class Config:
    """Configuration constants for the investigator."""
    
    # Claude API settings - read from env, with sensible defaults.
    # Model IDs, their validation and the Bedrock map live in src/model_ids.py.
    CLAUDE_MODEL = os.getenv('ANTHROPIC_MODEL') or os.getenv('CLAUDE_MODEL') or DEFAULT_MODEL
    # 16000 leaves room for adaptive thinking, which current models run by
    # default and which counts toward max_tokens.
    MAX_TOKENS = int(os.getenv('MAX_TOKENS', '16000'))
    # The SDK refuses non-streaming requests whose max_tokens implies more
    # than 10 minutes (about 21333 tokens); analyses are non-streaming.
    MAX_TOKENS_LIMIT = MAX_NONSTREAMING_TOKENS

    # File settings
    ANALYSIS_FILE = "arch.md"
    
    # Logging format
    LOG_FORMAT = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    LOG_DATE_FORMAT = '%Y-%m-%d %H:%M:%S'
    
    # Directory names
    TEMP_DIR = "temp"
    PROMPTS_DIR = "prompts"
    
    # Repository structure icons
    DIR_ICON = "📁"
    FILE_ICON = "📄"
    
    # Size units for human-readable format
    SIZE_UNITS = ['B', 'KB', 'MB', 'GB', 'TB']
    
    # Architecture Hub configuration
    # These values are read from environment variables with sensible defaults
    ARCH_HUB_REPO_NAME = os.getenv("ARCH_HUB_REPO_NAME", "architecture-hub")
    ARCH_HUB_BASE_URL = os.getenv("ARCH_HUB_BASE_URL", "https://github.com/your-org")
    ARCH_HUB_FILES_DIR = os.getenv("ARCH_HUB_FILES_DIR", "")  # Empty string means root directory
    ARCH_HUB_MODE = os.getenv("ARCH_HUB_MODE", "git")  # "git" or "local"
    ARCH_HUB_LOCAL_PATH = os.getenv("ARCH_HUB_LOCAL_PATH", "")  # Local path for mode=local
    
    # Repository scanning configuration
    # DEFAULT_ORG_NAME supports both GitHub organizations and individual user accounts
    DEFAULT_ORG_NAME = os.getenv("DEFAULT_ORG_NAME", "your-org")
    DEFAULT_REPO_URL = os.getenv("DEFAULT_REPO_URL", "https://github.com/facebook/react")
    
    # Git configuration for commits
    GIT_USER_NAME = os.getenv("GIT_USER_NAME", "Architecture Bot")
    GIT_USER_EMAIL = os.getenv("GIT_USER_EMAIL", "architecture-bot@your-org.com")
    
    @staticmethod
    def get_arch_hub_repo_url() -> str:
        """Get the full repository URL for the architecture hub.

        Smart URL construction:
        - If ARCH_HUB_BASE_URL looks like a full repo URL (3+ path segments), use it directly
        - If it looks like an org URL (2 path segments), append /{ARCH_HUB_REPO_NAME}
        """
        base_url = Config.ARCH_HUB_BASE_URL.rstrip('/')

        # Parse the URL to count path segments
        # Remove protocol if present
        url_without_protocol = base_url.split('://', 1)[-1]
        # Count path segments (everything after the host)
        path_parts = url_without_protocol.split('/', 1)
        if len(path_parts) > 1:
            path_segments = [p for p in path_parts[1].split('/') if p]
        else:
            path_segments = []

        # If 2+ path segments (e.g., github.com/org/repo), it's a full repo URL
        if len(path_segments) >= 2:
            # Use the base URL directly
            if not base_url.endswith('.git'):
                return f"{base_url}.git"
            return base_url
        else:
            # It's an org URL (e.g., github.com/org), append repo name
            return f"{base_url}/{Config.ARCH_HUB_REPO_NAME}.git"

    @staticmethod
    def get_arch_hub_web_url() -> str:
        """Get the web URL for the architecture hub (without .git extension).

        Smart URL construction:
        - If ARCH_HUB_BASE_URL looks like a full repo URL (3+ path segments), use it directly
        - If it looks like an org URL (2 path segments), append /{ARCH_HUB_REPO_NAME}
        """
        base_url = Config.ARCH_HUB_BASE_URL.rstrip('/')

        # Parse the URL to count path segments
        # Remove protocol if present
        url_without_protocol = base_url.split('://', 1)[-1]
        # Count path segments (everything after the host)
        path_parts = url_without_protocol.split('/', 1)
        if len(path_parts) > 1:
            path_segments = [p for p in path_parts[1].split('/') if p]
        else:
            path_segments = []

        # If 2+ path segments (e.g., github.com/org/repo), it's a full repo URL
        if len(path_segments) >= 2:
            # Use the base URL directly, remove .git if present
            return base_url.removesuffix('.git').rstrip('/')
        else:
            # It's an org URL (e.g., github.com/org), append repo name
            return f"{base_url}/{Config.ARCH_HUB_REPO_NAME}"
    
    @staticmethod
    def get_default_org_github_url() -> str:
        """Get the GitHub URL for the default organization."""
        return f"https://github.com/{Config.DEFAULT_ORG_NAME}" 
    
    # Workflow configuration
    WORKFLOW_CHUNK_SIZE = 8  # Number of sub-workflows to run in parallel 
    WORKFLOW_SLEEP_HOURS = 6  # Hours to sleep between workflow executions
    
    @staticmethod
    def validate_claude_model(model_name: str) -> str:
        """Validate a Claude model ID (Claude API or Bedrock form).

        See model_ids.validate_model_id.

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
        if not isinstance(tokens, int) or tokens < 100 or tokens > Config.MAX_TOKENS_LIMIT:
            raise ValueError(f"Invalid max_tokens '{tokens}'. Must be integer between 100 and {Config.MAX_TOKENS_LIMIT}")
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