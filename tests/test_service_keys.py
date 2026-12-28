"""Pasted-in API keys (Claude and Ollama Cloud), and Ollama Cloud as a second AI service."""

import html
import json
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from coose import aisettings, game, servicekeys
from coose.cli import app as cli
from coose.narrator import (ClaudeNarrator, NarratorError, NarratorOutput, QuestionAnswer, Scene, part_schema,
                            read_part)
from coose.web.panel import create_panel


@pytest.fixture
def premise_scene():
    c = game.Character(1, "Ana", "A miller's daughter.", "the mill", "fine", [], [], {}, True, "public", "ana")
    return "# Premise\nA valley.", Scene("demo", datetime(2035, 1, 1), "", [], c, {}, [])


def reply(part: str, value: dict) -> str:
    return json.dumps({part: value})


def fake_ollama(seen: list, content: str, status: int = 200, done_reason: str = "stop"):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if status != 200:
            return httpx.Response(status, json={"error": "model 'nope' not found"})
        return httpx.Response(200, json={"message": {"role": "assistant", "content": content},
                                         "done_reason": done_reason, "prompt_eval_count": 1200, "eval_count": 80})
    return httpx.MockTransport(handler)


def narrator(transport, model="ollama:gpt-oss:120b", key="tok-123", usage=None, host="https://ollama.com", **task):
    profile = aisettings.Profile({t: aisettings.TaskSettings(model, task.get("effort", "medium"),
                                                             task.get("thinking", "on"))
                                  for t in aisettings.TASKS})
    return ClaudeNarrator("claude-haiku-5-5", "medium", "NO_SUCH_KEY", usage_log=usage, profile=lambda: profile,
                          ollama_key=lambda: key, ollama_host=host, ollama_transport=transport)


def test_ollama_models_are_accepted(conn):
    base = aisettings.defaults("claude-opus-5-5", "medium")
    result = aisettings.set_task(conn, "demo", "all", base, model="ollama:gpt-oss:120b")
    assert result.model == "ollama:gpt-oss:120b"
    assert aisettings.profile(conn, "demo", base).tasks["witnesses"].model == "ollama:gpt-oss:120b"
    for bad in ("ollama:", "ollama:gpt oss", "llama3"):
        with pytest.raises(aisettings.SettingError, match="Unknown model"):
            aisettings.set_task(conn, "demo", "action", base, model=bad)


def test_token_store_prefers_the_pasted_token(conn, monkeypatch):
    monkeypatch.setenv("OLLAMA_API_KEY", "from-env")
    assert servicekeys.get_key(conn, "ollama", "OLLAMA_API_KEY") == "from-env"
    assert servicekeys.describe(conn, "ollama", "OLLAMA_API_KEY") == "from $OLLAMA_API_KEY"
    servicekeys.set_key(conn, "ollama", "  abcdefghijklmnop \n")
    assert servicekeys.get_key(conn, "ollama", "OLLAMA_API_KEY") == "abcdefghijklmnop"
    assert servicekeys.describe(conn, "ollama") == "set (ending …mnop)"
    with pytest.raises(ValueError):
        servicekeys.set_key(conn, "ollama", "two words")
    assert servicekeys.clear_key(conn, "ollama")
    monkeypatch.delenv("OLLAMA_API_KEY")
    assert servicekeys.get_key(conn, "ollama", "OLLAMA_API_KEY") is None


def test_ollama_request_shape_and_usage(premise_scene):
    premise, scene = premise_scene
    seen, usage = [], []
    answer = reply("answer", {"answer": "You don't know.", "new_characters": [], "present": []})
    n = narrator(fake_ollama(seen, answer), usage=usage.append, effort="low")
    result = n.question(premise, scene, "Who runs the mill?")
    assert isinstance(result, QuestionAnswer) and result.answer == "You don't know."
    req = seen[0]
    assert req.url == "https://ollama.com/api/chat"
    assert req.headers["authorization"] == "Bearer tok-123"
    body = json.loads(req.content)
    assert body["model"] == "gpt-oss:120b" and body["stream"] is False and body["format"] == "json"
    assert body["think"] == "low"
    assert body["messages"][0]["role"] == "system" and "How to reply" in body["messages"][0]["content"]
    assert "Who runs the mill?" in body["messages"][1]["content"]
    assert usage[0]["model"] == "ollama:gpt-oss:120b" and usage[0]["input_tokens"] == 1200
    assert usage[0]["output_tokens"] == 80


def test_thinking_off_is_sent_to_ollama(premise_scene):
    premise, scene = premise_scene
    seen = []
    answer = reply("answer", {"answer": "Yes.", "new_characters": [], "present": []})
    narrator(fake_ollama(seen, answer), model="ollama:deepseek-v3.1:671b", thinking="off").question(
        premise, scene, "Hm?")
    assert json.loads(seen[0].content)["think"] is False


def test_ollama_errors_become_narrator_errors(premise_scene):
    premise, scene = premise_scene
    with pytest.raises(NarratorError, match="no Ollama Cloud token"):
        narrator(fake_ollama([], ""), key=None).question(premise, scene, "Hm?")
    with pytest.raises(NarratorError, match="refused the token"):
        narrator(fake_ollama([], "", status=401)).question(premise, scene, "Hm?")
    with pytest.raises(NarratorError, match="not found"):
        narrator(fake_ollama([], "", status=404)).question(premise, scene, "Hm?")
    with pytest.raises(NarratorError, match="ran too long"):
        narrator(fake_ollama([], "{", done_reason="length")).question(premise, scene, "Hm?")


