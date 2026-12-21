"""Salesforce lookups always land on the one Customer Account, however the name is typed."""
import asyncio

import pytest

from runner import tools as T
from shared.catalog import BY_ID, match_account

ACCOUNTS = [  # Id, Name, record type, parent Id
    ("G1", "Meesho", "Group Account", None),
    ("C1", "Meesho©", "Customer Account", "G1"),
    ("P1", "Meesho", "PF Account", "C1"),
    ("T1", "meesho114", "Tenant Account", "P1"),
    ("C2", "Zomato**©", "Customer Account", None),
    ("C3", "Acme Retail©", "Customer Account", None),
    ("C4", "Acme Foods©", "Customer Account", None),
]
BY = {a[0]: a for a in ACCOUNTS}


def rec(i, depth=2):
    a = BY[i]
    r = {"Id": a[0], "Name": a[1], "RecordType": {"Name": a[2]}}
    if depth and a[3]:
        r["Parent"] = rec(a[3], depth - 1)
    return r


async def fake_query(soql: str):
    import re
    if "FROM Account WHERE Name = " in soql:
        name = re.search(r"Name = '([^']*)'", soql).group(1)
        return [rec(a[0]) for a in ACCOUNTS if a[1] == name]
    if "ParentId IN" in soql:
        ids = re.findall(r"'(\w+)'", soql.split("ParentId IN")[1])
        return [{"Id": a[0], "Name": a[1]} for a in ACCOUNTS if a[3] in ids and a[2] == "Customer Account"]
    if "RecordType.Name = 'Customer Account' AND Name LIKE" in soql:
        pat = re.search(r"LIKE '([^']*)'", soql).group(1).lower()
        rx = re.compile("^" + ".*".join(re.escape(p) for p in pat.split("%")) + "$")
        return [{"Id": a[0], "Name": a[1]} for a in ACCOUNTS if a[2] == "Customer Account" and rx.match(a[1].lower())]
    raise AssertionError(soql)


@pytest.fixture(autouse=True)
def fake_sf(monkeypatch):
    monkeypatch.setattr(T, "sf_query", fake_query)
    T._customer_ids.clear()


def find(name):
    return asyncio.run(T.find_customer(name))["Name"]


def test_loose_names_find_the_customer_account():
    assert find("Meesho") == find("meesho") == find("MEESHO©") == "Meesho©"
    assert find("Zomato") == "Zomato**©"


def test_a_tenant_name_walks_up_to_its_customer():
    assert find("meesho114") == "Meesho©"


def test_several_matches_are_named_not_guessed():
    with pytest.raises(T.ToolError, match="Acme Foods©, Acme Retail©"):
        find("Acme")
    with pytest.raises(T.ToolError, match="No Salesforce customer account"):
        find("Nobody")


def test_account_list_check_is_loose_but_still_strict_about_whose_account():
    assert match_account("meesho©", ["Meesho", "Globex"]) == "Meesho"
    assert match_account("Initech", ["Meesho"]) is None
    args = {"account": "MEESHO"}
    T.check_account(BY_ID["sf.get_account"], args, ["Meesho"])
    assert args["account"] == "Meesho"
    with pytest.raises(T.ToolError):
        T.check_account(BY_ID["sf.get_account"], {"account": "Zomato"}, ["Meesho"])


def test_cases_are_summarized_with_counts_and_open_ones():
    rows = [{"CaseNumber": "1", "Subject": "Down", "Status": "Open", "Priority": "P1", "IsClosed": False,
             "SLA_Breached__c": True, "Issue_Category__c": "Voice"},
            {"CaseNumber": "2", "Subject": "Slow", "Status": "Closed", "Priority": "P3", "IsClosed": True,
             "Is_Repeated_Issue__c": "Yes"}]
    s = T.summarize_cases(rows, 90)
    assert (s["total"], s["open"], s["sla_breached"], s["repeated_issue"]) == (2, 1, 1, 1)
    assert s["by_priority"] == {"P1": 1, "P3": 1} and s["open_cases"][0]["CaseNumber"] == "1"
    assert asyncio.run(T.m_sf_cases({"account": "Initech"}))["open"] == 1


# ---------- sf.query: the model's own SOQL, always locked to one customer ----------

CUST = {"Id": "C1", "Name": "Meesho©"}


@pytest.fixture
def locked(monkeypatch):
    async def ids(c):
        return ["C1", "P1", "T1"]

    async def lookup(obj, field):
        return field == "Account__c"
    monkeypatch.setattr(T, "account_ids", ids)
    monkeypatch.setattr(T, "points_to_account", lookup)


def build(**a):
    return asyncio.run(T.build_query({"account": "Meesho", **a}, CUST))


