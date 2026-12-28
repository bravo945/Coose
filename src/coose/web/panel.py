"""The owner's private control panel: the same controls as the terminal, in a
browser. Run it with `coose panel`, bound to the machine's Tailscale address,
so only the owner's tailnet can reach it. It is a separate app on its own
port and is never served through the public site or the Cloudflare tunnel.
"""

from __future__ import annotations

import hmac
import re
import secrets
from contextlib import closing
from collections import deque
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from .. import accounts, aisettings, controls, db, servicekeys, stories
from ..cli import run_console
from ..config import Config
from . import static_version

CONSOLE_HISTORY = 50

HERE = Path(__file__).parent


def create_panel(config: Config, password: str, secret_key: str | None = None) -> FastAPI:
    app = FastAPI(title="Coose panel", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SessionMiddleware, secret_key=secret_key or secrets.token_urlsafe(48),
                       session_cookie="coose_panel", max_age=60 * 60 * 12, same_site="strict", https_only=False)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals["static_version"] = static_version
    console: deque[dict] = deque(maxlen=CONSOLE_HISTORY)  # this run's console, newest last

    def conn():
        return db.connect(config.server_db_path)

    def on_db(fn, *args, **kwargs):
        """Call fn(connection, ...) and close the connection, or the server runs out of open files."""
        with closing(conn()) as c:
            return fn(c, *args, **kwargs)

    def to(path: str):
        return RedirectResponse(path, status_code=303)

    def signed_in(request: Request) -> bool:
        return request.session.get("owner") is True

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request):
        return templates.TemplateResponse(request, "panel_login.html", {"error": None, "server": None})

    @app.post("/login", response_class=HTMLResponse)
    def login(request: Request, password_given: str = Form("", alias="password")):
        if not hmac.compare_digest(password_given.encode(), password.encode()):
            return templates.TemplateResponse(request, "panel_login.html",
                                              {"error": "Wrong password.", "server": None}, status_code=401)
        request.session["owner"] = True
        return to("/")

    @app.post("/logout")
    def logout(request: Request):
        request.session.clear()
        return to("/login")

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        if not signed_in(request):
            return to("/login")
        with closing(conn()) as c:
            st = stories.status(c)
            found = stories.list_stories(config.stories_dir)
            rows = []
            for s in found:
                rows.append(dict(
                    story=s,
                    cap=controls.describe_cap(c, s) if s.valid else "",
                    schedule="; ".join(sp.describe() for sp in controls.get_schedule(c, s.name)),
                    admins=controls.admins(c, s),
                    ai=aisettings.profile(c, s.name, config.ai_defaults()) if s.valid else None,
                ))
            return templates.TemplateResponse(request, "panel.html", dict(
                server=st, user="owner", rows=rows, accounts=accounts.list_accounts(c),
                usage=db.usage_summary(c), total=sum(r["cost"] or 0 for r in db.usage_summary(c)),
                message=request.session.pop("message", None), error=request.session.pop("error", None),
                console=list(console), ollama_key=servicekeys.describe(c, "ollama", config.ollama_key_env),
                claude_key=servicekeys.describe(c, "claude", config.api_key_env),
                tasks=aisettings.TASKS, task_help=aisettings.TASK_HELP,
                models=aisettings.MODELS + aisettings.OLLAMA_SUGGESTIONS, efforts=aisettings.EFFORTS, prices=pricing_table(),
            ))

    @app.post("/console")
    def console_command(request: Request, command: str = Form("")):
        if not signed_in(request):
            return to("/login")
        command = command.strip()
        if command:
            output, ok = run_console(config, command)
            # Passwords typed into the console are used but never shown again.
            shown = re.sub(r"(--password[ =])\S+", r"\1******", re.sub(r"^coose\s+", "", command))
            shown = re.sub(r"((?:ollama|claude)-key\s+)(?!--)\S+", r"\1******", shown)  # tokens too
            console.append({"command": shown, "output": output, "ok": ok})
        return to("/#console")

    @app.post("/console/clear")
    def console_clear(request: Request):
        if signed_in(request):
            console.clear()
        return to("/#console")

    @app.post("/ai")
    def ai(request: Request, name: str = Form(""), task: str = Form(""), model: str = Form(""),
           effort: str = Form(""), thinking: str = Form("")):
        def do():
            s = story(name)
            result = on_db(aisettings.set_task, s.name, task, config.ai_defaults(), model=model or None,
                                         effort=effort or None, thinking=thinking or None)
            return f"'{s.display_name}' {task}: {result.describe()}."
        return action(request, do)

    @app.post("/claude-key")
    def claude_key(request: Request, token: str = Form(""), clear: str = Form("")):
        def do():
            if clear:
                on_db(servicekeys.clear_key, "claude")
                return f"Removed the pasted Claude API key; ${config.api_key_env} is used if it is set."
            on_db(servicekeys.set_key, "claude", token)
            return "Claude API key saved. It is used from the next prompt."
        return action(request, do)

    @app.post("/ollama-key")
    def ollama_key(request: Request, token: str = Form(""), clear: str = Form("")):
        def do():
            if clear:
                on_db(servicekeys.clear_key, "ollama")
                return "Removed the Ollama Cloud token."
            on_db(servicekeys.set_key, "ollama", token)
            return "Ollama Cloud token saved. Choose an ollama: model for a story's tasks to use it."
        return action(request, do)

    @app.post("/ai/passes")
    def ai_passes(request: Request, name: str = Form(""), passes: int = Form(2)):
        def do():
            s = story(name)
            on_db(aisettings.set_action_passes, s.name, passes)
            return f"'{s.display_name}' Actions now take {passes} AI pass{'es' if passes == 2 else ''}."
        return action(request, do)

    @app.post("/ai/reset")
    def ai_reset(request: Request, name: str = Form("")):
        def do():
            s = story(name)
            on_db(aisettings.reset, s.name)
            return f"'{s.display_name}' uses the AI defaults from coose.toml again."
        return action(request, do)

    def action(request: Request, do: Callable[[], str]):
        """Run one control and come back to the panel with its result."""
        if not signed_in(request):
            return to("/login")
        try:
            request.session["message"] = do()
        except (stories.StoryError, controls.ControlError, accounts.AccountError, aisettings.SettingError,
                ValueError) as e:
            request.session["error"] = str(e)
        return to("/")

    def story(name: str) -> stories.Story:
        return stories.find_story(config.stories_dir, name)

    @app.post("/run")
    def run(request: Request, name: str = Form("")):
        def do():
            if on_db(controls.story_cap_reached, story(name)):
                raise controls.ControlError(f"'{name}' has reached its cap. Raise or clear it first.")
            return f"Now running '{on_db(stories.run_story, config.stories_dir, name).display_name}'."
        return action(request, do)

    @app.post("/pause")
    def pause(request: Request):
        return action(request, lambda: (on_db(stories.pause), "Story paused.")[1])

    @app.post("/resume")
    def resume(request: Request):
        def do():
            st = on_db(stories.status)
            if st.story and on_db(controls.story_cap_reached, story(st.story)):
                raise controls.ControlError(f"'{st.story}' has reached its cap. Raise or clear it first.")
            on_db(stories.resume)
            return "Story resumed."
        return action(request, do)

    def number(text: str) -> int | None:
        text = text.strip()
        if not text:
            return None
        if not text.isdigit():
            raise controls.ControlError(f"'{text}' isn't a whole number.")
        return int(text)

    @app.post("/cap")
    def cap(request: Request, name: str = Form(""), actions: str = Form(""), rounds: str = Form(""),
            clear: str = Form("")):
        def do():
            s = story(name)
            if clear:
                on_db(controls.clear_cap, s.name)
                return f"'{s.display_name}' has no cap now."
            on_db(controls.set_cap, s, number(actions), number(rounds))
            return f"'{s.display_name}': {on_db(controls.describe_cap, s)}."
        return action(request, do)

    @app.post("/schedule")
    def schedule(request: Request, name: str = Form(""), days: str = Form(""), start: str = Form(""),
                 end: str = Form(""), clear: str = Form("")):
        def do():
            s = story(name)
            if clear:
                on_db(controls.clear_schedule, s.name)
                return f"'{s.display_name}' has no schedule now."
            span = on_db(controls.add_span, s.name, days, start, end)
            return f"'{s.display_name}' opens {span.describe()}."
        return action(request, do)

    @app.post("/admins")
    def admins(request: Request, name: str = Form(""), username: str = Form(""), remove: str = Form("")):
        def do():
            s = story(name)
            if remove:
                on_db(controls.remove_admin, username.strip(), s.name)
                return f"'{username}' is no longer a story admin of '{s.display_name}'."
            on_db(controls.add_admin, username.strip(), s.name)
            return f"'{username}' is now a story admin of '{s.display_name}'."
        return action(request, do)

    @app.post("/accounts")
    def account(request: Request, username: str = Form(""), password: str = Form(""), do_what: str = Form("add")):
        def do():
            name = username.strip()
            if do_what == "remove":
                on_db(accounts.delete_account, name)
                return f"Removed account '{name}'."
            if do_what == "password":
                on_db(accounts.set_password, name, password)
                return f"Password changed for '{name}'."
            on_db(accounts.create_account, name, password)
            return f"Created account '{name}'."
        return action(request, do)

    return app


def pricing_table() -> list[tuple[str, float, float]]:
    from .. import pricing

    return [(m, p[0], p[1]) for m, p in pricing.PRICES.items()]
