"""API keys the owner pastes in: the Claude API key and the Ollama Cloud token.

The owner sets them from the panel or with `coose ai claude-key` and
`coose ai ollama-key`. They live in the server database (never in coose.toml
or a story folder) and apply from the next prompt, without a restart. If none
is stored, the environment variable named in coose.toml is used instead
(`api_key_env`, `ollama_key_env`).
"""

from __future__ import annotations

import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS service_keys (
    service TEXT PRIMARY KEY,
    value   TEXT NOT NULL,
    set_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

SERVICES = ("claude", "ollama")
LABELS = {"claude": "Claude API key", "ollama": "Ollama Cloud token"}


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def _check(service: str) -> None:
    if service not in SERVICES:
        raise ValueError(f"Unknown service '{service}'. Services: {', '.join(SERVICES)}.")


def set_key(conn: sqlite3.Connection, service: str, value: str) -> None:
    _check(service)
    value = value.strip()
    if not value:
        raise ValueError("The token is empty.")
    if any(c.isspace() for c in value):
        raise ValueError("A token has no spaces in it; check what was pasted.")
    ensure_schema(conn)
    with conn:
        conn.execute("INSERT INTO service_keys (service, value) VALUES (?, ?) ON CONFLICT(service) DO UPDATE "
                     "SET value = excluded.value, set_at = datetime('now')", (service, value))


def clear_key(conn: sqlite3.Connection, service: str) -> bool:
    """Remove a stored token. Returns whether there was one."""
    _check(service)
    ensure_schema(conn)
    with conn:
        return conn.execute("DELETE FROM service_keys WHERE service = ?", (service,)).rowcount > 0


def stored_key(conn: sqlite3.Connection, service: str) -> str | None:
    ensure_schema(conn)
    row = conn.execute("SELECT value FROM service_keys WHERE service = ?", (service,)).fetchone()
    return row[0] if row else None


def get_key(conn: sqlite3.Connection, service: str, env_name: str | None = None) -> str | None:
    """The token to use: the stored one, else the environment variable."""
    return stored_key(conn, service) or (os.environ.get(env_name) or None if env_name else None)


def describe(conn: sqlite3.Connection, service: str, env_name: str | None = None) -> str:
    """Where the token comes from, without ever showing it."""
    key = stored_key(conn, service)
    if key:
        return f"set (ending …{key[-4:]})" if len(key) >= 12 else "set"
    if env_name and os.environ.get(env_name):
        return f"from ${env_name}"
    return "not set"