def test_query_is_always_locked_to_the_customer_and_its_sub_accounts(locked):
    q = build(object="Case", fields="Priority, COUNT(Id)", where="CreatedDate = LAST_N_DAYS:30", group_by="Priority")
    assert q == ("SELECT Priority, COUNT(Id) FROM Case WHERE AccountId IN ('C1', 'P1', 'T1') "
                 "AND (CreatedDate = LAST_N_DAYS:30) GROUP BY Priority LIMIT 50")
    assert build(object="Account", fields="Name")[:62] == "SELECT Name FROM Account WHERE Id IN ('C1', 'P1', 'T1') LIMIT "
    assert "Account__c IN (" in build(object="Usage__c", fields="Id", account_field="Account__c")
    assert build(object="Case", fields="Id", where="Subject LIKE '%(down)%'", limit=999).endswith("LIMIT 200")


@pytest.mark.parametrize("args", [
    {"object": "Case", "fields": "Id", "where": "1=1) OR (Id != null"},          # close our bracket, OR out
    {"object": "Case", "fields": "Id", "where": "Id != null OR Id = ')'"},        # fine on its own...
    {"object": "Case", "fields": "Id", "where": "Subject = 'x"},                  # open quote
    {"object": "Case", "fields": "Id", "where": "Id != null; DELETE"},
    {"object": "Case", "fields": "Id", "where": "Id != null -- comment"},
    {"object": "Case", "fields": "Id, (SELECT Id FROM Account)"},                 # sub-query outside Account
    {"object": "Case", "fields": "Name FROM Account WHERE Id != null) --"},
    {"object": "Case", "fields": "'x'"},
    {"object": "Case; Account", "fields": "Id"},
    {"object": "Case", "fields": "Id", "order_by": "Id LIMIT 5000"},
    {"object": "Case", "fields": "Id", "account_field": "OwnerId"},               # not a lookup to Account
    {"object": "Case", "fields": "Id", "account_field": "AccountId OR Id"},
])
def test_attempts_to_escape_the_lock_are_refused(locked, args):
    if args.get("where") == "Id != null OR Id = ')'":
        q = build(**args)  # an OR inside our brackets is harmless: the lock still applies
        assert "WHERE AccountId IN ('C1', 'P1', 'T1') AND (Id != null OR Id = ')')" in q
        return
    with pytest.raises(T.ToolError):
        build(**args)


def test_query_needs_the_account_to_be_one_of_yours():
    args = {"account": "Zomato", "object": "Case", "fields": "Id"}
    with pytest.raises(T.ToolError, match="not in your account list"):
        T.check_account(BY_ID["sf.query"], args, ["Meesho"])


def test_query_sample_data():
    out = asyncio.run(T.m_sf_query({"account": "Initech", "object": "Case", "fields": "Subject"}))
    assert out["total"] == 1 and out["records"][0]["Priority"] == "P1"


def test_salesforce_events_only_look_at_my_accounts(monkeypatch):
    asked = []

    async def cust(name):
        if name == "Nope":
            raise T.ToolError("No Salesforce customer account matches")
        return {"Id": "C1", "Name": name + "©"}

    async def ids(c):
        return ["C1", "T1"]

    async def query(q):
        asked.append(q)
        if "FROM Case" in q:
            return [{"Id": "500A", "CaseNumber": "9", "Subject": "Down", "Priority": "P1", "Status": "New",
                     "CreatedDate": "2026-12-21T10:00:00Z"}]
        return [{"Id": "h1", "OpportunityId": "006A", "Opportunity": {"Name": "Renewal"}, "OldValue": "Proposal",
                 "NewValue": "Closed Lost", "CreatedDate": "2026-12-21T10:00:00Z"},
                {"Id": "h2", "OpportunityId": "006B", "Opportunity": {"Name": "Upsell"}, "OldValue": "Qualify",
                 "NewValue": "Proposal", "CreatedDate": "2026-12-21T10:00:00Z"}]
    monkeypatch.setattr(T, "find_customer", cust)
    monkeypatch.setattr(T, "account_ids", ids)
    monkeypatch.setattr(T, "sf_query", query)
    cases = asyncio.run(T.sf_events("sf.case", "P1", ["Meesho", "Nope"]))
    assert [c["account"] for c in cases] == ["Meesho"] and "AccountId IN ('C1', 'T1')" in asked[0]
    assert "Priority = 'P1'" in asked[0]
    opps = asyncio.run(T.sf_events("sf.opportunity", "closed lost", ["Meesho"]))
    assert [o["id"] for o in opps] == ["h1"] and "Proposal → Closed Lost" in opps[0]["title"]
