"""The public player site: login, character selection and the chatroom."""

from __future__ import annotations

import secrets
import time
from datetime import datetime
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

import asyncio
import logging
import threading
from collections import defaultdict

from fastapi import BackgroundTasks, FastAPI, Form, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from .. import accounts, admin, aisettings, controls, db, game, maps, rounds, stories
from ..config import Config
from ..narrator import (RECENT_MESSAGES, AuthorResult, ClaudeNarrator, Narrator, NarratorError, NewCharacter, Scene,
                        describe_people, format_minutes, load_premise)
from . import static_version
from . import sso as sso_login
from .live import Hub

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
SESSION_MAX_AGE = 60 * 60 * 24 * 14  # two weeks
MAX_PROMPT_CHARS = 4000


def create_app(config: Config, secret_key: str | None = None, narrator: Narrator | None = None,
               run_scheduler: bool = False, sso_transport=None) -> FastAPI:
    app = FastAPI(title="Coose", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret_key or config.secret_key() or secrets.token_urlsafe(48),
        session_cookie="coose_session",
        max_age=SESSION_MAX_AGE,
        same_site="lax",
        https_only=False,  # the Cloudflare tunnel terminates HTTPS in front of us
    )
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals["static_version"] = static_version
    sso = sso_login.from_config(config, sso_transport)
    templates.env.globals["sso_button"] = sso.button if sso else None

    def record_usage(record: dict) -> None:
        c = conn()
        try:
            db.log_usage(c, stories.status(c).story, record)
        finally:
            c.close()

    def ai_profile() -> aisettings.Profile:
        """The running story's AI settings, read fresh for every call so panel changes apply at once."""
        c = conn()
        try:
            return aisettings.profile(c, stories.status(c).story, config.ai_defaults())
        finally:
            c.close()

    narrator = narrator or ClaudeNarrator(config.model, config.effort, config.api_key_env, usage_log=record_usage,
                                           cache_ttl=config.cache_ttl, profile=ai_profile,
                                           ollama_key=config.ollama_key, ollama_host=config.ollama_host,
                                           claude_key=config.claude_key)
    hub = app.state.hub = Hub()
    round_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)  # one round change at a time

    def conn():
        return db.connect(config.server_db_path)

    def on_db(fn, *args, **kwargs):
        """Call fn(connection, ...) and close the connection, or the server runs out of open files."""
        with closing(conn()) as c:
            return fn(c, *args, **kwargs)

    def current_user(request: Request) -> str | None:
        user = request.session.get("user")
        if user and not on_db(accounts.account_exists, user):
            request.session.clear()  # the owner removed this account
            return None
        return user

    def render(request: Request, name: str, status_code: int = 200, **context):
        user = current_user(request)
        st = on_db(stories.status)
        return templates.TemplateResponse(
            request,
            name,
            {"user": user, "server": st, "story_admin": admin_of(st.story, user), **context},
            status_code=status_code,
        )

    def admin_of(story_name: str | None, user: str | None) -> bool:
        if not story_name or not user:
            return False
        try:
            return on_db(controls.is_admin, stories.find_story(config.stories_dir, story_name), user)
        except stories.StoryError:
            return False

    def enforce_cap(story_name: str, sconn) -> None:
        """Pause the story once it reaches the owner's cap. Prompts already running still finish."""
        with closing(conn()) as c:
            st = stories.status(c)
            if st.story == story_name and st.online and controls.cap_reached(c, story_name, sconn):
                tell_online(story_name, sconn, "This story has reached the limit its owner set and is pausing now. "
                            "Everything is saved.")
                stories.pause(c)
                hub.notify_story(story_name)

    @contextmanager
    def running_story():
        """The running story and its database, or (None, None) when offline."""
        st = on_db(stories.status)
        if not st.online:
            yield None, None
            return
        story = stories.find_story(config.stories_dir, st.story)
        sconn = stories.open_story_db(story)
        try:
            yield story, sconn
        finally:
            sconn.close()

    def to(path: str):
        return RedirectResponse(path, status_code=303)

    def nearby(story_name: str, sconn, character: game.Character) -> list[dict]:
        """Who is at the same location, and whether a player is there to answer."""
        return [
            {"id": c.id, "name": c.name, "online": hub.active(story_name, c.id), "ai": c.owner is None}
            for c in game.characters_here(sconn, character)
        ]

    def live_context(story, sconn, character: game.Character) -> dict:
        """Everything on the play page that can change while it's open."""
        settings = story.game_settings()
        messages = game.recent_messages(sconn, character.id)
        return dict(
            character=character,
            messages=messages,
            # How many older messages sit above the first one shown, so each entry keeps its tint
            # as the list scrolls past its limit.
            message_offset=game.message_count(sconn, character.id) - len(messages),
            nearby=nearby(story.name, sconn, character),
            world_time=game.world_time(sconn, settings),
            round_number=rounds.current_round(sconn),
            round_vote=settings.round_vote,
            votes=rounds.votes(sconn),
            online=hub.online_users(story.name),
            skipping=rounds.is_skipping(sconn, character.id),
            skip_coming=bool(rounds.pending_skips(sconn)),
        )

    def make_scene(sconn, story, character: game.Character) -> Scene:
        settings = story.game_settings()
        others = game.other_characters(sconn, character.id)
        here = {c.id for c in game.characters_here(sconn, character)}
        status = {o.id: "ai" if o.owner is None else ("online" if hub.active(story.name, o.id) else "away")
                  for o in others}
        atlas = maps.atlas(story.path, sconn)
        points = maps.locate(atlas, [character, *others]) if atlas else {}
        at = points.get(character.id)
        return Scene(
            story=story.display_name,
            world_time=game.world_time(sconn, settings),
            world_state=game.world_state(sconn),
            working_memory=game.working_memory(sconn),
            character=character,
            need_levels=game.need_levels(sconn, character, settings),
            recent=game.recent_messages(sconn, character.id, limit=RECENT_MESSAGES),
            round_number=rounds.current_round(sconn),
            people=describe_people(others, here, status, settings.absent_characters,
                                   {o.id: atlas.between(at, points[o.id]) for o in others if at and o.id in points}),
            map=maps.describe_for_scene(atlas, character.name, at),
        )

    def add_people(sconn, story, character: game.Character, new: list[NewCharacter], present: list[str]) -> list[str]:
        """Track the people the narrator introduced, and line up who is with `character`. Returns new names."""
        settings = story.game_settings()
        character = game.get_character(sconn, character.id)
        here = character.location.strip().lower()
        added, with_them = [], list(present)
        for person in new:
            c = game.create_ai_character(sconn, settings, name=person.name, description=person.description,
                                         location=person.location or character.location)
            if c is not None:
                added.append(c.name)
                if c.location.strip().lower() == here:
                    with_them.append(c.name)
        game.gather(sconn, character, with_them)
        return added

    def tell_online(story_name: str, sconn, text: str, exclude: int | None = None) -> None:
        targets = [cid for cid in hub.online_characters(story_name) if cid != exclude]
        for cid in targets:
            game.add_message(sconn, cid, "system", text)
        hub.notify(story_name, targets)

    # --- Login ------------------------------------------------------------

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request):
        if current_user(request):
            return to("/")
        return render(request, "login.html", error=None)

    @app.post("/login", response_class=HTMLResponse)
    def login(request: Request, username: str = Form(""), password: str = Form("")):
        user = on_db(accounts.authenticate, username.strip(), password)
        if not user:
            return render(
                request,
                "login.html",
                status_code=401,
                error="That username and password don't match an account.",
                username=username,
            )
        request.session.clear()
        request.session["user"] = user
        return to("/")

    if sso:
        def sso_failed(request: Request, status_code: int, error: str):
            return render(request, "login.html", status_code=status_code, error=error)

        @app.get("/login/oidc")
        async def login_sso(request: Request):
            try:
                return await sso.start(request)
            except sso_login.SSOError as e:
                log.warning("Single sign-on: %s", e)
                return sso_failed(request, 502, "The login service can't be reached. Use your Coose password, or try later.")

        @app.get(sso_login.CALLBACK_PATH)
        async def login_sso_callback(request: Request):
            try:
                issuer, subject, name = await sso.finish(request)
            except sso_login.SSOError as e:
                log.warning("Single sign-on: %s", e)
                return sso_failed(request, 401, "That login didn't go through. Please try again.")
            user = on_db(accounts.authenticate_sso, issuer, subject, name)
            if not user:
                log.warning("Single sign-on: no account for %r", name)
                return sso_failed(request, 403, "You don't have a Coose account yet. Ask the server's host for one.")
            request.session.clear()
            request.session["user"] = user
            return to("/")

    @app.post("/logout")
    def logout(request: Request):
        request.session.clear()
        return to("/login")

    # --- Playing ----------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        user = current_user(request)
        if not user:
            return to("/login")
        with running_story() as (story, sconn):
            if story is None:
                return render(request, "offline.html")
            character = game.current_character(sconn, user)
            if character is None:
                return to("/characters")
            view = request.query_params.get("view", "chat")
            rules_file = story.path / "Rulebook" / "Character Rules.md"
            manual_file = story.path / "UserManual.md"
            return render(
                request,
                "play.html",
                story=story,
                view=view,
                **live_context(story, sconn, character),
                rules=rules_file.read_text(encoding="utf-8") if rules_file.exists() else "",
                manual=manual_file.read_text(encoding="utf-8") if manual_file.exists() else "",
                error=request.session.pop("error", None),
            )

    @app.get("/characters", response_class=HTMLResponse)
    def characters(request: Request):
        user = current_user(request)
        if not user:
            return to("/login")
        with running_story() as (story, sconn):
            if story is None:
                return render(request, "offline.html")
            if game.current_character(sconn, user) is not None:
                return to("/")
            settings = story.game_settings()
            return render(
                request,
                "characters.html",
                story=story,
                characters=game.playable_characters(sconn, user),
                counts=game.player_counts(sconn),
                limit=settings.players_per_character,
                can_create=settings.players_can_create,
                waiting=[c for c in game.pending_collectives(sconn) if (c.owner or "").lower() == user.lower()],
                notice=request.session.pop("notice", None),
                error=request.session.pop("error", None),
            )

    @app.post("/characters/{character_id}/join")
    def join(request: Request, character_id: int):
        user = current_user(request)
        if not user:
            return to("/login")
        with running_story() as (story, sconn):
            if story is None:
                return to("/")
            try:
                game.join(sconn, story.game_settings(), user, character_id)
            except game.GameError as e:
                request.session["error"] = str(e)
                return to("/characters")
            hub.notify_story(story.name)
        return to("/")

    @app.post("/leave")
    def leave(request: Request):
        user = current_user(request)
        if not user:
            return to("/login")
        with running_story() as (story, sconn):
            if story is not None:
                game.leave(sconn, user)
                hub.notify_story(story.name)
        return to("/characters")

    @app.get("/characters/new", response_class=HTMLResponse)
    def new_character_form(request: Request):
        user = current_user(request)
        if not user:
            return to("/login")
        with running_story() as (story, sconn):
            if story is None:
                return render(request, "offline.html")
            if not story.game_settings().players_can_create:
                return to("/characters")
            return render(request, "character_new.html", story=story, error=None, form={},
                          collectives=story.game_settings().collectives)

    @app.post("/characters/new", response_class=HTMLResponse)
    def new_character(
        request: Request,
        name: str = Form(""),
        description: str = Form(""),
        location: str = Form(""),
        item1: str = Form(""),
        item2: str = Form(""),
        item3: str = Form(""),
        item4: str = Form(""),
        visibility: str = Form("public"),
        collective: bool = Form(False),
    ):
        user = current_user(request)
        if not user:
            return to("/login")
        with running_story() as (story, sconn):
            if story is None:
                return to("/")
            settings = story.game_settings()
            if not settings.players_can_create:
                return to("/characters")
            form = dict(name=name, description=description, location=location,
                        items=[item1, item2, item3, item4], visibility=visibility, collective=collective)
            try:
                if game.current_character(sconn, user) is not None:
                    raise game.GameError("Leave your current character first.")
                character = game.create_character(
                    sconn, settings, name=name, description=description, location=location,
                    items=form["items"], visibility=visibility, owner=user, collective=collective,
                )
                if character.pending:
                    request.session["notice"] = (f"{character.name} is waiting for a story admin to approve it "
                                                 "as a collective character.")
                    return to("/characters")
                game.join(sconn, settings, user, character.id)
            except game.GameError as e:
                return render(request, "character_new.html", status_code=400, story=story, error=str(e), form=form,
                              collectives=settings.collectives)
        return to("/")

    @app.post("/prompt")
    def prompt(
        request: Request,
        background: BackgroundTasks,
        kind: str = Form("action"),
        text: str = Form(""),
    ):
        user = current_user(request)
        if not user:
            return to("/login")
        text = text.strip()
        with running_story() as (story, sconn):
            if story is None:
                return to("/")
            character = game.current_character(sconn, user)
            if character is None:
                return to("/characters")
            if not character.alive:
                request.session["error"] = f"{character.name} is dead. Leave and choose another character."
                return to("/")
            if kind not in game.PLAYER_KINDS:
                request.session["error"] = "That prompt type isn't available."
                return to("/")
            if not text:
                return to("/")
            if len(text) > MAX_PROMPT_CHARS:
                request.session["error"] = f"Prompts can be at most {MAX_PROMPT_CHARS} characters."
                return to("/")
            if round_locks[story.name].locked():
                request.session["error"] = "The round is changing. Try again in a moment."
                return to("/")
            if kind != "question" and rounds.is_skipping(sconn, character.id):
                request.session["error"] = (f"{character.name} is busy until the next round. "
                                            "You can still ask Questions.")
                return to("/")
            lock = game.character_lock(story.name, character.id)
            if not lock.acquire(blocking=False):
                request.session["error"] = f"{character.name} is still busy with the last prompt."
                return to("/")
            try:
                character = game.get_character(sconn, character.id)  # fresh, under the lock
                premise = load_premise(story.path)
                if kind == "question":
                    run_question(story, sconn, character, user, text, premise)
                else:
                    run_action(story, sconn, character, user, text, premise, background)
            finally:
                lock.release()
        return to("/#latest")

    def run_question(story, sconn, character, user, text, premise) -> None:
        scene = make_scene(sconn, story, character)
        game.add_message(sconn, character.id, "question", text, username=user)
        hub.notify(story.name, [character.id])
        try:
            answer = narrator.question(premise, scene, text)
        except NarratorError as e:
            game.add_message(sconn, character.id, "system", narrator_failed(e))
            hub.notify(story.name, [character.id])
            return
        game.add_message(sconn, character.id, "answer", answer.answer)
        added = add_people(sconn, story, character, answer.new_characters, answer.present)
        if added:
            game.add_message(sconn, character.id, "system", f"Now tracked as characters: {join_names(added)}.")
            hub.notify_story(story.name)  # others' "who is here" lists change too
        hub.notify(story.name, [character.id])

    def run_action(story, sconn, character, user, text, premise, background: BackgroundTasks) -> None:
        settings = story.game_settings()
        scene = make_scene(sconn, story, character)
        game.add_message(sconn, character.id, "action", text, username=user)
        hub.notify(story.name, [character.id])
        others = game.other_characters(sconn, character.id)
        atlas = maps.atlas(story.path, sconn)
        before = maps.locate(atlas, [character, *others]).get(character.id) if atlas else None
        try:
            result = narrator.action(premise, scene, text, existing=[character.name] + [o.name for o in others])
        except NarratorError as e:
            game.add_message(sconn, character.id, "system", narrator_failed(e))
            hub.notify(story.name, [character.id])
            return
        skip = result.minutes_elapsed > settings.skip_threshold_minutes
        outcome = game.ActionOutcome(**result.model_dump(exclude={"new_characters", "present", "position", "new_places"}))
        game.apply_action(sconn, character, outcome, advance_clock=not skip)
        if atlas:
            maps.apply_move(sconn, atlas, character.id, before, result.position, result.new_places)
        game.add_message(sconn, character.id, "narration", result.narration)
        if add_people(sconn, story, character, result.new_characters, result.present) or result.present:
            hub.notify_story(story.name)
        skip_now = False
        if skip:
            rounds.add_skip(sconn, character.id, result.minutes_elapsed, text)
            game.add_message(
                sconn, character.id, "system",
                f"This takes about {format_minutes(result.minutes_elapsed)}, so time will skip ahead at the next "
                f"round. Until then {character.name} is occupied, but you can still ask Questions.",
            )
            tell_online(story.name, sconn, "A time skip is coming at the next round.", exclude=character.id)
            # Nobody else is here to keep playing, so the skip happens at once.
            mine = {u.lower() for u in game.players_of(sconn, character.id)}
            skip_now = all(u.lower() in mine for u in hub.online_users(story.name))
        hub.notify(story.name, [character.id])
        if others:
            # Runs after the acting player gets their page back, so they don't wait on it.
            background.add_task(judge_witnesses, story.name, scene, text, result, [o.id for o in others], premise,
                                before)
        if skip_now or rounds.round_due(sconn, settings):
            background.add_task(change_round, story.name)
        background.add_task(enforce_cap_by_name, story.name)

    def enforce_cap_by_name(story_name: str) -> None:
        story = stories.find_story(config.stories_dir, story_name)
        sconn = stories.open_story_db(story)
        try:
            enforce_cap(story_name, sconn)
        finally:
            sconn.close()

    def change_round(story_name: str) -> None:
        """Close the round: one AI pass over the whole world, then Logbook, notices and a snapshot."""
        lock = round_locks[story_name]
        if not lock.acquire(blocking=False):
            return  # already changing
        try:
            story = stories.find_story(config.stories_dir, story_name)
            sconn = stories.open_story_db(story)
            try:
                settings = story.game_settings()
                online = hub.online_characters(story_name)
                context = rounds.round_context(sconn, settings, story.display_name, online,
                                               maps.atlas(story.path, sconn))
                try:
                    result = narrator.round_change(load_premise(story.path), context)
                except NarratorError as e:
                    log.warning("Round change in %s failed: %s", story_name, e)
                    tell_online(story_name, sconn, f"The round change failed ({e}). It will be tried again "
                                "after the next Action, or by voting.")
                    return
                outcome = rounds.RoundOutcome(
                    **result.model_dump(exclude={"characters"}),
                    characters=[rounds.CharacterUpdate(**c.model_dump()) for c in result.characters],
                )
                rounds.apply_round(sconn, story.path, settings, outcome, online)
                hub.notify_story(story_name)
                enforce_cap(story_name, sconn)
            finally:
                sconn.close()
        finally:
            lock.release()

    def run_backfill(story_name: str, character_id: int) -> None:
        """Write a backstory for a character who sat out a skip while offline."""
        lock = game.character_lock(story_name, character_id)
        if not lock.acquire(timeout=300):
            return
        try:
            story = stories.find_story(config.stories_dir, story_name)
            sconn = stories.open_story_db(story)
            try:
                minutes = rounds.take_backfill(sconn, character_id)
                character = game.get_character(sconn, character_id)
                if not minutes or character is None or not character.alive:
                    return
                try:
                    result = narrator.backfill(load_premise(story.path), make_scene(sconn, story, character), minutes)
                except NarratorError as e:
                    rounds.owe_backfill(sconn, character_id, minutes)
                    game.add_message(sconn, character_id, "system",
                                     f"The narrator couldn't write what happened while you were away: {e}. "
                                     "It will try again when you next come back.")
                    hub.notify(story_name, [character_id])
                    return
                game.apply_action(sconn, character, game.ActionOutcome(
                    narration=result.narration, minutes_elapsed=0, location=result.location,
                    condition=result.condition, learned=result.learned,
                ), count=False)
                game.add_message(sconn, character_id, "narration",
                                 f"While you were away ({format_minutes(minutes)}): {result.narration}")
                hub.notify(story_name, [character_id])
            finally:
                sconn.close()
        finally:
            lock.release()

    @app.post("/vote")
    def vote(request: Request, background: BackgroundTasks):
        user = current_user(request)
        if not user:
            return to("/login")
        with running_story() as (story, sconn):
            if story is None or game.current_character(sconn, user) is None:
                return to("/")
            if not story.game_settings().round_vote:
                request.session["error"] = "This story doesn't use round votes."
                return to("/")
            rounds.add_vote(sconn, user)
            online = hub.online_users(story.name) or [user]
            if rounds.vote_passes(sconn, online):
                background.add_task(change_round, story.name)
            hub.notify_story(story.name)
        return to("/")

    def judge_witnesses(story_name: str, scene: Scene, text: str, result: AuthorResult,
                        candidate_ids: list[int], premise: str, began: maps.Point | None = None) -> None:
        story = stories.find_story(config.stories_dir, story_name)
        sconn = stories.open_story_db(story)
        try:
            candidates = [c for c in (game.get_character(sconn, i) for i in candidate_ids) if c and c.alive]
            if not candidates:
                return
            atlas = maps.atlas(story.path, sconn)
            if atlas and began:
                scene = replace(scene, witness_distances=witness_distances(
                    atlas, began, game.get_character(sconn, scene.character.id), candidates))
            try:
                reports = narrator.witnesses(premise, scene, text, result, candidates)
            except NarratorError as e:
                log.warning("Witness pass for %s failed: %s", scene.character.name, e)
                return
            by_name = {c.name.lower(): c for c in candidates}
            seen = []
            for report in reports:
                witness = by_name.get(report.name.strip().lower())
                if witness is None or witness.id in seen or not report.narration.strip():
                    continue
                seen.append(witness.id)
                game.add_message(sconn, witness.id, "witness", report.narration)
                game.add_knowledge(sconn, witness.id, report.learned)
            hub.notify(story_name, seen)
        finally:
            sconn.close()

    # --- Story admins -----------------------------------------------------

    @contextmanager
    def admin_story(user: str | None):
        """The running story (online or paused) and its database, if `user` is one of its admins."""
        st = on_db(stories.status)
        if not st.story or not admin_of(st.story, user):
            yield None, None
            return
        story = stories.find_story(config.stories_dir, st.story)
        sconn = stories.open_story_db(story)
        try:
            yield story, sconn
        finally:
            sconn.close()

    @app.get("/admin", response_class=HTMLResponse)
    def admin_page(request: Request):
        user = current_user(request)
        if not user:
            return to("/login")
        with admin_story(user) as (story, sconn):
            if story is None:
                return to("/")
            settings = story.game_settings()
            counts = game.player_counts(sconn)
            characters = [game.Character.from_row(r) for r in sconn.execute(
                "SELECT * FROM characters WHERE pending = 0 ORDER BY alive DESC, name COLLATE NOCASE")]
            atlas = maps.atlas(story.path, sconn)
            living = [c for c in characters if c.alive]
            points = maps.locate(atlas, living) if atlas else {}
            return render(
                request, "admin.html", story=story, log=admin.recent(sconn), characters=characters,
                counts=counts, online=hub.online_characters(story.name),
                world_time=game.world_time(sconn, settings), round_number=rounds.current_round(sconn),
                cap=on_db(controls.describe_cap, story), lore=admin.pending_lore(story.path),
                waiting=game.pending_collectives(sconn),
                removed=game.removed_players(sconn), help=admin.HELP,
                maps=[maps.drawing(atlas, m, living, points) for m in atlas.maps],
                where={cid: f"{atlas.describe(p)} ({p.map})" for cid, p in points.items()},
                map_problems=maps.load_maps(story.path)[1],
            )

    @app.post("/admin")
    def admin_command(request: Request, background: BackgroundTasks, text: str = Form("")):
        user = current_user(request)
        if not user:
            return to("/login")
        text = text.strip()
        with admin_story(user) as (story, sconn):
            if story is None:
                return to("/")
            if not text:
                return to("/admin")
            admin.log(sconn, "command", text[:MAX_PROMPT_CHARS], username=user)
            try:
                result = admin.run(sconn, story.path, text)
                reply = carry_out(story, sconn, result, background)
            except (admin.CommandError, rounds.RoundError, game.GameError) as e:
                reply = str(e)
            except NarratorError as e:
                reply = f"The AI couldn't carry that out: {e}. Nothing changed."
            admin.log(sconn, "reply", reply)
        return to("/admin#latest")

    def carry_out(story, sconn, result: admin.CommandResult, background: BackgroundTasks) -> str:
        reply = result.reply
        if result.force_round:
            if round_locks[story.name].locked():
                return "A round change is already happening."
            background.add_task(change_round, story.name)
        if result.rollback_to is not None:
            rounds.rollback(story.path, sconn, result.rollback_to)
            reply = f"The story is back at the start of round {result.rollback_to}."
            result.notify_all = True
        if result.ai is not None:
            command, text = result.ai
            online = hub.online_characters(story.name)
            context = rounds.round_context(sconn, story.game_settings(), story.display_name, online,
                                           maps.atlas(story.path, sconn))
            outcome = narrator.intervene(load_premise(story.path), context, command, text)
            result.notify = admin.apply_intervention(sconn, outcome, story.path)
            reply = outcome.reply
        if result.notify_all:
            hub.notify_story(story.name)
        elif result.notify:
            hub.notify(story.name, result.notify)
        return reply

    # --- Schedules --------------------------------------------------------

    if run_scheduler:
        def scheduler() -> None:
            last = datetime.now()
            while True:
                time.sleep(20)
                now = datetime.now()
                try:
                    with closing(conn()) as c:
                        before = stories.status(c).story
                        events = controls.schedule_tick(c, config.stories_dir, last, now)
                    for e in events:
                        log.info("Schedule: %s", e)
                    if events and before:
                        hub.notify_story(before)  # open pages reload and find the story offline
                except Exception:  # the scheduler must keep running
                    log.exception("Schedule check failed")
                last = now

        threading.Thread(target=scheduler, name="coose-schedule", daemon=True).start()

    # --- Live updates -----------------------------------------------------

    @app.get("/live", response_class=HTMLResponse)
    def live_fragment(request: Request):
        """The parts of the play page that change: the chat and who is nearby."""
        user = current_user(request)
        if not user:
            return HTMLResponse("", status_code=401)
        with running_story() as (story, sconn):
            character = game.current_character(sconn, user) if story else None
            if character is None:
                return HTMLResponse("", status_code=409)  # the page reloads and finds its way
            return render(request, "_live.html", story=story, **live_context(story, sconn, character))

    @app.websocket("/ws")
    async def live_socket(ws: WebSocket):
        user = ws.session.get("user")
        st = on_db(stories.status)
        character = None
        if user and st.online and on_db(accounts.account_exists, user):
            sconn = stories.open_story_db(stories.find_story(config.stories_dir, st.story))
            try:
                character = game.current_character(sconn, user)
            finally:
                sconn.close()
        if character is None:
            await ws.close(code=1008)
            return
        await ws.accept()
        handle = hub.add(st.story, character.id, ws, user)
        hub.notify_story(st.story, exclude=handle)  # presence changed
        sconn = stories.open_story_db(stories.find_story(config.stories_dir, st.story))
        try:
            owed = character.id in rounds.backfills(sconn)
        finally:
            sconn.close()
        if owed:
            asyncio.get_running_loop().run_in_executor(None, run_backfill, st.story, character.id)
        try:
            while True:
                await ws.receive_text()  # the page pings to keep tunnels from timing out
        except WebSocketDisconnect:
            pass
        finally:
            hub.remove(st.story, character.id, handle)
            hub.notify_story(st.story)

    return app


def narrator_failed(e: NarratorError) -> str:
    return f"The narrator couldn't respond: {e}. Nothing changed; you can try again."


def witness_distances(atlas: maps.Atlas, began: maps.Point, actor: game.Character,
                      candidates: list[game.Character]) -> dict[int, str]:
    """How far each candidate witness is from where an action began and, if it moved, where it ended."""
    points = maps.locate(atlas, [actor, *candidates])
    ended = points.get(actor.id, began)
    found = {}
    for c in candidates:
        if c.id not in points:
            continue
        # Measured from the witness, so it also says which way they look.
        start, end = (atlas.between(points[c.id], p) for p in (began, ended))
        if start:
            found[c.id] = f"it began {start}" + (f"; it ended {end}" if end and ended != began else "")
    return found


def join_names(names: list[str]) -> str:
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]
