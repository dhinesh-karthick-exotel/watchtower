"""Admin: manages people, accounts and tool access; never sees other users' work."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import admin
from app.models import Account, Runner, ToolDefault, User
from tests.conftest import add_user, browser, pair_runner, run, user

ADMIN, USER = "asha@example.com", "ravi@example.com"


def ravi_task(app) -> int:
    from app.models import Task
    with app.state.Session() as db:
        return db.scalar(select(Task.id).where(Task.owner_id == user(app, USER).id))


def test_only_admins_open_admin_pages_and_change_access(app):
    r = browser(app, USER)
    assert r.get("/admin").status_code == 403
    assert r.get(f"/admin/users/{user(app, USER).id}").status_code == 403
    assert r.post("/admin/users", data={"email": "x@y.co", "name": "X", "password": "longenough"}).status_code == 403
    # a normal user can no longer widen their own access from Settings
    assert r.post("/settings/tools", data={"tool": "chat.send_message", "level": "auto"}).status_code == 403
    assert r.post("/settings/accounts", data={"name": "Umbrella"}).status_code == 403
    page = r.get("/settings").text
    assert "Set by your admin" in page and 'action="/settings/tools"' not in page
    assert "Admin</a>" not in r.get("/").text

    a = browser(app, ADMIN)
    assert a.get("/admin").status_code == 200 and "Admin</a>" in a.get("/").text


def test_admin_adds_user_who_can_then_sign_in(app):
    a = browser(app, ADMIN)
    resp = a.post("/admin/users", data={"email": " New@Exotel.example ", "name": "Neha", "password": "s3cret-pass"},
                  follow_redirects=False)
    assert resp.status_code == 303
    new = user(app, "new@exotel.example")
    assert new and not new.is_admin and new.active
    c = TestClient(app)
    assert c.post("/login", data={"email": "new@exotel.example", "password": "s3cret-pass"},
                  follow_redirects=False).status_code == 303


@pytest.mark.parametrize("data, msg", [
    ({"email": "bad", "name": "X", "password": "longenough"}, "valid email"),
    ({"email": "x@y.co", "name": " ", "password": "longenough"}, "name"),
    ({"email": "x@y.co", "name": "X", "password": "short"}, "at least"),
    ({"email": "RAVI@example.com", "name": "X", "password": "longenough"}, "already exists"),
])
def test_bad_new_user_is_refused_with_a_message(app, data, msg):
    a = browser(app, ADMIN)
    resp = a.post("/admin/users", data=data, follow_redirects=True)
    assert resp.status_code == 200 and msg in resp.text


def test_at_most_ten_active_users(app):
    for i in range(admin.MAX_USERS - 2):
        add_user(app, f"u{i}@x.co", f"U{i}", [])
    a = browser(app, ADMIN)  # 10 active now
    resp = a.post("/admin/users", data={"email": "six@x.co", "name": "Six", "password": "longenough"})
    assert f"at most {admin.MAX_USERS}" in resp.text and user(app, "six@x.co") is None
    # turning one off frees a seat; turning them back on is refused while full
    off = user(app, "u0@x.co")
    a.post(f"/admin/users/{off.id}/active", data={"flag": "0"})
    a.post("/admin/users", data={"email": "six@x.co", "name": "Six", "password": "longenough"})
    assert user(app, "six@x.co")
    resp = a.post(f"/admin/users/{off.id}/active", data={"flag": "1"})
    assert f"at most {admin.MAX_USERS}" in resp.text and not user(app, "u0@x.co").active


def test_turned_off_user_is_signed_out_and_their_runner_refused(app):
    client = pair_runner(app, USER)
    r = browser(app, USER)
    assert r.get("/").status_code == 200
    a = browser(app, ADMIN)
    a.post(f"/admin/users/{user(app, USER).id}/active", data={"flag": "0"})

    assert r.get("/", follow_redirects=False).status_code == 303  # session gone
    assert TestClient(app).post("/login", data={"email": USER, "password": "pw"}).text.count("Wrong") == 1
    with pytest.raises(Exception):
        run(client.claim())  # runner token refused (401)


def test_admin_cannot_lock_themselves_out(app):
    a = browser(app, ADMIN)
    me = user(app, ADMIN)
    assert "own admin" in a.post(f"/admin/users/{me.id}/admin", data={"flag": "0"}).text
    assert "own account" in a.post(f"/admin/users/{me.id}/active", data={"flag": "0"}).text
    me = user(app, ADMIN)
    assert me.is_admin and me.active


def test_admin_sets_accounts_and_tool_access_for_a_user(app):
    a = browser(app, ADMIN)
    ravi = user(app, USER)
    a.post(f"/admin/users/{ravi.id}/accounts", data={"name": "Umbrella"})
    a.post(f"/admin/users/{ravi.id}/tools", data={"tool": "jira.add_comment", "level": "draft"})
    with app.state.Session() as db:
        accts = {x.name: x.id for x in db.scalars(select(Account).where(Account.user_id == ravi.id))}
        assert db.get(ToolDefault, (ravi.id, "jira.add_comment")).level == "draft"
    assert set(accts) == {"Initech", "Umbrella"}

    a.post(f"/admin/users/{ravi.id}/accounts/{accts['Initech']}/remove")
    r = browser(app, USER)
    task_id = ravi_task(app)
    assert r.post(f"/tasks/{task_id}/run", data={"in_account": "Initech"}).status_code == 403
    # an account id belonging to someone else can't be removed through this user's page
    with app.state.Session() as db:
        asha_acct = db.scalar(select(Account).where(Account.user_id == user(app, ADMIN).id)).id
    assert a.post(f"/admin/users/{ravi.id}/accounts/{asha_acct}/remove").status_code == 404
    assert a.post(f"/admin/users/{ravi.id}/tools", data={"tool": "nope", "level": "auto"}).status_code == 200
    assert a.post(f"/admin/users/{ravi.id}/tools", data={"tool": "update_summary", "level": "auto"}).status_code == 200
    with app.state.Session() as db:
        assert db.get(ToolDefault, (ravi.id, "nope")) is None


def test_reset_password_signs_user_out(app):
    r = browser(app, USER)
    a = browser(app, ADMIN)
    a.post(f"/admin/users/{user(app, USER).id}/password", data={"password": "brand-new-pw"})
    assert r.get("/", follow_redirects=False).status_code == 303
    assert TestClient(app).post("/login", data={"email": USER, "password": "brand-new-pw"},
                                follow_redirects=False).status_code == 303


def test_admin_revokes_a_users_runner(app):
    client = pair_runner(app, USER)
    with app.state.Session() as db:
        rid = db.scalar(select(Runner).where(Runner.user_id == user(app, USER).id)).id
    browser(app, ADMIN).post(f"/admin/users/{user(app, USER).id}/runners/{rid}/revoke")
    with pytest.raises(Exception):
        run(client.claim())


def test_admin_still_cannot_see_other_users_runs_or_tasks(app):
    r = browser(app, USER)
    task_id = ravi_task(app)
    resp = r.post(f"/tasks/{task_id}/run", data={"in_account": "Initech"}, follow_redirects=False)
    run_id = resp.headers["location"].rsplit("/", 1)[1]
    a = browser(app, ADMIN)
    assert a.get(f"/runs/{run_id}").status_code == 404
    assert a.get(f"/tasks/{task_id}/edit").status_code == 404
    assert "Initech" not in a.get("/").text


def test_cli_creates_and_promotes_admin(app, db_url, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", db_url)
    pw = iter(["cli-password-1", "cli-password-1"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(pw))
    admin.main(["create", "--email", "boss@x.co", "--name", "Boss"])
    assert user(app, "boss@x.co").is_admin
    admin.main(["promote", "--email", USER])
    assert user(app, USER).is_admin
    with pytest.raises(SystemExit):
        admin.main(["promote", "--email", "nobody@x.co"])
