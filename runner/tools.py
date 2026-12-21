"""How each catalog tool runs on this laptop.

- Our own tools (Salesforce via the sf CLI, internal platform) run here, in code.
- Connector tools (Gmail, Chat, Jira...) run through the user's claude.ai connectors in live mode,
  so they have no code here, only a mock for MOCK_TOOLS=1.
- Engine helpers (wait_for_reply, update_summary, knowledge.search) are handled by the engine.
"""
import asyncio
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from runner.config import data_dir
from shared.catalog import BY_ID, ToolInfo, account_key, match_account


class ToolError(Exception):
    pass


Fn = Callable[[dict], Awaitable[Any]]


@dataclass
class Impl:
    schema: dict  # input schema for tools served by our own MCP server (own tools and mocks)
    mock: Fn | None = None
    real: Fn | None = None  # our own live code; None for connector tools


def obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required if required is not None else list(props),
            "additionalProperties": False}


S, N = {"type": "string"}, {"type": "number"}
ACCOUNT = obj({"account": S})


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def now_iso() -> str:
    return utcnow().isoformat()


# ---------------- sample / mock data ----------------

MOCK_ACCOUNTS = {
    "Acme Corp": {"Name": "Acme Corp", "Type": "Customer - Enterprise", "AnnualRevenue": 120000, "Owner": "Asha",
                  "renewal_date": "2027-03-31"},
    "Globex": {"Name": "Globex", "Type": "Customer - Growth", "AnnualRevenue": 40000, "Owner": "Asha",
               "renewal_date": "2027-01-15"},
    "Initech": {"Name": "Initech", "Type": "Customer - Starter", "AnnualRevenue": 9000, "Owner": "Ravi",
                "renewal_date": "2026-12-31"},
}
MOCK_CONTACTS = {
    "Acme Corp": [{"Name": "Dana Lee", "Title": "Ops lead", "Email": "dana@acme.example"}],
    "Globex": [{"Name": "Sam Ortiz", "Title": "CTO", "Email": "sam@globex.example"}],
    "Initech": [{"Name": "Bill L.", "Title": "Manager", "Email": "bill@initech.example"}],
}
MOCK_CASES = {
    "Acme Corp": [{"Id": "5000000000001AAAAA", "CaseNumber": "00001", "Subject": "Calls dropping in IVR", "Status": "Open", "Priority": "P2",
                   "IsClosed": False, "CreatedDate": "2026-12-10", "Issue_Category__c": "Voice"}],
    "Globex": [],
    "Initech": [{"Id": "5000000000002AAAAA", "CaseNumber": "00002", "Subject": "Outage on SMS route", "Status": "Open", "Priority": "P1",
                 "IsClosed": False, "IsEscalated": True, "CreatedDate": "2026-12-01", "Issue_Category__c": "SMS"}],
}
MOCK_OPPS = {
    "Acme Corp": [{"Id": "006ACME0000000001", "Name": "Acme expansion", "StageName": "Negotiation",
                   "Amount": 30000, "CloseDate": "2026-12-20", "NextStep": "", "LastModifiedDate": "2026-10-01"}],
    "Globex": [{"Id": "006GLBX0000000001", "Name": "Globex renewal", "StageName": "Proposal",
                "Amount": 40000, "CloseDate": "2027-01-15", "NextStep": "Send quote", "LastModifiedDate": "2026-12-01"}],
    "Initech": [],
}
SAMPLE_USAGE = {
    "Acme Corp": {"last_8_weeks_calls": [910, 900, 880, 870, 620, 600, 590, 580], "change_pct": -36},
    "Globex": {"last_8_weeks_calls": [300, 310, 305, 320, 330, 335, 340, 350], "change_pct": 17},
    "Initech": {"last_8_weeks_calls": [50, 48, 45, 40, 38, 30, 25, 20], "change_pct": -60},
}
SAMPLE_CONSUMPTION = {
    "Acme Corp": {"plan_units": 4000, "used_units_this_month": 2400, "invoices_overdue": 0, "days_overdue": 0},
    "Globex": {"plan_units": 1200, "used_units_this_month": 1400, "invoices_overdue": 0, "days_overdue": 0},
    "Initech": {"plan_units": 300, "used_units_this_month": 90, "invoices_overdue": 1, "days_overdue": 45},
}
SAMPLE_HEALTH = {
    "Acme Corp": {"open_tickets": 2, "p1_tickets": 0, "contact_changes_90d": 0, "nps": 42},
    "Globex": {"open_tickets": 0, "p1_tickets": 0, "contact_changes_90d": 0, "nps": 61},
    "Initech": {"open_tickets": 5, "p1_tickets": 1, "contact_changes_90d": 1, "nps": 5},
}


