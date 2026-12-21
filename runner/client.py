"""The runner's only connection to the app: outbound HTTPS calls. No ports open on the laptop."""
import httpx

from shared import protocol as P


class AppClient:
    def __init__(self, base_url: str, token: str = "", transport: httpx.AsyncBaseTransport | None = None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.http = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=30, transport=transport)

    async def _post(self, path: str, body=None):
        r = await self.http.post(path, json=body.model_dump() if hasattr(body, "model_dump") else body)
        r.raise_for_status()
        return r

    async def pair(self, code: str, runner_name: str) -> P.PairOut:
        return P.PairOut(**(await self._post("/runner/v1/pair", P.PairIn(code=code, runner_name=runner_name))).json())

    async def heartbeat(self, current_run_id: int | None, tool_status: dict):
        await self._post("/runner/v1/heartbeat", P.HeartbeatIn(current_run_id=current_run_id, tool_status=tool_status))

    async def claim(self) -> P.ClaimOut | None:
        r = await self._post("/runner/v1/claim")
        return None if r.status_code == 204 or not r.content or r.json() is None else P.ClaimOut(**r.json())

    async def step(self, run_id: int, step: P.StepIn):
        await self._post(f"/runner/v1/runs/{run_id}/steps", step)

    async def action(self, run_id: int, a: P.ActionIn) -> P.ActionOut:
        return P.ActionOut(**(await self._post(f"/runner/v1/runs/{run_id}/actions", a)).json())

    async def start_action(self, action_id: int) -> P.ActionDetail | None:
        r = await self.http.post(f"/runner/v1/actions/{action_id}/start")
        if r.status_code == 409:
            return None  # not approved any more, or already executed: never run it twice
        r.raise_for_status()
        return P.ActionDetail(**r.json())

    async def get_action(self, action_id: int) -> P.ActionDetail:
        r = await self.http.get(f"/runner/v1/actions/{action_id}")
        r.raise_for_status()
        return P.ActionDetail(**r.json())

    async def catalog(self, cat: P.CatalogIn):
        await self._post("/runner/v1/catalog", cat)

    async def knowledge_search(self, run_id: int, query: str) -> list[P.KnowledgeHit]:
        r = await self._post(f"/runner/v1/runs/{run_id}/knowledge/search", P.KnowledgeQuery(query=query))
        return [P.KnowledgeHit(**h) for h in r.json()]

    async def finish_action(self, action_id: int, ok: bool, result):
        r = await self.http.post(f"/runner/v1/actions/{action_id}/finish",
                                 json=P.ActionFinishIn(ok=ok, result=result).model_dump())
        if r.status_code != 409:
            r.raise_for_status()

    async def wait(self, run_id: int, w: P.WaitIn):
        await self._post(f"/runner/v1/runs/{run_id}/wait", w)

    async def waits(self) -> list[P.WaitOut]:
        r = await self.http.get("/runner/v1/waits")
        r.raise_for_status()
        return [P.WaitOut(**w) for w in r.json()]

    async def reminded(self, run_id: int, deadline_iso: str):
        await self._post(f"/runner/v1/runs/{run_id}/reminded", {"deadline_iso": deadline_iso})

    async def reply(self, run_id: int, r: P.ReplyIn):
        await self._post(f"/runner/v1/runs/{run_id}/reply", r)

    async def wait_checked(self, run_id: int):
        await self._post(f"/runner/v1/runs/{run_id}/wait-checked")

    async def event_watches(self) -> list[P.EventWatchOut]:
        r = await self.http.get("/runner/v1/event-watches")
        if r.status_code == 404:  # an older app
            return []
        r.raise_for_status()
        return [P.EventWatchOut(**x) for x in r.json()]

    async def events_found(self, key: str, found: P.EventsFoundIn):
        await self._post(f"/runner/v1/event-watches/{key}/found", found)

    async def email_triggers(self) -> list[P.EmailTriggerOut]:
        r = await self.http.get("/runner/v1/email-triggers")
        r.raise_for_status()
        return [P.EmailTriggerOut(**t) for t in r.json()]

    async def emails_found(self, trigger_id: int, found: P.EmailsFoundIn):
        await self._post(f"/runner/v1/email-triggers/{trigger_id}/found", found)

    async def take_notifications(self, channel: str) -> P.TakeNotificationsOut:
        r = await self._post("/runner/v1/notifications/take", P.TakeNotificationsIn(channel=channel))
        return P.TakeNotificationsOut(**r.json())

    async def control(self, run_id: int) -> P.ControlOut:
        r = await self.http.get(f"/runner/v1/runs/{run_id}/control")
        r.raise_for_status()
        return P.ControlOut(**r.json())

    async def report(self, run_id: int, rep: P.ReportIn):
        await self._post(f"/runner/v1/runs/{run_id}/report", rep)

    async def close(self):
        await self.http.aclose()
