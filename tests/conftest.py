import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import services as S
from app.auth import hash_password
from app.main import create_app
from app.models import Account, ToolDefault, User
from app.seed import TOOL_DEFAULTS, seed
from runner.client import AppClient
from runner.engine import Engine
from runner.providers.fake import FakeProvider


class NoModel:
    """Fast tests run without the embedding model: this is also the 'model unavailable' fallback (keywords only).
    The real model is tested in test_knowledge_accuracy.py."""
    name = "none"

    def passages(self, texts):
        return None

    def query(self, text):
        return None


@pytest.fixture(autouse=True)
def fake_embedder(request):
    from app import embeddings
    if "real_model" in request.keywords:
        yield
        return
    old = embeddings.get()
    embeddings.use(NoModel())
    yield
    embeddings.use(old)


@pytest.fixture(autouse=True)
def runner_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CSM_RUNNER_HOME", str(tmp_path / "runner"))
    for v in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(v, raising=False)


@pytest.fixture
def db_url(tmp_path):
    return f"sqlite:///{tmp_path / 'app.db'}"


@pytest.fixture
def app(db_url):
    a = create_app(db_url, start_scheduler=False)
    seed(a.state.Session, "pw")
    return a


def run(coro):
    return asyncio.run(coro)


def browser(app, email: str) -> TestClient:
    c = TestClient(app)
    r = c.post("/login", data={"email": email, "password": "pw"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return c


def user(app, email: str) -> User:
    with app.state.Session() as db:
        return db.scalar(select(User).where(User.email == email))


def add_user(app, email: str, name: str, accounts: list[str]) -> User:
    with app.state.Session() as db:
        u = User(email=email, name=name, password_hash=hash_password("pw"))
        db.add(u)
        db.flush()
        db.add_all([Account(user_id=u.id, name=a) for a in accounts])
        db.add_all([ToolDefault(user_id=u.id, tool=t, level=l) for t, l in TOOL_DEFAULTS.items()])
        db.commit()
        return u


def set_level(app, email: str, tool: str, level: str):
    """Set the user's default level for a tool."""
    with app.state.Session() as db:
        u = db.scalar(select(User).where(User.email == email))
        d = db.get(ToolDefault, (u.id, tool))
        if d:
            d.level = level
        else:
            db.add(ToolDefault(user_id=u.id, tool=tool, level=level))
        db.commit()


def set_task_tools(app, task_id: int, tool_levels: dict, **fields):
    """Choose the tools for a task (tool id -> level, '' = the user's default)."""
    from app.models import Task
    with app.state.Session() as db:
        t = db.get(Task, task_id)
        t.tool_levels = tool_levels
        for k, v in fields.items():
            setattr(t, k, v)
        db.commit()


def pair_runner(app, email: str) -> AppClient:
    """Pair a runner for this user through the real API, talking to the app in-process."""
    with app.state.Session() as db:
        code = S.new_pairing_code(db, db.scalar(select(User).where(User.email == email)))
    transport = httpx.ASGITransport(app=app)
    out = run(AppClient("http://app", transport=transport).pair(code, f"laptop-{email}"))
    return AppClient("http://app", out.token, transport=transport)


def engine(client: AppClient, script: list[tuple], mock: bool = True,
           connected: set[str] | None = None) -> tuple[Engine, FakeProvider]:
    fake = FakeProvider(script)
    return Engine(client, {"claude": fake}, mock=mock, connected=connected), fake


async def claim_and_handle(client: AppClient, eng: Engine):
    bundle = await client.claim()
    assert bundle is not None, "expected a run to claim"
    await eng.handle(bundle)
    return bundle