def _store(name: str) -> dict:
    p = data_dir() / name
    return json.loads(p.read_text()) if p.exists() else {}


def _save(name: str, data: dict):
    (data_dir() / name).write_text(json.dumps(data, indent=2))


def mock_post(thread: str, sender: str, text: str):
    """Add a message to a mock Chat/Gmail thread (also used by `python -m runner mock-reply`)."""
    threads = _store("mock_threads.json")
    threads.setdefault(thread, []).append({"from": sender, "text": text, "at": now_iso()})
    _save("mock_threads.json", threads)


def mock_read_thread(thread: str, since_iso: str, me: str = "me") -> list[dict]:
    """Replies from others after my last message (so a quick reply sent before the wait started counts)."""
    msgs = _store("mock_threads.json").get(thread, [])
    start = min([since_iso] + [m["at"] for m in msgs if m["from"] == me][-1:])
    return [m for m in msgs if m["at"] > start and m["from"] != me]


def _outbox(kind: str, item: dict) -> dict:
    box = _store("mock_outbox.json")
    box.setdefault(kind, []).append({**item, "at": now_iso()})
    _save("mock_outbox.json", box)
    return {"ok": True, "count": len(box[kind])}


async def m_chat_send(a):
    thread = a.get("thread") or f"chat-{a['to'].split('@')[0]}-{utcnow().strftime('%H%M%S')}"
    mock_post(thread, "me", a["text"])
    return {"sent": True, "thread": thread}


async def m_thread(a):
    return _store("mock_threads.json").get(a["thread"], [])


async def m_gmail_search(a):
    return [{"thread": t, "last": m[-1]} for t, m in _store("mock_threads.json").items()
            if a["query"].lower() in json.dumps(m).lower()][:10]


async def m_outbox(kind, a):
    return _outbox(kind, a)


async def m_jira_search(a):
    return [{"key": "SUP-101", "summary": "Acme Corp: webhook delivery delays", "status": "In Progress"}]


PLATFORM_NOT_CONNECTED = ("Platform data is not connected yet. Only sample data exists, for Acme Corp, Globex and "
                          "Initech. Say that platform data is unavailable; do not guess numbers.")


async def sample(table: dict, a: dict):
    return table.get(a["account"], {"note": PLATFORM_NOT_CONNECTED})


async def mock_list(table: dict, a: dict):
    return table.get(a["account"], [])


# ---------------- Salesforce over the sf CLI (live) ----------------

SF_ID = re.compile(r"^[a-zA-Z0-9]{15,18}$")
SF_UPDATE_FIELDS = {"StageName", "CloseDate", "Amount", "NextStep"}


def soql_str(s: str) -> str:
    return "'" + str(s).replace("\\", "\\\\").replace("'", "\\'") + "'"


async def run_sf(*args: str) -> dict:
    org = os.environ.get("SF_TARGET_ORG")
    cmd = ["sf", *args, "--json"] + (["--target-org", org] if org else [])
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, _ = await asyncio.wait_for(p.communicate(), 60)
    try:
        data = json.loads(out or b"{}")
    except json.JSONDecodeError:
        data = {}
    if p.returncode != 0 or data.get("status", 0) != 0:
        raise ToolError(f"Salesforce error: {data.get('message') or data.get('name') or 'sf failed'}")
    return data.get("result", {})


async def sf_query(soql: str) -> list[dict]:
    recs = (await run_sf("data", "query", "--query", soql)).get("records", [])
    return [{k: v for k, v in r.items() if k != "attributes"} for r in recs]


# Each customer is one "Customer Account" in Salesforce (often named with a ©). Group accounts sit above it;
# PF and tenant accounts (one per platform tenant) sit below it. Tools always work on the Customer Account.
CUSTOMER_TYPE = os.environ.get("SF_CUSTOMER_RECORD_TYPE", "Customer Account")
_customer_ids: dict[str, dict] = {}


def _like(text: str) -> str:
    """Start of a quoted LIKE pattern (no closing quote); the person's % are dropped."""
    return soql_str(text.replace("%", " ").strip().replace(" ", "%"))[:-1]


