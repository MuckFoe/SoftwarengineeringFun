"""The app factory (constitution rule 9). Routers for other modules are added here
as they exist (tasks 29, 30, 34).
"""

import asyncio
import logging
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

import asyncpg
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

from app import clock, db
from app.accounts import repo as accounts_repo
from app.accounts.api import router as accounts_router
from app.auth.deps import current_user
from app.auth.oidc import build_oauth, session_claims, verified_access_token_claims
from app.chat.api import router as chat_router
from app.config import Settings
from app.games.api import router as games_router
from app.games.chess import stale as chess_stale
from app.games.chess.api import router as chess_router
from app.games.chess.ws import router as chess_ws_router
from app.games.rps import stale as rps_stale
from app.games.rps.api import router as rps_router
from app.games.rps.ws import router as rps_ws_router
from app.gifs.giphy import GiphyClient
from app.gifs.ratelimit import POSTS_PER_MINUTE, SEARCHES_PER_MINUTE, SlidingWindowLimiter
from app.hints import service as hints_service
from app.hints.api import router as hints_router
from app.hints.llm import LlmClient
from app.home.api import router as home_router
from app.learn import stale as learn_stale
from app.learn.api import router as learn_router
from app.learn.ws import router as learn_ws_router
from app.playground import stale as playground_stale
from app.playground.config import load_playground_config
from app.playground.routes import ViewRoutes, hide_view_addresses
from app.playground.routes import router as playground_router
from app.playground.service import Playground
from app.playground.socket import drain_gif_tasks as drain_playground_gif_tasks
from app.playground.socket import router as playground_ws_router
from app.present import stale as present_stale
from app.present.api import router as present_router
from app.present.ws import drain_gif_tasks as drain_present_gif_tasks
from app.present.ws import router as present_ws_router
from app.problems.api import router as problems_router
from app.problems.images_api import router as images_router
from app.problems.service import register_on_problem_deleted, unregister_on_problem_deleted
from app.scratch import repo as scratch_repo
from app.sessions.api import router as sessions_router
from app.sessions.service import on_problem_deleted
from app.sessions.stale import run_periodically
from app.sessions.ws import drain_gif_tasks, drain_runs
from app.sessions.ws import router as sessions_ws_router
from app.sketch.api import router as sketch_router

# backend/app/main.py -> backend/app -> backend -> repo root -> frontend/dist
FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"

logger = logging.getLogger(__name__)


def _limiter_now() -> float:
    return clock.now().timestamp()


async def reconcile_scratch_runs(pool: asyncpg.Pool) -> int:
    """Spec 011 FR-9/FR-10: a run left `running` by a restart becomes `interrupted`,
    keeping its saved output. Called once at startup, before connections are accepted."""
    async with pool.acquire() as conn:
        return await scratch_repo.interrupt_running(conn)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Opens the DB pool and starts the hourly stale-session jobs (task 26; specs 006,
    013). Spec 007: also the GIPHY client and the app-wide search and post limiters, on
    `app.state`.

    Migrating and seeding the database is a one-time startup step (app/asgi.py), not
    part of this lifespan: it would otherwise re-run for every `create_app()` call,
    including every test's.
    """
    pool = await db.create_pool(app.state.settings.database_url)
    app.state.pool = pool
    await reconcile_scratch_runs(pool)
    settings = app.state.settings
    app.state.giphy = GiphyClient(settings.giphy_base_url, settings.giphy_api_key)
    app.state.gif_search_limiter = SlidingWindowLimiter(SEARCHES_PER_MINUTE, 60, _limiter_now)
    app.state.gif_post_limiter = SlidingWindowLimiter(POSTS_PER_MINUTE, 60, _limiter_now)
    # Spec 020 FR-1, FR-2: hints only with a model configured.
    app.state.hint_llm = (
        LlmClient(
            settings.hint_llm_base_url,
            settings.hint_llm_model or "",
            settings.hint_llm_api_key,
            settings.hint_llm_reasoning_effort,
        )
        if settings.hint_llm_base_url
        else None
    )

    # Spec 023 FR-20: optional, so a missing or malformed setting never stops the app.
    playground_config = load_playground_config()
    if not playground_config.configured:
        logger.warning("playground not configured: %s", "; ".join(playground_config.problems))
    app.state.playground = Playground(playground_config)

    async def _on_problem_deleted(problem_id: uuid.UUID) -> None:
        async with pool.acquire() as conn:
            await on_problem_deleted(conn, problem_id)

    register_on_problem_deleted(_on_problem_deleted)
    stale_task = asyncio.create_task(run_periodically(pool))
    learn_stale_task = asyncio.create_task(learn_stale.run_periodically(pool))
    present_stale_task = asyncio.create_task(present_stale.run_periodically(pool))
    chess_stale_task = asyncio.create_task(chess_stale.run_periodically(pool))
    rps_stale_task = asyncio.create_task(rps_stale.run_periodically(pool))
    playground_task = asyncio.create_task(app.state.playground.run_periodically(pool))
    playground_stale_task = asyncio.create_task(
        playground_stale.run_periodically(pool, app.state.playground)
    )
    try:
        yield
    finally:
        unregister_on_problem_deleted(_on_problem_deleted)
        stale_task.cancel()
        learn_stale_task.cancel()
        present_stale_task.cancel()
        chess_stale_task.cancel()
        rps_stale_task.cancel()
        playground_task.cancel()
        playground_stale_task.cancel()
        await drain_runs()
        await drain_gif_tasks()
        await drain_present_gif_tasks()
        await drain_playground_gif_tasks()
        await app.state.playground.close()
        await app.state.giphy.aclose()
        await hints_service.drain()
        if app.state.hint_llm is not None:
            await app.state.hint_llm.aclose()
        await pool.close()


def app_path(request: Request) -> str:
    """Request path relative to the mount (scope `root_path` removed). Every in-app path
    test, such as the SPA fallback's `/api/` check, uses this, never `request.url.path`."""
    path: str = request.scope["path"]
    root_path: str = request.scope.get("root_path", "")
    return path[len(root_path) :] if root_path and path.startswith(root_path) else path