def test_own_ollama_is_held_to_a_schema(premise_scene):
    premise, scene = premise_scene
    seen = []
    answer = reply("answer", {"answer": "Yes.", "new_characters": [], "present": []})
    narrator(fake_ollama(seen, answer), model="ollama:gemma4:12b", host="http://100.64.0.1:11434").question(
        premise, scene, "Hm?")
    assert seen[0].url == "http://100.64.0.1:11434/api/chat"
    body = json.loads(seen[0].content)
    assert body["format"] == part_schema("answer")
    assert body["format"]["properties"]["answer"]["required"] == ["answer", "new_characters", "present"]
    assert "Reply in exactly this shape" in body["messages"][-1]["content"]


def test_every_part_has_a_flat_schema():
    for part in NarratorOutput.model_fields:
        schema = part_schema(part)
        assert schema["required"] == [part] and "$ref" not in json.dumps(schema)


@pytest.mark.parametrize("text", [
    '{"answer": "Yes."}',                                                # the outer layer left out
    '{"responder": null, "author": null, "answer": "Yes.", "round": null}',  # what gemma4:12b really sent
    '{"answer": {"answer": "Yes."}}',                                    # empty lists left out
    '{"answer": {"answer": "Yes.", "present": null}, "author": {}}',     # junk in another part
    '```json\n{"answer": {"answer": "Yes.", "new_characters": []}}\n```',
])
def test_small_slips_in_a_reply_are_understood(text):
    assert read_part(text, "answer") == QuestionAnswer(answer="Yes.", new_characters=[], present=[])


@pytest.mark.parametrize("text", ["", "Yes.", "{}", '{"answer": null}', '{"answer": {"present": []}}'])
def test_replies_without_the_part_are_still_refused(text):
    with pytest.raises(ValueError):
        read_part(text, "answer")


def test_ollama_key_command(config, conn):
    toml = str(config.data_dir.parent / "coose.toml")
    run = lambda *args, **kw: CliRunner().invoke(cli, ["--config", toml, *args], **kw)
    out = run("ai", "ollama-key", input="secret-token-value\n").output
    assert "Ollama Cloud token saved (set (ending …alue))" in out and "secret-token-value" not in out
    assert servicekeys.stored_key(conn, "ollama") == "secret-token-value"
    assert "Removed the Ollama Cloud token." in run("ai", "ollama-key", "--clear").output
    assert servicekeys.stored_key(conn, "ollama") is None


@pytest.fixture
def panel(config, story_dir):
    c = TestClient(create_panel(config, password="panel-pass", secret_key="s"))
    c.post("/login", data={"password": "panel-pass"})
    return c


def test_panel_ollama_token_and_model(panel, conn, monkeypatch):
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    assert "Ollama Cloud token: <strong>not set</strong>" in panel.get("/").text
    page = html.unescape(panel.post("/ollama-key", data={"token": "pasted-token-1234"}).text)
    assert "Ollama Cloud token saved." in page and "pasted-token-1234" not in page
    assert servicekeys.stored_key(conn, "ollama") == "pasted-token-1234"
    page = html.unescape(panel.post("/console", data={"command": "ai ollama-key console-token-9999"}).text)
    assert "ai ollama-key ******" in page and "console-token-9999" not in page
    page = html.unescape(panel.post("/ai", data={"name": "demo", "task": "all", "model": "ollama:gpt-oss:120b",
                                                  "effort": "medium", "thinking": "on"}).text)
    assert "all: ollama:gpt-oss:120b, medium effort." in page
    panel.post("/ollama-key", data={"clear": "1"})
    assert servicekeys.stored_key(conn, "ollama") is None


def test_claude_key_command_and_panel(config, conn, panel, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env-key")
    toml = str(config.data_dir.parent / "coose.toml")
    run = lambda *args, **kw: CliRunner().invoke(cli, ["--config", toml, *args], **kw)
    assert config.claude_key() == "from-env-key"
    out = run("ai", "claude-key", input="sk-ant-new-key-abcd\n").output
    assert "Claude API key saved (set (ending …abcd))" in out and "sk-ant-new-key-abcd" not in out
    assert config.claude_key() == "sk-ant-new-key-abcd"
    assert "$ANTHROPIC_API_KEY is still used" in run("ai", "claude-key", "--clear").output
    page = html.unescape(panel.post("/claude-key", data={"token": "sk-ant-panel-key-wxyz"}).text)
    assert "Claude API key saved." in page and "sk-ant-panel-key-wxyz" not in page
    assert "Claude API key: <strong>set (ending …wxyz)</strong>" in panel.get("/").text
    page = html.unescape(panel.post("/console", data={"command": "ai claude-key sk-ant-console-1"}).text)
    assert "ai claude-key ******" in page and "sk-ant-console-1" not in page


def test_a_new_claude_key_replaces_the_client_without_a_restart(monkeypatch):
    import anthropic

    made = []
    monkeypatch.setattr(anthropic, "Anthropic", lambda api_key=None: made.append(api_key) or object())
    keys = ["first-key"]
    n = ClaudeNarrator("claude-haiku-5-5", "medium", "NO_SUCH_KEY", claude_key=lambda: keys[0])
    c1 = n._client_or_error()
    assert n._client_or_error() is c1 and made == ["first-key"]
    keys[0] = "second-key"
    assert n._client_or_error() is not c1 and made == ["first-key", "second-key"]