async def find_customer(name: str) -> dict:
    """The one Customer Account a person means by `name`: exact (ignoring ©, * and case), then via a related
    group/PF/tenant account of that name, then a unique partial match. Several candidates is an error that
    names them; we never guess."""
    key = account_key(name)
    if key in _customer_ids:
        return _customer_ids[key]
    base = key
    ct = soql_str(CUSTOMER_TYPE)
    rows = await sf_query(f"SELECT Id, Name FROM Account WHERE RecordType.Name = {ct} AND Name LIKE {_like(base)}%' LIMIT 50")
    found = {r["Id"]: r for r in rows if account_key(r["Name"]) == key}
    if not found:  # a group, PF or tenant account of that name: walk up, or down from a group
        near = await sf_query(
            "SELECT Id, RecordType.Name, Parent.Id, Parent.Name, Parent.RecordType.Name, Parent.Parent.Id, "
            f"Parent.Parent.Name, Parent.Parent.RecordType.Name FROM Account WHERE Name = {soql_str(name.strip())} LIMIT 20")
        for r in near:
            for p in (r.get("Parent"), (r.get("Parent") or {}).get("Parent")):
                if p and (p.get("RecordType") or {}).get("Name") == CUSTOMER_TYPE:
                    found[p["Id"]] = {"Id": p["Id"], "Name": p["Name"]}
        ids = [r["Id"] for r in near if not found]
        if ids:
            kids = await sf_query(f"SELECT Id, Name FROM Account WHERE RecordType.Name = {ct} AND ParentId IN "
                                  f"({', '.join(soql_str(i) for i in ids)}) LIMIT 20")
            found.update({k["Id"]: k for k in kids})
    if not found:
        rows = await sf_query(f"SELECT Id, Name FROM Account WHERE RecordType.Name = {ct} "
                              f"AND Name LIKE '%{_like(base)[1:]}%' LIMIT 10")
        found = {r["Id"]: r for r in rows}
    if len(found) != 1:
        names = ", ".join(sorted(r["Name"] for r in found.values()))
        raise ToolError(f"Several Salesforce customer accounts match '{name}': {names}. Ask the user which one."
                        if found else f"No Salesforce customer account matches '{name}'.")
    _customer_ids[key] = next(iter(found.values()))
    return _customer_ids[key]


# Extra Account fields to read (custom ones in our org); set SF_ACCOUNT_FIELDS to change. Empty ones are dropped.
ACCOUNT_FIELDS = os.environ.get("SF_ACCOUNT_FIELDS", "Account_Status__c, Customer_Health__c, Account_Health_Score__c, "
                                "Annual_Revenue__c, Revenue_Growth__c, Last_Revenue_Date__c, Opportunity_Status__c, "
                                "Account_Tier__c, Support_Churn_Risk__c")


async def sf_get_account(a):
    c = await find_customer(a["account"])
    extra = ", ".join(f.strip() for f in ACCOUNT_FIELDS.split(",") if re.fullmatch(r"\s*\w+\s*", f))
    rows = await sf_query("SELECT Id, Name, Type, Industry, AnnualRevenue, Owner.Name, " + (extra + ", " if extra else "") +
                          "(SELECT Id FROM ChildAccounts LIMIT 200) FROM Account "
                          f"WHERE Id = {soql_str(c['Id'])}")
    row = rows[0]
    row["SubAccounts"] = len((row.pop("ChildAccounts", None) or {}).get("records", []))
    return {k: v for k, v in row.items() if v not in (None, "")}


CASE_FIELDS = ("CaseNumber, Subject, Status, Priority, Type, IsClosed, IsEscalated, CreatedDate, ClosedDate, "
               "Issue_Category__c, Issue_Sub_category__c, Is_Repeated_Issue__c, SLA_Breached__c")


def summarize_cases(rows: list[dict], days: int) -> dict:
    """Short, countable summary so the model reasons over facts, not 300 raw rows."""
    from collections import Counter
    flag = lambda r, f: str(r.get(f)).lower() in ("true", "yes", "1")
    open_ = [r for r in rows if not r.get("IsClosed")]
    pick = lambda r: {k: r.get(k) for k in ("CaseNumber", "Subject", "Status", "Priority", "CreatedDate",
                                            "Issue_Category__c") if r.get(k) not in (None, "")}
    return {"days": days, "total": len(rows), "open": len(open_),
            "by_priority": dict(Counter(r.get("Priority") or "None" for r in rows).most_common()),
            "by_status": dict(Counter(r.get("Status") or "None" for r in rows).most_common()),
            "by_category": dict(Counter(r.get("Issue_Category__c") or "None" for r in rows).most_common(8)),
            "escalated": sum(flag(r, "IsEscalated") for r in rows),
            "repeated_issue": sum(flag(r, "Is_Repeated_Issue__c") for r in rows),
            "sla_breached": sum(flag(r, "SLA_Breached__c") for r in rows),
            "open_cases": [pick(r) for r in open_[:15]],
            "recent": [pick(r) for r in rows[:15]],
            "truncated": len(rows) >= 500}


