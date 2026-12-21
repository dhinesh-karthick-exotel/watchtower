"""Endpoints the runner calls. Every call except /pair needs the runner's Bearer token,
and a runner can only touch runs of its own user that are pinned to it."""
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from sqlalchemy.orm import Session

from app import notify as N, services as S, triggers as T
from app.models import Runner, Trigger, User
from shared import protocol as P

router = APIRouter(prefix="/runner/v1")


def get_db(request: Request):
    db = request.app.state.Session()
    try:
        yield db
    finally:
        db.close()


def get_runner(authorization: str = Header(""), db: Session = Depends(get_db)) -> Runner:
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing runner token")
    return S.runner_from_token(db, authorization.removeprefix("Bearer "))


@router.post("/pair", response_model=P.PairOut)
def pair(body: P.PairIn, db: Session = Depends(get_db)):
    return S.pair(db, body.code, body.runner_name)


@router.post("/heartbeat")
def heartbeat(body: P.HeartbeatIn, runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    S.heartbeat(db, runner, body)
    return {"ok": True}


@router.post("/claim", response_model=P.ClaimOut | None)
def claim(response: Response, runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    bundle = S.claim(db, runner)
    if bundle is None:
        response.status_code = 204
    return bundle


@router.post("/runs/{run_id}/steps")
def step(run_id: int, body: P.StepIn, runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    S.add_step(db, S.runner_run(db, runner, run_id), body)
    return {"ok": True}


@router.post("/runs/{run_id}/actions", response_model=P.ActionOut)
def action(run_id: int, body: P.ActionIn, runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    a = S.create_action(db, S.runner_run(db, runner, run_id), body)
    return P.ActionOut(action_id=a.id, status=a.status)


@router.get("/actions/{action_id}", response_model=P.ActionDetail)
def action_get(action_id: int, runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    return S.get_action(db, runner, action_id)


@router.post("/catalog")
def catalog(body: P.CatalogIn, runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    S.save_catalog(db, runner, body)
    return {"ok": True}


@router.post("/runs/{run_id}/knowledge/search", response_model=list[P.KnowledgeHit])
def knowledge_search(run_id: int, body: P.KnowledgeQuery, runner: Runner = Depends(get_runner),
                     db: Session = Depends(get_db)):
    return S.knowledge_for_run(db, runner, run_id, body.query)


@router.post("/actions/{action_id}/start", response_model=P.ActionDetail)
def action_start(action_id: int, runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    return S.start_action(db, runner, action_id)


@router.post("/actions/{action_id}/finish")
def action_finish(action_id: int, body: P.ActionFinishIn, runner: Runner = Depends(get_runner),
                  db: Session = Depends(get_db)):
    S.finish_action(db, runner, action_id, body)
    return {"ok": True}


@router.post("/runs/{run_id}/wait")
def wait(run_id: int, body: P.WaitIn, runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    S.register_wait(db, S.runner_run(db, runner, run_id), body)
    return {"ok": True}


@router.get("/waits", response_model=list[P.WaitOut])
def waits(runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    return S.list_waits(db, runner)


@router.post("/runs/{run_id}/reminded")
def reminded(run_id: int, body: dict, runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    S.mark_reminded(db, S.runner_run(db, runner, run_id), body["deadline_iso"])
    return {"ok": True}


@router.post("/runs/{run_id}/reply")
def reply(run_id: int, body: P.ReplyIn, runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    S.post_reply(db, S.runner_run(db, runner, run_id), body)
    return {"ok": True}


@router.get("/runs/{run_id}/control", response_model=P.ControlOut)
def control(run_id: int, runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    return S.control(db, S.runner_run(db, runner, run_id))


@router.post("/runs/{run_id}/report")
def report(run_id: int, body: P.ReportIn, runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    S.report(db, S.runner_run(db, runner, run_id), body)
    return {"ok": True}


@router.post("/runs/{run_id}/wait-checked")
def wait_checked(run_id: int, runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    S.wait_checked(db, S.runner_run(db, runner, run_id))
    return {"ok": True}


@router.get("/event-watches", response_model=list[P.EventWatchOut])
def event_watches(runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    accounts = S.user_accounts(db, runner.user_id)
    return [P.EventWatchOut(**w, accounts=accounts) for w in T.due_watches(db, runner.user_id)]


@router.post("/event-watches/{key}/found")
def events_found(key: str, body: P.EventsFoundIn, runner: Runner = Depends(get_runner),
                 db: Session = Depends(get_db)):
    return {"started": T.events_found(db, runner.user_id, key, body.items, body.error)}


@router.get("/email-triggers", response_model=list[P.EmailTriggerOut])
def email_triggers(runner: Runner = Depends(get_runner), db: Session = Depends(get_db)):
    return [P.EmailTriggerOut(id=t.id, query=T.gmail_query(t.config), baseline=not t.baseline_done)
            for t in T.due_email_triggers(db, runner.user_id)]


@router.post("/email-triggers/{trigger_id}/found")
def emails_found(trigger_id: int, body: P.EmailsFoundIn, runner: Runner = Depends(get_runner),
                 db: Session = Depends(get_db)):
    t = db.get(Trigger, trigger_id)
    if not t or t.owner_id != runner.user_id or t.kind != "email":
        raise HTTPException(404)
    return {"started": T.emails_found(db, t, body.emails, body.error)}


@router.post("/notifications/take", response_model=P.TakeNotificationsOut)
def take_notifications(body: P.TakeNotificationsIn, request: Request, runner: Runner = Depends(get_runner),
                       db: Session = Depends(get_db)):
    from app.ui import base_url
    user = db.get(User, runner.user_id)
    items = [P.NotificationOut(id=n.id, title=n.title, body=n.body, url=base_url(request) + n.link if n.link else "")
             for n in N.take(db, user, body.channel)]
    return P.TakeNotificationsOut(items=items, chat_space=user.notify_chat_space if body.channel == "chat" else "")
