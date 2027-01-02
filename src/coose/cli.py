"""The owner's command line: `coose ...` on the server machine."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Optional

import typer

from . import accounts, aisettings, controls, db, maps, rounds, servicekeys, stories
from .config import Config

app = typer.Typer(help="Run and manage a Coose server.", no_args_is_help=True)
account_app = typer.Typer(help="Create and manage player accounts.", no_args_is_help=True)
app.add_typer(account_app, name="account")
admin_app = typer.Typer(help="Appoint story admins.", no_args_is_help=True)
app.add_typer(admin_app, name="admin")
schedule_app = typer.Typer(help="Opening hours: when stories open and close by themselves.", no_args_is_help=True)
app.add_typer(schedule_app, name="schedule")
ai_app = typer.Typer(help="Choose the Claude model and effort for each AI task, per story.", no_args_is_help=True)
app.add_typer(ai_app, name="ai")

_state: dict = {}


@app.callback()
def main(
    config: Optional[Path] = typer.Option(
        None, "--config", "-c", help="Path to coose.toml (default: ./coose.toml)."
    ),
) -> None:
    preset = _state.get("preset")  # the owner panel's console runs commands against its own config
    _state["config"] = preset if preset is not None and config is None else Config.load(config)


def _cfg() -> Config:
    return _state["config"]


def _conn():
    return db.connect(_cfg().server_db_path)


def _fail(message: str) -> None:
    typer.secho(message, fg=typer.colors.RED, err=True)
    raise typer.Exit(1)


# --- Accounts ---------------------------------------------------------------

@account_app.command("add")
def account_add(
    username: str,
    password: str = typer.Option(
        ..., prompt=True, hide_input=True, confirmation_prompt=True, help="Leave out to be prompted."
    ),
) -> None:
    """Create a player account."""
    try:
        accounts.create_account(_conn(), username, password)
    except accounts.AccountError as e:
        _fail(str(e))
    typer.echo(f"Created account '{username}'.")


@account_app.command("remove")
def account_remove(username: str) -> None:
    """Delete a player account."""
    try:
        accounts.delete_account(_conn(), username)
    except accounts.AccountError as e:
        _fail(str(e))
    typer.echo(f"Removed account '{username}'.")


@account_app.command("password")
def account_password(
    username: str,
    password: str = typer.Option(
        ..., prompt=True, hide_input=True, confirmation_prompt=True, help="Leave out to be prompted."
    ),
) -> None:
    """Set a new password for an account."""
    try:
        accounts.set_password(_conn(), username, password)
    except accounts.AccountError as e:
        _fail(str(e))
    typer.echo(f"Password changed for '{username}'.")


@account_app.command("list")
def account_list() -> None:
    """List all accounts."""
    names = accounts.list_accounts(_conn())
    links = accounts.sso_links(_conn())
    lines = [f"{n} (login provider: {links[n]})" if n in links else n for n in names]
    typer.echo("\n".join(lines) if lines else "No accounts yet.")


@account_app.command("link")
def account_link(username: str, sso_name: str) -> None:
    """Let the login provider's user SSO_NAME log in as USERNAME."""
    try:
        accounts.link_sso(_conn(), username, sso_name)
    except accounts.AccountError as e:
        _fail(str(e))
    typer.echo(f"'{sso_name}' can now log in as '{username}'.")


@account_app.command("unlink")
def account_unlink(username: str) -> None:
    """Forget who USERNAME belongs to at the login provider. Someone with the same name there can link again."""
    try:
        accounts.unlink_sso(_conn(), username)
    except accounts.AccountError as e:
        _fail(str(e))
    typer.echo(f"'{username}' is no longer linked to the login provider.")


# --- Story admins -------------------------------------------------------------

def _story(name: str) -> stories.Story:
    try:
        return stories.find_story(_cfg().stories_dir, name)
    except stories.StoryError as e:
        _fail(str(e))


@admin_app.command("add")
def admin_add(username: str, story: str) -> None:
    """Make USERNAME a story admin of STORY."""
    s = _story(story)
    try:
        controls.add_admin(_conn(), username, s.name)
    except controls.ControlError as e:
        _fail(str(e))
    typer.echo(f"'{username}' is now a story admin of '{s.display_name}'.")


@admin_app.command("remove")
def admin_remove(username: str, story: str) -> None:
    """Stop USERNAME being a story admin of STORY."""
    s = _story(story)
    try:
        controls.remove_admin(_conn(), username, s.name)
    except controls.ControlError as e:
        _fail(str(e))
    typer.echo(f"'{username}' is no longer a story admin of '{s.display_name}'.")