async def sf_list_cases(a):
    c = await find_customer(a["account"])
    days = max(1, min(int(a.get("days") or 90), 365))
    i = soql_str(c["Id"])
    try:
        rows = await sf_query(f"SELECT {CASE_FIELDS} FROM Case WHERE (AccountId = {i} OR Account.ParentId = {i} "
                              f"OR Account.Parent.ParentId = {i}) AND CreatedDate = LAST_N_DAYS:{days} "
                              "ORDER BY CreatedDate DESC LIMIT 500")
    except ToolError:  # an org without our custom case fields
        rows = await sf_query(f"SELECT CaseNumber, Subject, Status, Priority, IsClosed, IsEscalated, CreatedDate "
                              f"FROM Case WHERE (AccountId = {i} OR Account.ParentId = {i} OR "
                              f"Account.Parent.ParentId = {i}) AND CreatedDate = LAST_N_DAYS:{days} "
                              "ORDER BY CreatedDate DESC LIMIT 500")
    return {"account": c["Name"], **summarize_cases(rows, days)}


async def sf_list_opps(a):
    c = await find_customer(a["account"])
    return await sf_query("SELECT Id, Name, StageName, Amount, CloseDate, NextStep, LastModifiedDate FROM Opportunity "
                          f"WHERE AccountId = {soql_str(c['Id'])} AND IsClosed = false "
                          "ORDER BY CloseDate LIMIT 50")


async def sf_list_contacts(a):
    c = await find_customer(a["account"])
    return await sf_query("SELECT Name, Title, Email FROM Contact "
                          f"WHERE AccountId = {soql_str(c['Id'])} LIMIT 50")


def check_opp_update(a: dict):
    if not SF_ID.match(str(a.get("opportunity_id", ""))):
        raise ToolError("opportunity_id is not a Salesforce id")
    fields = a.get("fields") or {}
    if not fields or set(fields) - SF_UPDATE_FIELDS:
        raise ToolError(f"Only these fields can be updated: {', '.join(sorted(SF_UPDATE_FIELDS))}")
    for v in fields.values():
        if "'" in str(v) or "\\" in str(v):
            raise ToolError("Values cannot contain quotes or backslashes")


async def sf_update_opp(a):
    check_opp_update(a)
    c = await find_customer(a["account"])
    owned = await sf_query(f"SELECT Id FROM Opportunity WHERE Id = {soql_str(a['opportunity_id'])} "
                           f"AND AccountId = {soql_str(c['Id'])}")
    if not owned:
        raise ToolError("That opportunity does not belong to this account")
    values = " ".join(f"{k}='{v}'" for k, v in a["fields"].items())
    await run_sf("data", "update", "record", "--sobject", "Opportunity", "--record-id", a["opportunity_id"],
                 "--values", values)
    return {"updated": a["opportunity_id"], "fields": a["fields"]}


# ---------- case and activity tools ----------
CASE_UPDATE_FIELDS = {"Status", "Priority"}
ACTIVITY_TYPES = {"Call", "Meeting", "Email", "Other"}


def sf_text(v, limit: int = 4000) -> str:
    """Free text for `sf data ... --values`: single-quoted, so its own quotes and backslashes are swapped out."""
    return "'" + str(v)[:limit].replace("\\", "/").replace("'", "\u2019") + "'"


def check_case_id(a: dict) -> str:
    cid = str(a.get("case_id", ""))
    if not SF_ID.match(cid):
        raise ToolError("case_id is not a Salesforce id")
    return cid


async def own_case(a: dict) -> tuple[dict, str]:
    """The case must belong to this customer account or one of its sub-accounts."""
    cid = check_case_id(a)
    c = await find_customer(a["account"])
    ids = ", ".join(soql_str(i) for i in await account_ids(c))
    if not await sf_query(f"SELECT Id FROM Case WHERE Id = {soql_str(cid)} AND AccountId IN ({ids})"):
        raise ToolError("That case does not belong to this account")
    return c, cid


async def sf_get_case(a):
    _, cid = await own_case(a)
    rows = await sf_query(f"SELECT Id, CaseNumber, Subject, Status, Priority, Description, CreatedDate, ClosedDate, "
                          f"Account.Name, Owner.Name, (SELECT CommentBody, CreatedDate, CreatedBy.Name "
                          f"FROM CaseComments ORDER BY CreatedDate DESC LIMIT 20) FROM Case WHERE Id = {soql_str(cid)}")
    return _clean(rows[0]) if rows else {}


async def sf_update_case(a):
    fields = a.get("fields") or {}
    if not fields or set(fields) - CASE_UPDATE_FIELDS:
        raise ToolError(f"Only these fields can be updated: {', '.join(sorted(CASE_UPDATE_FIELDS))}")
    _, cid = await own_case(a)
    await run_sf("data", "update", "record", "--sobject", "Case", "--record-id", cid,
                 "--values", " ".join(f"{k}={sf_text(v, 80)}" for k, v in fields.items()))
    return {"updated": cid, "fields": fields}


