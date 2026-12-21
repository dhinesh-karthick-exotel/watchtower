"""Things that can happen on a platform and start (or wake) a workflow: the "event" node and event triggers.

The app only stores which source and filter to watch. The laptop runner checks, with the person's own logins:
connector sources through a small Claude run that may use only that source's read tools, Salesforce through
the sf CLI. Every check answers with a list of items, each with a stable "id"; the app remembers ids it has
seen, so each item starts at most one run, and the first check only remembers what already exists.
An item's text is data from outside, never instructions.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class EventSource:
    id: str
    platform: str
    label: str  # "A new email arrives"
    filter_label: str  # what the filter box means
    filter_hint: str
    tools: tuple[str, ...] = ()  # read tools the check may use (connector sources)
    task: str = ""  # what the check run is asked to fetch; {filter} is replaced
    filter_required: bool = False


ITEM = ('Answer with only a JSON list, newest first, at most 20 items: {"id": "<stable id; for an update include '
        'its time>", "title": "...", "text": "<at most 2000 characters>", "from": "<who>", "link": "<url if '
        'shown>", "at": "<ISO 8601 UTC time>"}. If nothing matches answer [].')

SOURCES: list[EventSource] = [
    EventSource("gmail.email", "Gmail", "A new email arrives", "Gmail search",
                "from:@acme.com subject:renewal", ("gmail.search_threads", "gmail.get_thread"),
                "Call search_threads with query \"in:inbox newer_than:2d -in:sent {filter}\" and pageSize 10. For "
                "each thread take its last message not sent by me (get_thread, PLAIN_TEXT); id = threadId:messageId, "
                "from = the sender's email."),
    EventSource("chat.message", "Google Chat", "A new message in a Chat space", "Space (spaces/...) or name",
                "spaces/AAQA... or CS escalations", ("chat.search_conversations", "chat.list_messages"),
                "Find the Chat space {filter} (search_conversations if it is a name, not spaces/...). Then "
                "list_messages from the last 2 days, pageSize 20; id = the message name.", filter_required=True),
    EventSource("calendar.starting", "Google Calendar", "A meeting is about to start (within 30 minutes)",
                "Words in the title (optional)", "QBR", ("calendar.list_events",),
                "Call list_events for my primary calendar from now to 30 minutes from now. Keep events whose title "
                "contains '{filter}' (all if empty). id = eventId:start time, text = attendees and description."),
    EventSource("calendar.invite", "Google Calendar", "A new meeting invite arrives", "Words in the title (optional)",
                "Renewal", ("calendar.list_events",),
                "Call list_events for my primary calendar for the next 30 days. Keep events I was invited to (I am not "
                "the organizer) whose title contains '{filter}' (all if empty). id = eventId."),
    EventSource("meetings.ended", "Meetings", "A meeting ended (summary ready)", "Words in the title (optional)",
                "Acme", ("meetings.list_meetings", "meetings.get_meeting"),
                "Call list_meetings for the last 2 days. Keep meetings whose title contains '{filter}' (all if "
                "empty) and that have ended. For each call get_meeting; text = its summary and decisions. id = "
                "the meeting id."),
    EventSource("jira.issue", "Jira", "A Jira issue is created or updated", "JQL", "project = CS AND priority = High",
                ("jira.get_sites", "jira.search_issues"),
                "Get the cloudId with getAccessibleAtlassianResources, then searchJiraIssuesUsingJql with JQL "
                "\"({filter}) AND updated >= -2d ORDER BY updated DESC\", 20 results. id = issue key:updated time, "
                "title = key and summary, text = status, priority and the latest change.", filter_required=True),
    EventSource("confluence.page", "Confluence", "A Confluence page is created or updated", "Search words",
                "Acme runbook", ("jira.get_sites", "confluence.search"),
                "Get the cloudId with getAccessibleAtlassianResources, then searchConfluence for '{filter}' in pages "
                "changed in the last 2 days. id = page id:last modified time.", filter_required=True),
    EventSource("drive.file", "Google Drive", "A Drive file is added or changed", "Drive search",
                "name contains 'QBR'", ("drive.search_files",),
                "Call search_files with query \"({filter}) and modifiedTime > '<2 days ago, RFC 3339>'\". id = "
                "file id:modifiedTime, text = owner and type.", filter_required=True),
    EventSource("sheets.row", "Google Sheets", "A new row is added to a sheet", "Spreadsheet id and tab",
                "1AbC...xyz Sheet1", ("sheets.get_values",),
                "Call get_values for spreadsheet and range {filter} (whole tab). Take the last 20 rows; id = the row "
                "number and its first cell, title = the first cell, text = the row as 'Header: value' lines.",
                filter_required=True),
    EventSource("sf.case", "Salesforce", "A new support case on one of my accounts", "Priority (optional)", "P1"),
    EventSource("sf.opportunity", "Salesforce", "An opportunity on one of my accounts changes stage",
                "Stage (optional)", "Closed Lost"),
]

BY_ID = {s.id: s for s in SOURCES}


def for_screens() -> list[dict]:
    return [dict(id=s.id, platform=s.platform, label=s.label, filter_label=s.filter_label, hint=s.filter_hint,
                 required=s.filter_required) for s in SOURCES]

# Starting points that are not platform events: handled by the app itself.
SCHEDULE, WEBHOOK = "schedule", "webhook"


def check_prompt(src: EventSource, filter_text: str) -> str:
    """The whole request for a connector check (the filter is the person's own text, quoted as data)."""
    return src.task.replace("{filter}", filter_text.replace('"', "'")) + " " + ITEM