@admin_app.command("list")
def admin_list(story: str) -> None:
    """List STORY's admins, including any listed in its Settings.yaml."""
    names = controls.admins(_conn(), _story(story))
    typer.echo("\n".join(names) if names else "No story admins yet.")


# --- Caps and schedules ---------------------------------------------------------

@app.command("cap")
def cap(
    story: str,
    actions: Optional[int] = typer.Option(None, "--actions", help="Pause after this many more Actions."),
    rounds_: Optional[int] = typer.Option(None, "--rounds", help="Pause after this many more round changes."),
    clear: bool = typer.Option(False, "--clear", help="Remove the cap."),
) -> None:
    """Limit how much STORY can be played before it pauses itself. Caps never reset on their own."""
    s = _story(story)
    if clear:
        controls.clear_cap(_conn(), s.name)
        typer.echo(f"'{s.display_name}' has no cap now.")
        return
    try:
        controls.set_cap(_conn(), s, actions, rounds_)
    except controls.ControlError as e:
        _fail(str(e))
    typer.echo(f"'{s.display_name}': {controls.describe_cap(_conn(), s)}.")


@schedule_app.command("add")
def schedule_add(
    story: str,
    days: str = typer.Argument(..., help="daily, weekdays, weekends, or days like fri,sat"),
    start: str = typer.Argument(..., metavar="FROM", help="Opening time, e.g. 19:00"),
    end: str = typer.Argument(..., metavar="TO", help="Closing time, e.g. 23:00 (earlier than FROM runs past midnight)"),
) -> None:
    """Open STORY on DAYS from FROM to TO, in the server machine's local time."""
    s = _story(story)
    try:
        span = controls.add_span(_conn(), s.name, days, start, end)
    except controls.ControlError as e:
        _fail(str(e))
    typer.echo(f"'{s.display_name}' opens {span.describe()}. Schedules run while `coose serve` is running.")


@schedule_app.command("list")
def schedule_list() -> None:
    """Show every story's opening hours."""
    found = controls.all_schedules(_conn())
    if not found:
        typer.echo("No schedules.")
    for name, spans in found.items():
        typer.echo(f"{name}: " + "; ".join(s.describe() for s in spans))


@schedule_app.command("clear")
def schedule_clear(story: str) -> None:
    """Remove all of STORY's opening hours."""
    s = _story(story)
    controls.clear_schedule(_conn(), s.name)
    typer.echo(f"'{s.display_name}' has no schedule now.")


# --- AI models and effort ----------------------------------------------------

@ai_app.command("show")
def ai_show(story: str) -> None:
    """Show which model and effort each AI task uses in STORY."""
    s = _story(story)
    typer.echo(f"AI settings for '{s.display_name}':")
    for line in aisettings.describe(aisettings.profile(_conn(), s.name, _cfg().ai_defaults())):
        typer.echo("  " + line)
    typer.echo(f"Claude API key: {servicekeys.describe(_conn(), 'claude', _cfg().api_key_env)}.")
    typer.echo(f"Ollama Cloud token: {servicekeys.describe(_conn(), 'ollama', _cfg().ollama_key_env)}.")


def _set_service_key(service: str, env: str, token: str | None, clear: bool) -> str | None:
    """Store or clear a pasted key. Returns what to tell the owner, or None after saving."""
    label = servicekeys.LABELS[service]
    if clear:
        had = servicekeys.clear_key(_conn(), service)
        return ((f"Removed the {label}." if had else f"No {label} was stored.")
                + (f" ${env} is still used." if os.environ.get(env) else ""))
    if token is None:
        token = typer.prompt(label, hide_input=True)
    try:
        servicekeys.set_key(_conn(), service, token)
    except ValueError as e:
        _fail(str(e))
    return None


@ai_app.command("claude-key")
def ai_claude_key(
    token: Optional[str] = typer.Argument(None, help="The key from console.anthropic.com. Leave it out to be "
                                         "asked for it without it showing on screen."),
    clear: bool = typer.Option(False, "--clear", help="Remove the stored key and go back to the env var."),
) -> None:
    """Set the Claude API key that pays for narration. Applies from the next prompt; no restart needed."""
    said = _set_service_key("claude", _cfg().api_key_env, token, clear)
    typer.echo(said or f"Claude API key saved ({servicekeys.describe(_conn(), 'claude')}). It is used from the "
               "next prompt.")