async def sf_add_case_comment(a):
    if not str(a.get("comment") or "").strip():
        raise ToolError("Write the comment")
    _, cid = await own_case(a)
    r = await run_sf("data", "create", "record", "--sobject", "CaseComment",
                     "--values", f"ParentId={cid} CommentBody={sf_text(a['comment'])}")
    return {"case": cid, "comment_id": r.get("id")}


def check_activity(a: dict):
    if not str(a.get("subject") or "").strip():
        raise ToolError("Give the activity a subject")
    if a.get("type", "Other") not in ACTIVITY_TYPES:
        raise ToolError(f"type must be one of {', '.join(sorted(ACTIVITY_TYPES))}")
    if a.get("date") and not re.match(r"^\d{4}-\d{2}-\d{2}$", str(a["date"])):
        raise ToolError("date must be YYYY-MM-DD")


async def sf_log_activity(a):
    check_activity(a)
    c = await find_customer(a["account"])
    values = (f"WhatId={c['Id']} Subject={sf_text(a['subject'], 250)} Description={sf_text(a.get('description', ''))} "
              f"Status='Completed' TaskSubtype='Task' Type={sf_text(a.get('type', 'Other'), 40)}"
              + (f" ActivityDate={a['date']}" if a.get("date") else ""))
    r = await run_sf("data", "create", "record", "--sobject", "Task", "--values", values)
    return {"logged": r.get("id"), "account": c["Name"]}


def _mock_case(a: dict) -> dict:
    cid = check_case_id(a)
    case = next((x for x in MOCK_CASES.get(a["account"], []) if x.get("Id") == cid), None)
    if not case:
        raise ToolError("That case does not belong to this account")
    return case


async def m_sf_get_case(a):
    return {**_mock_case(a), "CaseComments": []}


async def m_sf_update_case(a):
    if not a.get("fields") or set(a["fields"]) - CASE_UPDATE_FIELDS:
        raise ToolError(f"Only these fields can be updated: {', '.join(sorted(CASE_UPDATE_FIELDS))}")
    _mock_case(a)
    return _outbox("sf_case_updates", a)


async def m_sf_add_case_comment(a):
    _mock_case(a)
    return _outbox("sf_case_comments", a)


async def m_sf_log_activity(a):
    check_activity(a)
    return _outbox("sf_activities", a)


async def sf_events(source: str, filter_text: str, accounts: list[str]) -> list[dict]:
    """New cases / opportunity stage changes in the last 2 days on the person's own customer accounts."""
    flt = (filter_text or "").strip()
    out = []
    for name in accounts[:50]:
        try:
            c = await find_customer(name)
        except ToolError:
            continue
        ids = ", ".join(soql_str(i) for i in await account_ids(c))
        if source == "sf.case":
            rows = await sf_query(
                f"SELECT Id, CaseNumber, Subject, Priority, Status, Description, CreatedDate FROM Case WHERE "
                f"AccountId IN ({ids}) AND CreatedDate = LAST_N_DAYS:2"
                + (f" AND Priority = {soql_str(flt)}" if flt else "") + " ORDER BY CreatedDate DESC LIMIT 20")
            out += [{"id": r["Id"], "title": f"Case {r.get('CaseNumber')}: {r.get('Subject')}",
                     "text": f"Priority {r.get('Priority')}, {r.get('Status')}. {(r.get('Description') or '')[:1500]}",
                     "at": r.get("CreatedDate"), "account": name, "case_id": r["Id"]} for r in rows]
        elif source == "sf.opportunity":
            rows = await sf_query(
                f"SELECT Id, OpportunityId, Opportunity.Name, OldValue, NewValue, CreatedDate FROM "
                f"OpportunityFieldHistory WHERE Field = 'StageName' AND Opportunity.AccountId IN ({ids}) AND "
                f"CreatedDate = LAST_N_DAYS:2 ORDER BY CreatedDate DESC LIMIT 20")
            out += [{"id": r["Id"], "title": f"{(r.get('Opportunity') or {}).get('Name')}: {r.get('OldValue')} → "
                                              f"{r.get('NewValue')}",
                     "text": f"Stage changed from {r.get('OldValue')} to {r.get('NewValue')}", "at": r.get("CreatedDate"),
                     "account": name, "opportunity_id": r.get("OpportunityId")}
                    for r in rows if not flt or str(r.get("NewValue", "")).lower() == flt.lower()]
        else:
            raise ToolError(f"Unknown Salesforce event {source}")
    return out


