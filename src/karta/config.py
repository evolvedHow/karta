"""Configuration from the environment and ``~/.config/karta/config.toml``.

Nothing is ever read from the current directory, so a repository the agent
works on cannot redirect the model endpoint or capture an API key.
"""

from __future__ import annotations

import os
import secrets
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .errors import KartaError


@dataclass(frozen=True)
class Settings:
    """Validated runtime settings.

    Attributes:
        config_dir: Holds ``config.toml``, the API token and custom profiles.
        data_dir: Holds the SQLite database.
        llm_url: OpenAI-compatible base URL, or ``None`` to auto-detect.
        model: Model id, or ``None`` to pick one from ``/models``.
        api_key: Credential for ``llm_url``; may be empty.
        tenant_id: Tenant that owns everything created by this process.
        max_tokens: Optional completion token cap.
        tool_output_limit: Largest tool result, in characters, sent to the model.
        workers: Tasks the server executes concurrently.
        allowed_roots: When set, workspaces must live below one of these.
        allowed_hosts: ``Host`` header values the API accepts.

    """

    config_dir: Path
    data_dir: Path
    llm_url: str | None = None
    model: str | None = None
    api_key: str = ""
    tenant_id: str = "local"
    max_tokens: int | None = None
    tool_output_limit: int = 12_000
    workers: int = 2
    allowed_roots: tuple[Path, ...] = ()
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "[::1]")

    @property
    def database(self) -> Path:
        """Return the SQLite database path."""
        return self.data_dir / "karta.sqlite3"

    def api_token(self, env: Mapping[str, str] | None = None) -> str:
        """Return the API bearer token, creating a private one on first use.

        Args:
            env (Mapping[str, str] | None): Environment; defaults to ``os.environ``.

        Returns:
            str: ``KARTA_API_TOKEN`` or the token stored in ``config_dir/token``.

        """
        source = os.environ if env is None else env
        if source.get("KARTA_API_TOKEN"):
            return source["KARTA_API_TOKEN"]
        path = self.config_dir / "token"
        private_dir(self.config_dir)
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            token = path.read_text(encoding="utf-8").strip()
            if not token:
                raise KartaError("token_empty", f"Delete the empty token file {path}") from None
            return token
        token = secrets.token_urlsafe(32)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(token + "\n")
        return token


def private_dir(path: Path) -> None:
    """Create ``path`` (mode 0700) if it does not exist.

    Args:
        path (Path): Directory to create.

    """
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Build settings; environment variables override ``config.toml``.

    Args:
        env (Mapping[str, str] | None): Environment; defaults to ``os.environ``.

    Returns:
        Settings: Validated settings.

    Raises:
        KartaError: When the config file or a value is invalid.

    """
    source = os.environ if env is None else env
    home = Path.home()
    config_dir = Path(source.get("KARTA_CONFIG_DIR") or home / ".config" / "karta")
    data_dir = Path(source.get("KARTA_DATA_DIR") or home / ".local" / "share" / "karta")
    file: dict[str, object] = {}
    config_file = config_dir / "config.toml"
    if config_file.is_file():
        try:
            file = tomllib.loads(config_file.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise KartaError("config_invalid", f"Cannot read {config_file}: {exc}") from exc

    def value(name: str, *aliases: str) -> str:
        for variable in (f"KARTA_{name.upper()}", *aliases):
            if source.get(variable, "").strip():
                return source[variable].strip()
        return str(file.get(name, "")).strip()

    def number(name: str, default: int | None, minimum: int) -> int | None:
        raw = value(name)
        if not raw:
            return default
        if not raw.isdigit() or int(raw) < minimum:
            raise KartaError("config_invalid", f"{name} must be an integer >= {minimum}")
        return int(raw)

    llm_url = value("llm_url", "KARTA_MARG_URL").rstrip("/") or None
    if llm_url and not llm_url.startswith(("http://", "https://")):
        raise KartaError("config_invalid", "llm_url must start with http:// or https://")
    roots = tuple(
        Path(item).expanduser().resolve()
        for item in value("allowed_roots").split(os.pathsep)
        if item
    )
    extra_hosts = tuple(h.strip() for h in value("allowed_hosts").split(",") if h.strip())
    return Settings(
        config_dir=config_dir,
        data_dir=data_dir,
        llm_url=llm_url,
        model=value("model") or None,
        # Deliberately environment-only: secrets do not belong in config.toml.
        api_key=source.get("KARTA_LLM_API_KEY") or source.get("KARTA_MARG_API_KEY", ""),
        tenant_id=value("tenant_id") or "local",
        max_tokens=number("max_tokens", None, 1),
        tool_output_limit=number("tool_output_limit", 12_000, 1000) or 12_000,
        workers=number("workers", 2, 1) or 2,
        allowed_roots=roots,
        allowed_hosts=Settings.allowed_hosts + extra_hosts,
    )
