"""The central app. Run it with:  uvicorn --factory app.main:create_app --port 8000"""
from contextlib import asynccontextmanager

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import (admin, chat_api, install, oauth, runner_api, triggers, ui, ui_build, ui_library, ui_triggers,
                 ui_workflows, workflows)
from app.db import Base, add_missing_columns, make_engine, make_sessionmaker
from app.services import sweep_leases


def drop_auto_level(Session):
    """Actions no longer run on their own: saved "auto" levels become "approval"."""
    from app.models import Task, ToolDefault
    with Session() as db:
        for d in db.query(ToolDefault).filter(ToolDefault.level == "auto"):
            d.level = "approval"
        for t in db.query(Task):
            if "auto" in (t.tool_levels or {}).values():
                t.tool_levels = {k: ("approval" if v == "auto" else v) for k, v in t.tool_levels.items()}
        db.commit()


def create_app(database_url: str | None = None, start_scheduler: bool = True, fetch_transport=None) -> FastAPI:
    engine = make_engine(database_url)
    Base.metadata.create_all(engine)
    add_missing_columns(engine)
    Session = make_sessionmaker(engine)
    drop_auto_level(Session)

    @asynccontextmanager
    async def lifespan(app):
        scheduler = None
        if start_scheduler:  # marks runs whose runner stopped heartbeating as "interrupted"; wakes workflow waits
            def sweep():
                with Session() as db:
                    sweep_leases(db)
                    workflows.tick(db)
                    triggers.tick(db)
            scheduler = BackgroundScheduler()
            scheduler.add_job(sweep, "interval", seconds=10)
            scheduler.start()
        yield
        if scheduler:
            scheduler.shutdown()

    app = FastAPI(title="CSM Agent Engine", lifespan=lifespan)
    app.state.Session = Session
    app.state.fetch_transport = fetch_transport  # tests swap in a fake web
    app.include_router(runner_api.router)
    app.include_router(ui.router)
    app.include_router(ui_build.router)
    app.include_router(admin.router)
    app.include_router(ui_workflows.router)
    app.include_router(chat_api.router)
    app.include_router(oauth.router)
    app.include_router(install.router)
    app.include_router(ui_triggers.router)
    app.include_router(ui_library.router)

    @app.exception_handler(StarletteHTTPException)
    async def friendly_errors(request: Request, exc: StarletteHTTPException):
        """A person in the browser gets a readable page with a way back; programs keep the JSON error."""
        api = request.url.path.startswith(("/runner/", "/mcp", "/hooks/", "/oauth", "/.well-known", "/install"))
        if api or exc.status_code < 400 or "text/html" not in request.headers.get("accept", ""):
            return await http_exception_handler(request, exc)
        return ui.error_page(request, exc.status_code, str(exc.detail))
    return app