async def m_sf_cases(a):
    return {"account": a["account"], **summarize_cases(MOCK_CASES.get(a["account"], []), int(a.get("days") or 90))}


# ---------- sf.query: the model's own SOQL, always locked to one customer ----------
IDENT = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
REF = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)?$")
_account_ids: dict[str, list[str]] = {}
_lookup_ok: dict[tuple[str, str], bool] = {}


def check_clause(name: str, text: str, allow_quotes: bool) -> str:
    """A piece of SOQL we put inside our own query. Parentheses must stay balanced (outside quotes), so it
    can never close our brackets and slip out of the account lock."""
    text = (text or "").strip()
    if ";" in text or "--" in text or "/*" in text:
        raise ToolError(f"{name} cannot contain ; or comments")
    depth, quoted, i = 0, False, 0
    while i < len(text):
        ch = text[i]
        if quoted:
            if ch == "\\":
                i += 1
            elif ch == "'":
                quoted = False
        elif ch == "'":
            if not allow_quotes:
                raise ToolError(f"{name} cannot contain quotes")
            quoted = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise ToolError(f"{name} has a ) without a matching (")
        i += 1
    if quoted or depth:
        raise ToolError(f"{name} has unbalanced quotes or brackets")
    return text


async def account_ids(customer: dict) -> list[str]:
    """The customer account and the accounts under it (PF and tenant accounts, two levels)."""
    if customer["Id"] not in _account_ids:
        i = soql_str(customer["Id"])
        rows = await sf_query(f"SELECT Id FROM Account WHERE Id = {i} OR ParentId = {i} OR Parent.ParentId = {i} "
                              "LIMIT 2000")
        _account_ids[customer["Id"]] = sorted({customer["Id"], *(r["Id"] for r in rows)})
    return _account_ids[customer["Id"]]


async def points_to_account(obj: str, field: str) -> bool:
    """Only a lookup to Account can be used as the lock; otherwise the lock would mean nothing."""
    key = (obj, field)
    if key not in _lookup_ok:
        d = await run_sf("sobject", "describe", "--sobject", obj)
        f = next((x for x in d.get("fields", []) if x.get("name", "").lower() == field.lower()), None)
        _lookup_ok[key] = bool(f and "Account" in (f.get("referenceTo") or []))
    return _lookup_ok[key]


def _clean(rec):
    if isinstance(rec, dict):
        return {k: _clean(v) for k, v in rec.items() if k != "attributes"}
    if isinstance(rec, list):
        return [_clean(x) for x in rec]
    return rec


async def build_query(a: dict, customer: dict) -> str:
    obj = str(a.get("object") or "")
    if not IDENT.match(obj):
        raise ToolError("object must be a Salesforce object name, like Case or Opportunity")
    fields = check_clause("fields", a.get("fields") or "Id", allow_quotes=False)
    if re.search(r"\bselect\b", fields, re.I) and obj != "Account":
        raise ToolError("Sub-queries in fields are only allowed on Account")
    where = check_clause("where", a.get("where") or "", allow_quotes=True)
    group_by = check_clause("group_by", a.get("group_by") or "", allow_quotes=False)
    order_by = check_clause("order_by", a.get("order_by") or "", allow_quotes=False)
    for name, v in (("group_by", group_by), ("order_by", order_by)):
        if re.search(r"\b(select|from|where|limit)\b", v, re.I):
            raise ToolError(f"{name} can only name fields")
    limit = max(1, min(int(a.get("limit") or 50), 200))
    if obj == "Account":
        lock_field = "Id"
    else:
        lock_field = str(a.get("account_field") or "AccountId")
        if not REF.match(lock_field):
            raise ToolError("account_field must be a field name")
        if lock_field != "AccountId" and not await points_to_account(obj, lock_field):
            raise ToolError(f"{obj}.{lock_field} is not a lookup to Account, so it can't limit the query to this "
                            "account")
    ids = ", ".join(soql_str(i) for i in await account_ids(customer))
    soql = f"SELECT {fields} FROM {obj} WHERE {lock_field} IN ({ids})" + (f" AND ({where})" if where else "")
    if group_by:
        soql += f" GROUP BY {group_by}"
    if order_by:
        soql += f" ORDER BY {order_by}"
    return soql + f" LIMIT {limit}"


async def sf_query_tool(a):
    c = await find_customer(a["account"])
    soql = await build_query(a, c)
    try:
        res = await run_sf("data", "query", "--query", soql)
    except ToolError as e:
        if "AccountId" in str(e) and not a.get("account_field"):
            raise ToolError(f"{e}. This object has no AccountId: pass account_field (its lookup to Account).")
        raise
    rows = _clean(res.get("records", []))
    out = {"account": c["Name"], "total": res.get("totalSize", len(rows)), "records": rows}
    text = json.dumps(out, default=str)
    if len(text) > 40000:  # keep the model's context small; ask it to narrow the query
        keep = max(1, int(len(rows) * 40000 / len(text)))
        out = {**out, "records": rows[:keep], "note": f"Only the first {keep} rows are shown; narrow the fields "
                                                       "or filters, or group and count instead."}
    return out