@ai_app.command("ollama-key")
def ai_ollama_key(
    token: Optional[str] = typer.Argument(None, help="The token from ollama.com/settings/keys. Leave it out to be "
                                         "asked for it without it showing on screen."),
    clear: bool = typer.Option(False, "--clear", help="Remove the stored token."),
) -> None:
    """Set the Ollama Cloud token used by ollama:<model> tasks. Applies from the next prompt."""
    said = _set_service_key("ollama", _cfg().ollama_key_env, token, clear)
    if said:
        typer.echo(said)
        return
    typer.echo(f"Ollama Cloud token saved ({servicekeys.describe(_conn(), 'ollama')}). Pick a model with, "
               "for example: coose ai set <story> all --model ollama:gpt-oss:120b")


@ai_app.command("set")
def ai_set(
    story: str,
    task: str = typer.Argument(..., help=f"One of: {', '.join(aisettings.TASKS)}, or all."),
    model: Optional[str] = typer.Option(None, "--model", help=f"One of: {', '.join(aisettings.MODELS)}, or "
                                         "ollama:<name> for Ollama Cloud (e.g. ollama:gpt-oss:120b)."),
    effort: Optional[str] = typer.Option(None, "--effort", help="low, medium, high, xhigh or max."),
    thinking: Optional[str] = typer.Option(None, "--thinking", help="on or off (off isn't possible on every model)."),
) -> None:
    """Set the model, effort or thinking for one of STORY's AI tasks. Applies from the next prompt."""
    s = _story(story)
    if model is None and effort is None and thinking is None:
        _fail("Give at least one of --model, --effort or --thinking.")
    try:
        result = aisettings.set_task(_conn(), s.name, task, _cfg().ai_defaults(), model=model, effort=effort,
                                     thinking=thinking)
    except aisettings.SettingError as e:
        _fail(str(e))
    typer.echo(f"'{s.display_name}' {task}: {result.describe()}.")


@ai_app.command("passes")
def ai_passes(story: str, passes: int = typer.Argument(..., help="2: Responder then Author. 1: one combined pass.")) -> None:
    """Run each Action as two AI passes (more careful) or one (cheaper)."""
    s = _story(story)
    try:
        aisettings.set_action_passes(_conn(), s.name, passes)
    except aisettings.SettingError as e:
        _fail(str(e))
    typer.echo(f"'{s.display_name}' Actions now take {passes} AI pass{'es' if passes == 2 else ''}.")


@ai_app.command("reset")
def ai_reset(story: str, task: Optional[str] = typer.Argument(None, help="Only this task (default: all).")) -> None:
    """Go back to coose.toml's defaults for STORY (or one of its tasks)."""
    s = _story(story)
    try:
        aisettings.reset(_conn(), s.name, task)
    except aisettings.SettingError as e:
        _fail(str(e))
    typer.echo(f"'{s.display_name}' uses the defaults from coose.toml" + (f" for {task}." if task else "."))


# --- Stories ----------------------------------------------------------------

@app.command("stories")
def list_stories() -> None:
    """List story folders and whether each one can run."""
    found = stories.list_stories(_cfg().stories_dir)
    if not found:
        typer.echo(f"No stories in {_cfg().stories_dir}. Copy story-template/ there to start one.")
        return
    for s in found:
        mark = "ok" if s.valid else "problems: " + "; ".join(s.problems)
        typer.echo(f"{s.name}  ({mark})")


@app.command("run")
def run(story: str) -> None:
    """Make STORY the running story. The previous one is paused and saved."""
    if controls.story_cap_reached(_conn(), _story(story)):
        _fail(f"'{story}' has reached its cap. Raise it with `coose cap {story} ...` or remove it with --clear.")
    try:
        s = stories.run_story(_conn(), _cfg().stories_dir, story)
    except stories.StoryError as e:
        _fail(str(e))
    typer.echo(f"Now running '{s.display_name}'.")


