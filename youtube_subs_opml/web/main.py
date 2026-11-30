from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from ..logs import configure_logging
from .auth import register_oauth_clients
from .auth import router as auth_router
from .config import get_settings
from .deps import get_optional_user
from .models import User
from .routes.categories import router as categories_router
from .routes.channels import router as channels_router
from .routes.feed import router as feed_router
from .routes.opml import router as opml_router
from .routes.podcast import router as podcast_router
from .routes.quickswitch import router as quickswitch_router
from .routes.settings import router as settings_router
from .routes.watch import router as watch_router
from .services import library_metrics
from .services.scheduler import start_scheduler, stop_scheduler
from .templating import templates


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    # Without this the app's own loggers have no handler: INFO goes nowhere,
    # and warnings and tracebacks reach stderr as bare multi-line text.
    configure_logging()
    settings = get_settings()
    if settings.local_mode:
        # No Keycloak/Postgres locally: build the schema and skip OIDC setup.
        from .db import init_local_schema

        init_local_schema()
    else:
        register_oauth_clients(settings)
    start_scheduler()
    library_metrics.register()
    yield
    stop_scheduler()


app = FastAPI(title="YouTube Subscriptions OPML", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=get_settings().session_secret, max_age=86400 * 14)

app.mount(
    "/static",
    StaticFiles(directory=str(Path(__file__).parent / "static")),
    name="static",
)
app.include_router(auth_router)
app.include_router(categories_router)
app.include_router(channels_router)
app.include_router(feed_router)
app.include_router(opml_router)
app.include_router(podcast_router)
app.include_router(quickswitch_router)
app.include_router(settings_router)
app.include_router(watch_router)


@app.exception_handler(401)
async def unauthorized_handler(request: Request, exc: Exception) -> JSONResponse | RedirectResponse:
    accept = request.headers.get("accept", "")
    if "text/html" in accept:
        return RedirectResponse("/auth/login", status_code=303)
    return JSONResponse(status_code=401, content={"detail": "Not authenticated"})


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", response_model=None)
def index(
    request: Request,
    user: User | None = Depends(get_optional_user),
):
    if user is not None:
        return RedirectResponse("/watch", status_code=303)
    return templates.TemplateResponse(request, "login.html", context={"user": None})