async def m_sf_query(a):
    """Sample data: Opportunity, Contact and Case for the demo accounts; the lock is the account itself."""
    obj = str(a.get("object") or "")
    table = {"Opportunity": MOCK_OPPS, "Contact": MOCK_CONTACTS, "Case": MOCK_CASES}.get(obj)
    check_clause("where", a.get("where") or "", allow_quotes=True)
    rows = (table or {}).get(a["account"], [])[: max(1, min(int(a.get("limit") or 50), 200))]
    return {"account": a["account"], "total": len(rows), "records": rows,
            **({} if table is not None else {"note": "Sample data only has Opportunity, Contact and Case"})}


async def m_sf_update(a):
    check_opp_update(a)
    if a["opportunity_id"] not in [o["Id"] for o in MOCK_OPPS.get(a["account"], [])]:
        raise ToolError("That opportunity does not belong to this account")
    return _outbox("sf_updates", a)


# Visible, fixed weights: the same inputs always give the same score (no AI involved).
RISK_WEIGHTS = {"usage_drop": 40, "overdue_invoices": 25, "p1_tickets": 20, "contact_changes": 15}


async def risk_score(a: dict):
    acc = a["account"]
    usage, cons, health = SAMPLE_USAGE.get(acc), SAMPLE_CONSUMPTION.get(acc), SAMPLE_HEALTH.get(acc)
    if not (usage and cons and health):
        return {"note": PLATFORM_NOT_CONNECTED}
    drop = max(0, -usage["change_pct"])
    parts = {
        "usage_drop": (min(drop / 50, 1.0), f"usage {usage['change_pct']:+d}% over 8 weeks"),
        "overdue_invoices": (min(cons["days_overdue"] / 60, 1.0) if cons["invoices_overdue"] else 0.0,
                             f"{cons['invoices_overdue']} invoice(s) overdue, {cons['days_overdue']} days"),
        "p1_tickets": (min(health["p1_tickets"], 2) / 2, f"{health['p1_tickets']} open P1 ticket(s)"),
        "contact_changes": (min(health["contact_changes_90d"], 2) / 2,
                            f"{health['contact_changes_90d']} key contact change(s) in 90 days"),
    }
    reasons = [{"signal": k, "weight": RISK_WEIGHTS[k], "points": round(f * RISK_WEIGHTS[k]), "why": why}
               for k, (f, why) in parts.items()]
    score = sum(r["points"] for r in reasons)
    return {"account": acc, "score": score, "level": "high" if score >= 50 else "medium" if score >= 25 else "low",
            "reasons": reasons, "weights": RISK_WEIGHTS}


# ---------------- implementations by catalog id ----------------

EMAIL = obj({"to": S, "subject": S, "body": S})
OPP_UPDATE = obj({"account": S, "opportunity_id": S,
                  "fields": {"type": "object",
                             "description": "Any of StageName, CloseDate (YYYY-MM-DD), Amount, NextStep"}})


def _bind(fn, table):
    async def call(a):
        return await fn(table, a)
    return call