@app.command("map")
def show_map(
    story: str,
    start: Optional[str] = typer.Argument(None, metavar="[FROM]", help="A place, or e.g. '200 m west of Drastead'."),
) -> None:
    """Check a story's maps. With FROM, show what the narrator is told about the surroundings of that spot."""
    found = _story(story)
    problems = maps.load_maps(found.path)[1]
    for problem in problems:
        typer.secho(problem, fg=typer.colors.RED, err=True)
    sconn = stories.open_story_db(found)
    try:
        atlas = maps.atlas(found.path, sconn)
    finally:
        sconn.close()
    if start:
        point = atlas.resolve(start)
        if point is None:
            _fail(f"No place on the maps matches '{start}'.")
        typer.echo(maps.describe_for_scene(atlas, "Someone", point))
    else:
        for m in atlas.maps:
            typer.echo(f"{m.name}: {m.width} x {len(m.rows)} cells of {m.cell}"
                       + (f", zooms into {m.inside}" if m.inside else ""))
            typer.echo("  " + ", ".join(p.name for p in atlas.places(m)))
        if not atlas and not problems:
            typer.echo(f"{story} has no maps. Add one to {maps.MAPS_DIR}/.")
    if problems:
        raise typer.Exit(1)


@app.command("pause")
def pause() -> None:
    """Pause the running story. Players see a 'story offline' notice."""
    try:
        stories.pause(_conn())
    except stories.StoryError as e:
        _fail(str(e))
    typer.echo("Story paused.")


@app.command("resume")
def resume() -> None:
    """Resume the running story."""
    st = stories.status(_conn())
    if st.story and controls.story_cap_reached(_conn(), _story(st.story)):
        _fail(f"'{st.story}' has reached its cap. Raise it with `coose cap {st.story} ...` or remove it with --clear.")
    try:
        stories.resume(_conn())
    except stories.StoryError as e:
        _fail(str(e))
    typer.echo("Story resumed.")


@app.command("rounds")
def list_rounds(story: str) -> None:
    """List the rounds STORY can be rolled back to."""
    try:
        s = stories.find_story(_cfg().stories_dir, story)
    except stories.StoryError as e:
        _fail(str(e))
    available = rounds.snapshots(s.path)
    typer.echo(f"Rounds you can roll back to: {', '.join(map(str, available))}" if available
               else "No snapshots yet. The story hasn't been run.")


@app.command("rollback")
def rollback(
    story: str,
    round_number: int = typer.Argument(..., metavar="ROUND"),
    yes: bool = typer.Option(False, "--yes", help="Don't ask for confirmation."),
) -> None:
    """Restore STORY to the start of ROUND. Everything after that is undone."""
    try:
        s = stories.find_story(_cfg().stories_dir, story)
    except stories.StoryError as e:
        _fail(str(e))
    st = stories.status(_conn())
    if st.story == s.name and st.online:
        _fail(f"'{s.name}' is online. Pause it first with: coose pause")
    if not yes:
        typer.confirm(f"Undo everything in '{s.display_name}' after the start of round {round_number}?", abort=True)
    sconn = stories.open_story_db(s)
    try:
        rounds.rollback(s.path, sconn, round_number)
    except rounds.RoundError as e:
        _fail(str(e))
    finally:
        sconn.close()
    typer.echo(f"'{s.display_name}' is back at the start of round {round_number}.")


@app.command("status")
def status() -> None:
    """Show which story is running and whether it is paused."""
    st = stories.status(_conn())
    if st.story is None:
        typer.echo("No story is running.")
    else:
        typer.echo(f"Story: {st.story}  ({'paused' if st.paused else 'online'})")
        s = _story(st.story)
        typer.echo(f"Cap: {controls.describe_cap(_conn(), s)}")
        admins = controls.admins(_conn(), s)
        typer.echo(f"Story admins: {', '.join(admins) or 'none'}")
    for name, spans in controls.all_schedules(_conn()).items():
        typer.echo(f"Schedule for {name}: " + "; ".join(sp.describe() for sp in spans))
    typer.echo(f"Accounts: {len(accounts.list_accounts(_conn()))}")


@app.command("usage")
def usage(
    story: Optional[str] = typer.Option(None, "--story", help="Only this story."),
    since: Optional[str] = typer.Option(None, "--since", help="Only calls on or after this date, e.g. 2026-11-01."),
) -> None:
    """Show how many Claude API calls and tokens play has used, per pass."""
    rows = db.usage_summary(_conn(), story, since)
    if not rows:
        typer.echo("No AI calls recorded yet.")
        return
    typer.echo(f"{'pass':<10} {'calls':>6} {'input':>10} {'output':>10} {'cache read':>11} {'cache write':>12} "
               f"{'avg s':>6} {'est. $':>8}")
    for r in rows:
        cost = "?" if r["cost"] is None else f"{r['cost']:.2f}"
        typer.echo(f"{r['pass']:<10} {r['calls']:>6} {r['input']:>10} {r['output']:>10} {r['cache_read']:>11} "
                   f"{r['cache_write']:>12} {r['avg_seconds']:>6} {cost:>8}")
    typer.echo(f"Estimated total: ${sum(r['cost'] or 0 for r in rows):.2f}")
    typer.echo("Input counts tokens sent fresh; cache reads are the cached Premise and Rulebook, billed at a "
               "fraction of the input price. Dollar figures are estimates; the Claude Console has the real bill.")


