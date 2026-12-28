"""Settings, read from the environment once when the app starts."""

import os
from dataclasses import dataclass
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
PROJECT_DIR = APP_DIR.parent

# Real prompts had about 2.6 (Go, JSON) to 3.7 (HTML) characters per token. Counting on
# few characters makes the guess high, so there's room for the prompt and the reply.
CHARACTERS_PER_TOKEN = 2.5

# Room for the first plan and the code analysis, which the revised plan's prompt includes.
EARLIER_STEPS_TOKENS = 10_000


@dataclass(frozen=True)
class Settings:
    database_path: Path
    secure_cookies: bool = False

    session_lifetime_minutes: int = 8 * 60
    session_cookie_name: str = "draftgate_session"
    login_csrf_cookie_name: str = "draftgate_login_csrf"
    login_max_attempts: int = 5
    login_lock_minutes: int = 15
    minimum_password_length: int = 15

    # The local Ollama server: the "Ask a model" page, plans and final reviews.
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_connect_timeout_seconds: float = 3.0
    ollama_generation_timeout_seconds: float = 30 * 60
    ollama_max_prompt_characters: int = 20_000
    # Thinking counts as part of a reply, and is often longer than the answer itself. If the
    # context window has more room than the first number, a reply can go on to the second.
    ollama_min_reply_tokens: int = 8_192
    ollama_max_reply_tokens: int = 16_384
    ollama_context_tokens: int = 65_536
    planner_model: str = "gpt-oss:20b"

    # The coding model, usually on another computer behind ModelTurnstile. With no
    # address set, its analysis is pasted in by hand.
    coder_base_url: str = ""
    coder_token: str = ""
    coder_model: str = "qwen3-coder:30b-a3b-q4_K_M"

    planning_job_root: Path | None = None
    planning_upload_max_bytes: int = 50 * 1024 * 1024
    planning_extract_max_bytes: int = 250 * 1024 * 1024
    planning_max_files: int = 5_000
    planning_max_file_bytes: int = 5 * 1024 * 1024
    planning_context_max_characters: int = 120_000
    planning_issue_max_characters: int = 20_000
    planning_patch_max_bytes: int = 512 * 1024

    @property
    def coder_connected(self) -> bool:
        return bool(self.coder_base_url)

    @property
    def resolved_planning_job_root(self) -> Path:
        return self.planning_job_root or self.database_path.parent / "planning_jobs"

    @property
    def repository_context_characters(self) -> int:
        """How much of a repository to show the models.

        The window also has to hold the instructions, the earlier steps and the reply.
        """
        reserved = 1_000 + EARLIER_STEPS_TOKENS + self.ollama_min_reply_tokens
        tokens_left = self.ollama_context_tokens - reserved
        return max(
            5_000,
            min(self.planning_context_max_characters, int(tokens_left * CHARACTERS_PER_TOKEN)),
        )


def load_settings() -> Settings:
    database_path = _path("DRAFTGATE_DATABASE_PATH") or PROJECT_DIR / "data" / "draftgate.db"
    return Settings(
        database_path=database_path,
        secure_cookies=_flag("DRAFTGATE_SECURE_COOKIES"),
        ollama_base_url=_text("DRAFTGATE_OLLAMA_URL", Settings.ollama_base_url).rstrip("/"),
        ollama_context_tokens=_positive_int(
            "DRAFTGATE_CONTEXT_TOKENS", Settings.ollama_context_tokens
        ),
        planner_model=_text("DRAFTGATE_PLANNER_MODEL", Settings.planner_model),
        coder_base_url=_text("DRAFTGATE_CODER_URL", "").rstrip("/"),
        coder_token=_text("DRAFTGATE_CODER_TOKEN", ""),
        coder_model=_text("DRAFTGATE_CODER_MODEL", Settings.coder_model),
        planning_job_root=_path("DRAFTGATE_JOB_ROOT"),
    )


def _text(name: str, default: str) -> str:
    return os.getenv(name, "").strip() or default


def _flag(name: str) -> bool:
    return _text(name, "").lower() in {"1", "true", "yes", "on"}


def _path(name: str) -> Path | None:
    value = _text(name, "")
    return Path(value).expanduser().resolve() if value else None


def _positive_int(name: str, default: int) -> int:
    value = _text(name, "")
    if not value:
        return default
    if not value.isdecimal() or int(value) == 0:
        raise ValueError(f"{name} must be a whole number above zero, not {value!r}")
    return int(value)