IMPLS: dict[str, Impl] = {
    "sf.get_account": Impl(ACCOUNT, _bind(sample, MOCK_ACCOUNTS), sf_get_account),
    "sf.list_opportunities": Impl(ACCOUNT, _bind(mock_list, MOCK_OPPS), sf_list_opps),
    "sf.list_contacts": Impl(ACCOUNT, _bind(mock_list, MOCK_CONTACTS), sf_list_contacts),
    "sf.list_cases": Impl(obj({"account": S, "days": N}, ["account"]), m_sf_cases, sf_list_cases),
    "sf.query": Impl(obj({"account": S, "object": S, "fields": S, "where": S, "group_by": S, "order_by": S,
                          "limit": N, "account_field": S}, ["account", "object", "fields"]),
                     m_sf_query, sf_query_tool),
    "sf.update_opportunity": Impl(OPP_UPDATE, m_sf_update, sf_update_opp),
    "sf.get_case": Impl(obj({"account": S, "case_id": S}, ["account", "case_id"]), m_sf_get_case, sf_get_case),
    "sf.update_case": Impl(obj({"account": S, "case_id": S,
                                "fields": {"type": "object", "description": "Status and/or Priority"}},
                               ["account", "case_id", "fields"]), m_sf_update_case, sf_update_case),
    "sf.add_case_comment": Impl(obj({"account": S, "case_id": S, "comment": S}, ["account", "case_id", "comment"]),
                                m_sf_add_case_comment, sf_add_case_comment),
    "sf.log_activity": Impl(obj({"account": S, "subject": S, "description": S, "type": S, "date": S},
                                ["account", "subject"]), m_sf_log_activity, sf_log_activity),
    # Sample data now, same interface later: identical in mock and live mode.
    "platform.get_usage_trend": Impl(ACCOUNT, _bind(sample, SAMPLE_USAGE), _bind(sample, SAMPLE_USAGE)),
    "platform.get_consumption": Impl(ACCOUNT, _bind(sample, SAMPLE_CONSUMPTION), _bind(sample, SAMPLE_CONSUMPTION)),
    "platform.get_account_health": Impl(ACCOUNT, _bind(sample, SAMPLE_HEALTH), _bind(sample, SAMPLE_HEALTH)),
    "platform.risk_score": Impl(ACCOUNT, risk_score, risk_score),
    # Connector mocks. Live mode uses the user's real claude.ai connector instead.
    "gmail.search_threads": Impl(obj({"query": S}), m_gmail_search),
    "gmail.get_thread": Impl(obj({"thread": S}), m_thread),
    "gmail.create_draft": Impl(EMAIL, _bind(m_outbox, "drafts")),
    "gmail.send_message": Impl(EMAIL, _bind(m_outbox, "sent")),
    "gmail.reply": Impl(obj({"thread": S, "body": S}), _bind(m_outbox, "sent")),
    "chat.send_message": Impl(obj({"to": S, "text": S, "thread": S}, ["to", "text"]), m_chat_send),
    "chat.list_messages": Impl(obj({"thread": S}), m_thread),
    "jira.search_issues": Impl(obj({"jql": S}), m_jira_search),
    "jira.create_issue": Impl(obj({"project": S, "summary": S, "description": S}), _bind(m_outbox, "jira")),
    "jira.add_comment": Impl(obj({"issue": S, "comment": S}), _bind(m_outbox, "jira")),
    # Engine helpers: schemas only, the engine runs them.
    "wait_for_reply": Impl(obj({
        "thread": {"type": "string", "description": "Where you asked: the Chat thread name returned when you sent "
                   "the message (spaces/.../threads/...), or the Gmail thread id"},
        "channel": {"type": "string", "enum": ["chat", "gmail"], "description": "Default chat"},
        "asked": {"type": "string", "description": "Name of the person you asked"},
        "deadline_hours": N,
        "on_timeout": {"type": "string", "enum": ["remind", "continue", "stop"]}},
        ["thread", "asked", "deadline_hours", "on_timeout"])),
    "knowledge.search": Impl(obj({"query": S})),
    "update_summary": Impl(obj({"facts": {"type": "array", "items": S}, "open": {"type": "array", "items": S}})),
}
ENGINE_TOOLS = {"wait_for_reply", "knowledge.search", "update_summary"}


def sdk_name(tool_id: str) -> str:
    """Name on our own in-process MCP server (dots are not allowed in MCP tool names)."""
    return tool_id.replace(".", "__")


def is_external(info: ToolInfo, mock: bool) -> bool:
    """True when the tool runs through a claude.ai connector, not our code."""
    return info.connector is not None and not mock


def availability(tool_id: str, mock: bool, connected: set[str]) -> tuple[bool, str]:
    info, impl = BY_ID[tool_id], IMPLS.get(tool_id)
    if tool_id in ENGINE_TOOLS:
        return True, "built in"
    if mock:
        ok = impl is not None and impl.mock is not None
        return ok, "mock" if ok else "no mock yet"
    if info.connector:
        ok = any(info.connector[0].lower() in name.lower() for name in connected)
        return ok, "claude.ai connector" if ok else f"connect {info.connector[0]} in claude.ai"
    ok = impl is not None and impl.real is not None
    return ok, "live" if ok else "not built yet"


def check_account(info: ToolInfo, args: dict, accounts: list[str]):
    """User separation is enforced here in code, not only in the prompt."""
    if info.account_field:
        acc = args.get(info.account_field)
        mine = match_account(acc, accounts)
        if mine is None:
            raise ToolError(f"Account '{acc}' is not in your account list ({', '.join(accounts)}).")
        args[info.account_field] = mine


async def run_local(tool_id: str, args: dict, mock: bool) -> Any:
    impl = IMPLS.get(tool_id)
    fn = impl and (impl.mock if mock else impl.real)
    if fn is None:
        raise ToolError(f"{tool_id} is not available in {'mock' if mock else 'live'} mode")
    return await fn(args)
