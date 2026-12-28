"""Server configuration, read from a TOML file."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CONFIG_NAME = "coose.toml"


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    data_dir: Path
    stories_dir: Path
    secret_key_env: str
    api_key_env: str
    model: str = "claude-opus-5-5"
    effort: str = "medium"
    cache_ttl: str = "1h"
    panel_host: str = "127.0.0.1"
    panel_port: int = 8001
    panel_password_env: str = "COOSE_PANEL_PASSWORD"
    ai_tasks: dict | None = None  # [ai.tasks.<task>] overrides: model, effort, thinking
    action_passes: int = 2
    public_url: str = ""
    oidc_issuer: str = ""  # empty: passwords only
    oidc_client_id: str = ""
    oidc_client_secret_env: str = "COOSE_OIDC_CLIENT_SECRET"
    oidc_button: str = "Log in with SSO"
    ollama_key_env: str = "OLLAMA_API_KEY"  # used when no token was pasted in (coose ai ollama-key)
    ollama_host: str = "https://ollama.com"

    def ai_defaults(self):
        """The server-wide AI settings every story starts from (see aisettings.py)."""
        from dataclasses import replace

        from . import aisettings

        return replace(aisettings.defaults(self.model, self.effort, self.ai_tasks),
                       action_passes=self.action_passes)

    @property
    def server_db_path(self) -> Path:
        return self.data_dir / "server.db"

    def ollama_key(self) -> str | None:
        """The Ollama Cloud token: the one pasted into the panel or `coose ai ollama-key`, else the env var."""
        return self._service_key("ollama", self.ollama_key_env)

    def claude_key(self) -> str | None:
        """The Claude API key: the one pasted into the panel or `coose ai claude-key`, else the env var."""
        return self._service_key("claude", self.api_key_env)

    def _service_key(self, service: str, env_name: str) -> str | None:
        from . import db, servicekeys

        conn = db.connect(self.server_db_path)
        try:
            return servicekeys.get_key(conn, service, env_name)
        finally:
            conn.close()

    def panel_password(self) -> str | None:
        return os.environ.get(self.panel_password_env) or None

    def secret_key(self) -> str | None:
        return os.environ.get(self.secret_key_env) or None

    def oidc_client_secret(self) -> str | None:
        return os.environ.get(self.oidc_client_secret_env) or None

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        """Load the config file. Missing file or keys fall back to defaults."""
        path = Path(path) if path else Path.cwd() / DEFAULT_CONFIG_NAME
        raw: dict = {}
        if path.exists():
            with path.open("rb") as f:
                raw = tomllib.load(f)
        base = path.resolve().parent
        server = raw.get("server", {})
        ai = raw.get("ai", {})
        panel = raw.get("panel", {})
        login = _login(raw.get("login", {}))
        return cls(
            host=server.get("host", "127.0.0.1"),
            port=int(server.get("port", 8000)),
            data_dir=_resolve(base, server.get("data_dir", "data")),
            stories_dir=_resolve(base, server.get("stories_dir", "stories")),
            secret_key_env=server.get("secret_key_env", "COOSE_SECRET_KEY"),
            api_key_env=ai.get("api_key_env", "ANTHROPIC_API_KEY"),
            model=ai.get("model", "claude-opus-5-5"),
            effort=ai.get("effort", "medium"),
            cache_ttl=_cache_ttl(ai.get("cache_ttl", "1h")),
            panel_host=panel.get("host", "127.0.0.1"),
            panel_port=int(panel.get("port", 8001)),
            panel_password_env=panel.get("password_env", "COOSE_PANEL_PASSWORD"),
            ai_tasks=dict(ai.get("tasks", {}) or {}),
            action_passes=_passes(ai.get("action_passes", 2)),
            public_url=login.get("public_url", "").rstrip("/"),
            oidc_issuer=login.get("issuer", ""),
            oidc_client_id=login.get("client_id", ""),
            oidc_client_secret_env=login.get("client_secret_env", "COOSE_OIDC_CLIENT_SECRET"),
            oidc_button=login.get("button", "Log in with SSO"),
            ollama_key_env=ai.get("ollama_key_env", "OLLAMA_API_KEY"),
            ollama_host=str(ai.get("ollama_host", "https://ollama.com")).rstrip("/"),
        )


def _login(login: dict) -> dict:
    missing = [k for k in ("issuer", "client_id", "public_url") if not login.get(k)]
    if login.get("issuer") and missing:
        raise ValueError(f"[login] in coose.toml also needs: {', '.join(missing)}")
    return login


def _passes(value) -> int:
    if str(value) not in ("1", "2"):
        raise ValueError(f"action_passes in coose.toml must be 1 or 2, not {value!r}")
    return int(value)


def _cache_ttl(value) -> str:
    value = str(value).strip().lower()
    if value not in ("5m", "1h"):
        raise ValueError(f'cache_ttl in coose.toml must be "5m" or "1h", not "{value}"')
    return value


def _resolve(base: Path, value: str) -> Path:
    p = Path(value).expanduser()
    return p if p.is_absolute() else (base / p).resolve()