def safe_next(next: str) -> str:
    """An app-relative path to return to after sign-in; anything that could leave the app
    (`//host`, `/\\host`, an absolute URL) becomes "/"."""
    if not next.startswith("/") or next.startswith(("//", "/\\")):
        return "/"
    return next


# What can be written into a CSP source without ending it: no space, quote, `;` or `,`.
_CSP_BASE = re.compile(r"https?://[A-Za-z0-9.:\[\]-]+(?:/[A-Za-z0-9._~-]+)*")


def app_page_csp(base_url: str) -> str:
    """The policy of every app document: the only frames it may show (spec 013 Isolation 3,
    spec 023 Pages 3) are presentations and playground pages. A frame navigating itself is
    checked against this too, so it cannot leave for another address (013 AC-16, 023 AC-27).
    A source path ending in `/` covers everything below it."""
    base = base_url.rstrip("/")
    if not _CSP_BASE.fullmatch(base):
        raise ValueError(f"not usable in a Content-Security-Policy: {base_url!r}")
    return f"frame-src {base}/api/present/sessions/ {base}/api/playground/view/"


def create_app(settings: Settings) -> FastAPI:
    public_page_csp: str | None = None
    if settings.public_base_url:
        try:
            public_page_csp = app_page_csp(settings.public_base_url)
        except ValueError as err:
            raise ValueError(f"PUBLIC_BASE_URL is {err}") from None

    app = FastAPI(lifespan=lifespan)
    app.state.settings = settings
    app.state.chess_hubs = {}
    app.state.rps_hubs = {}
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_cookie_key,
        max_age=settings.session_max_age_seconds,
        # Scoped to this app on a shared host (spec 005 FR3).
        session_cookie=settings.session_cookie_name,
        path=settings.base_path or "/",
        https_only=settings.cookie_secure,
    )
    # Outermost, as it is added last: containers' pages have nothing to do with the cookie.
    app.add_middleware(ViewRoutes)
    hide_view_addresses()
    oauth = build_oauth(settings)
    app.include_router(problems_router)
    app.include_router(images_router)
    app.include_router(sessions_router)
    app.include_router(chat_router)
    app.include_router(sketch_router)
    app.include_router(hints_router)
    app.include_router(sessions_ws_router)
    app.include_router(learn_router)
    app.include_router(learn_ws_router)
    app.include_router(present_router)
    app.include_router(present_ws_router)
    app.include_router(playground_router)
    app.include_router(playground_ws_router)
    app.include_router(accounts_router)
    app.include_router(home_router)
    app.include_router(games_router)
    app.include_router(chess_router)
    app.include_router(chess_ws_router)
    app.include_router(rps_router)
    app.include_router(rps_ws_router)

    @app.exception_handler(HTTPException)
    async def _http_exception(request: Request, exc: HTTPException) -> JSONResponse:
        # The HTTP contract's error bodies (e.g. {error: "missing_role", role}) are not
        # wrapped in {"detail": ...}, unlike FastAPI's default handler.
        body = exc.detail if isinstance(exc.detail, dict) else {"detail": exc.detail}
        return JSONResponse(body, status_code=exc.status_code, headers=exc.headers)

    async def _authorize(
        request: Request, next: str, appearance: str | None, **params: str
    ) -> Response:
        request.session["next"] = safe_next(next)
        if settings.public_base_url:
            redirect_uri = f"{settings.public_base_url}/api/auth/callback"
        else:
            redirect_uri = str(request.url_for("auth_callback"))
        # Spec 003 FR-18: the login theme reads this hint from its URL; anything else is dropped.
        if appearance in ("light", "dark"):
            params["appearance"] = appearance
        return await oauth.keycloak.authorize_redirect(request, redirect_uri, **params)

    @app.get("/api/auth/login")
    async def login(request: Request, next: str = "/", appearance: str | None = None) -> Response:
        return await _authorize(request, next, appearance)

    @app.get("/api/auth/register")
    async def register(
        request: Request, next: str = "/", appearance: str | None = None
    ) -> Response:
        # Spec 012 FR-10: `prompt=create` opens the realm's sign-up page instead of sign-in.
        return await _authorize(request, next, appearance, prompt="create")

    @app.get("/api/auth/callback", name="auth_callback")
    async def auth_callback(request: Request) -> Response:
        token = await oauth.keycloak.authorize_access_token(request)
        access_claims = await verified_access_token_claims(oauth.keycloak, token)
        settings = app.state.settings
        claims = session_claims(
            access_claims, settings.oidc_client_id, settings.session_max_age_seconds
        )
        next_url = safe_next(request.session.get("next", "/"))
        request.session.clear()
        request.session.update(claims)
        return RedirectResponse(settings.base_path + next_url)

    @app.post("/api/auth/logout", status_code=204)
    async def logout(request: Request) -> Response:
        request.session.clear()
        return Response(status_code=204)

    @app.get("/api/me")
    async def me(request: Request) -> JSONResponse:
        user = current_user(request)
        if user is None:
            return JSONResponse({"signed_in": False, "roles": []})
        # Spec 012: the account's preferences (or null before the first write); never the sub.
        async with request.app.state.pool.acquire() as conn:
            preferences = await accounts_repo.get_preferences(conn, user.sub)
        return JSONResponse(
            {
                "signed_in": True,
                "name": user.name,
                "roles": user.roles,
                "preferences": None if preferences is None else asdict(preferences),
            }
        )

    if (FRONTEND_DIST / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")
    # The app icon, favicon and web manifest (frontend/public/icons, copied into the build).
    if (FRONTEND_DIST / "icons").is_dir():
        app.mount("/icons", StaticFiles(directory=FRONTEND_DIST / "icons"), name="icons")

    # Spec 015 FR-3/FR-11: brand assets, unauthenticated so guests get them. No mount (or no
    # generated brand.css) answers an empty stylesheet so the unconditional <link> never errors.
    brand_root = Path(settings.brand_assets_dir)

    @app.get("/brand/{asset_path:path}", include_in_schema=False)
    def brand_asset(asset_path: str) -> Response:
        root = brand_root.resolve()
        target = (root / asset_path).resolve()
        if target.is_file() and target.is_relative_to(root):
            return FileResponse(target)
        if asset_path == "brand.css":
            return Response("", media_type="text/css")
        return JSONResponse({"error": "not_found"}, status_code=404)

    async def _spa_fallback(scope: Scope, receive: Receive, send: Send) -> None:
        # Reached only once every route (including any added after create_app() returns,
        # e.g. in tests) has failed to match. Any non-API path falls back to the SPA shell;
        # the frontend's own router decides what to render client-side.
        request = Request(scope, receive=receive)
        if app_path(request).startswith("/api/"):
            response: Response = JSONResponse({"error": "not_found"}, status_code=404)
        else:
            page_csp = public_page_csp
            if page_csp is None:  # local: no PUBLIC_BASE_URL, so the address it was opened at
                origin = f"{request.url.scheme}://{request.headers.get('host', '')}"
                try:
                    page_csp = app_page_csp(origin + settings.base_path)
                except ValueError:
                    page_csp = "frame-src 'none'"
            response = FileResponse(
                FRONTEND_DIST / "index.html",
                # no-cache: the shell names the hashed bundles, so a stale copy keeps showing the
                # previous deploy. The browser revalidates it (ETag) on every load.
                headers={
                    "Content-Security-Policy": page_csp,
                    "Cache-Control": "no-cache",
                },
            )
        await response(scope, receive, send)

    app.router.default = _spa_fallback

    return app
