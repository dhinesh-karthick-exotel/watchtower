"""The central app. Run it with:  uvicorn --factory app.main:create_app --port 8000"""
from contextlib import asynccontextmanager

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI

from app import admin, chat_api, install, oauth, runner_api, ui, ui_build, ui_workflows, workflows
from app.db import Base, make_engine, make_sessionmaker
from app.services import sweep_leases


def create_app(database_url: str | None = None, start_scheduler: bool = True, fetch_transport=None) -> FastAPI:
    engine = make_engine(database_url)
    Base.metadata.create_all(engine)
    Session = make_sessionmaker(engine)

    @asynccontextmanager
    async def lifespan(app):
        scheduler = None
        if start_scheduler:  # marks runs whose runner stopped heartbeating as "interrupted"; wakes workflow waits
            def sweep():
                with Session() as db:
                    sweep_leases(db)
                    workflows.tick(db)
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
    return app
