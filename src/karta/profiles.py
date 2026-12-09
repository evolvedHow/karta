"""Declarative agent profiles: built-in TOML files plus user overrides."""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .errors import KartaError
from .tools import SCHEMAS

BUILTIN_DIR = Path(__file__).parent / "profiles"


class Profile(BaseModel):
    """A validated, versioned agent profile."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=64)
    version: str = Field(min_length=1, max_length=32)
    description: str = ""
    instructions: str = Field(min_length=1)
    tools: tuple[str, ...]
    max_iterations: int = Field(default=35, ge=1, le=500)
    max_tool_calls: int = Field(default=100, ge=1, le=1000)
    max_execution_minutes: int = Field(default=30, ge=1, le=1440)

    @field_validator("tools")
    @classmethod
    def known_tools(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Reject tool names that do not exist."""
        unknown = set(value) - set(SCHEMAS)
        if unknown:
            raise ValueError(f"unknown tools: {', '.join(sorted(unknown))}")
        return value

    def content_hash(self) -> str:
        """Return a stable SHA-256 of the definition."""
        payload = json.dumps(self.model_dump(mode="json"), sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_profiles(config_dir: Path) -> dict[str, Profile]:
    """Load built-in profiles, then ``config_dir/profiles/*.toml`` overrides.

    Args:
        config_dir (Path): User configuration directory.

    Returns:
        dict[str, Profile]: Profiles keyed by id.

    Raises:
        KartaError: When a profile file is invalid.

    """
    profiles: dict[str, Profile] = {}
    for directory in (BUILTIN_DIR, config_dir / "profiles"):
        for path in sorted(directory.glob("*.toml")):
            try:
                profile = Profile.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))
            except (OSError, tomllib.TOMLDecodeError, ValidationError) as exc:
                raise KartaError("profile_invalid", f"Invalid profile {path}: {exc}", 500) from exc
            profiles[profile.id] = profile
    return profiles