@app.command("playtest")
def playtest(
    story: str,
    scenario: Path = typer.Argument(..., exists=True, dir_okay=False, help="Scenario YAML (see docs/playtest.md)."),
    out: Path = typer.Option(Path("playtest.md"), "--out", "-o", help="Where to write the transcript."),
    keep: bool = typer.Option(False, "--keep", help="Keep the scratch copy of the story to inspect."),
) -> None:
    """Run a scripted scenario through the real server and AI on a scratch copy of STORY."""
    from . import playtest as pt

    cfg = _cfg()
    try:
        plan = pt.Scenario.load(scenario)
        scratch = pt.run(cfg, story, plan, out, keep=keep, log=typer.echo)
    except (pt.ScenarioError, stories.StoryError) as e:
        _fail(str(e))
    typer.echo(f"Transcript written to {out}")
    if keep:
        typer.echo(f"Scratch copy kept at {scratch}")


@app.command("serve")
def serve() -> None:
    """Start the web server for players."""
    import uvicorn

    from .web.app import create_app

    cfg = _cfg()
    if not cfg.secret_key():
        _fail(f"Set the {cfg.secret_key_env} environment variable before serving (see coose.example.toml).")
    uvicorn.run(create_app(cfg, run_scheduler=True), host=cfg.host, port=cfg.port, proxy_headers=True)


@app.command("panel")
def panel() -> None:
    """Start the owner's private control panel. Bind it to your Tailscale address, never the public site."""
    import uvicorn

    from .web.panel import create_panel

    cfg = _cfg()
    password = cfg.panel_password()
    if not password:
        _fail(f"Set the {cfg.panel_password_env} environment variable to the panel's password first.")
    if cfg.panel_host in ("0.0.0.0", "::", ""):
        _fail("The panel must not listen on every network. Set [panel] host to your Tailscale address "
              "(see `tailscale ip -4`) or 127.0.0.1.")
    if (cfg.panel_host, cfg.panel_port) == (cfg.host, cfg.port):
        _fail("The panel needs a different port from the public site.")
    uvicorn.run(create_panel(cfg, password), host=cfg.panel_host, port=cfg.panel_port)


# --- The owner panel's console -------------------------------------------------

# Commands that run a server or a long job; they belong in a real terminal.
CONSOLE_BLOCKED = {"serve": "it starts the player site", "panel": "it starts this panel",
                   "playtest": "it runs for minutes; start it from the server's terminal"}

_console_lock = threading.Lock()


def run_console(config: Config, line: str) -> tuple[str, bool]:
    """Run one `coose ...` command typed into the owner panel. Returns (output, succeeded).

    It is the same command line as the terminal, run in-process against the
    panel's own config. Prompts can't be answered here, so a command that
    would ask for confirmation or a hidden password stops instead."""
    import shlex

    from click.testing import CliRunner

    try:
        args = shlex.split(line)
    except ValueError as e:
        return f"Couldn't read that command: {e}.", False
    if args and args[0] == "coose":
        args = args[1:]
    if not args:
        return "Type a command, for example: status, usage, ai show <story>, or --help.", False
    if args[0] in ("-c", "--config"):
        return "The console always uses the panel's own coose.toml.", False
    if args[0] in CONSOLE_BLOCKED:
        return f"`coose {args[0]}` can't run from the panel: {CONSOLE_BLOCKED[args[0]]}.", False
    with _console_lock:
        _state["preset"] = config
        try:
            result = CliRunner(env={"COLUMNS": "100", "NO_COLOR": "1"}).invoke(typer.main.get_command(app), args, input="", prog_name="coose",
                                        catch_exceptions=True)
        finally:
            _state.pop("preset", None)
    output = result.output.rstrip()
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        output += f"\nError: {result.exception}"
    if "Aborted" in output:
        output += ("\n(The console can't answer prompts. Add --yes to confirm, or --password for passwords; "
                   "the Accounts card is safer for passwords.)")
    return output or "(no output)", result.exit_code == 0


if __name__ == "__main__":
    app()
