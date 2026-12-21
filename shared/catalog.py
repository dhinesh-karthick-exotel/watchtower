"""The tool catalog: every tool an agent can ever use, with a stable id and a READ / DRAFT / WRITE mark.
Shared by the app (task editor) and the runner (enforcement). A tool not listed here is unknown and denied.

`connector` names a claude.ai connector tool: (text that identifies the connector, its tool name).
Those run through the user's own claude.ai connectors (Gmail, Chat, Jira...) when MOCK_TOOLS=0.
Connector tools that are not listed (trash, delete, spam, clear, raw API calls, settings) can never be picked.
"""
import re
from dataclasses import dataclass

from shared.permissions import DRAFT, READ, WRITE


@dataclass(frozen=True)
class ToolInfo:
    id: str
    kind: str
    group: str
    description: str
    connector: tuple[str, str] | None = None
    account_field: str | None = None  # input field that must be one of the user's accounts
    always_on: bool = False  # engine-internal helper, given to every agent task


def _c(id, kind, group, desc, connector, tool, **kw):
    return ToolInfo(id, kind, group, desc, (connector, tool), **kw)


GMAIL, CHAT, CAL, DRIVE, SHEETS, JIRA, MEET = ("Gmail", "Google Chat", "Google Calendar", "Google Drive",
                                              "Google Sheets", "Atlassian", "Meetings")

TOOLS: list[ToolInfo] = [
    # --- Salesforce: our own fixed tools over the user's sf CLI ---
    ToolInfo("sf.get_account", READ, "Salesforce", "Account details: plan, ARR, renewal date, owner.",
             account_field="account"),
    ToolInfo("sf.list_opportunities", READ, "Salesforce", "Open opportunities for an account.", account_field="account"),
    ToolInfo("sf.list_contacts", READ, "Salesforce", "Contacts for an account.", account_field="account"),
    ToolInfo("sf.list_cases", READ, "Salesforce",
             "Support tickets (cases) for an account and its sub-accounts over the last N days: counts by "
             "priority and status, open ones, repeated issues, SLA breaches and recent subjects.",
             account_field="account"),
    ToolInfo("sf.query", READ, "Salesforce",
             "Read any Salesforce object with your own fields, filters, sorting, grouping and counts (SOQL). "
             "Always limited to this account and its sub-accounts. Read only.", account_field="account"),
    ToolInfo("sf.get_case", READ, "Salesforce", "One support case with its comments.", account_field="account"),
    ToolInfo("sf.update_opportunity", WRITE, "Salesforce",
             "Update an opportunity's stage, close date, amount or next step.", account_field="account"),
    ToolInfo("sf.update_case", WRITE, "Salesforce", "Change a case's status or priority.", account_field="account"),
    ToolInfo("sf.add_case_comment", WRITE, "Salesforce", "Add a comment to a case.", account_field="account"),
    ToolInfo("sf.log_activity", WRITE, "Salesforce", "Log a call, meeting or note on the account.",
             account_field="account"),
    # --- Internal platform (sample data for now; read only) ---
    ToolInfo("platform.get_usage_trend", READ, "Internal platform", "Weekly usage for an account and % change.",
             account_field="account"),
    ToolInfo("platform.get_consumption", READ, "Internal platform", "Consumption against plan and payment status.",
             account_field="account"),
    ToolInfo("platform.get_account_health", READ, "Internal platform", "Support tickets and health signals.",
             account_field="account"),
    ToolInfo("platform.risk_score", READ, "Internal platform",
             "Churn risk score 0-100 for an account, computed in code from usage drop, overdue invoices, P1 tickets "
             "and contact changes, with the reasons and weights.", account_field="account"),
    # --- Gmail ---
    _c("gmail.search_threads", READ, "Gmail", "Search Gmail threads.", GMAIL, "search_threads"),
    _c("gmail.get_thread", READ, "Gmail", "Read a Gmail thread.", GMAIL, "get_thread"),
    _c("gmail.get_message", READ, "Gmail", "Read one email.", GMAIL, "get_message"),
    _c("gmail.list_drafts", READ, "Gmail", "List your drafts.", GMAIL, "list_drafts"),
    _c("gmail.get_draft", READ, "Gmail", "Read one draft.", GMAIL, "get_draft"),
    _c("gmail.list_labels", READ, "Gmail", "List your labels.", GMAIL, "list_labels"),
    _c("gmail.download_attachment", READ, "Gmail", "Read an email attachment.", GMAIL, "download_gmail_attachment"),
    _c("gmail.create_draft", DRAFT, "Gmail", "Create a draft (never sends).", GMAIL, "create_draft"),
    _c("gmail.update_draft", DRAFT, "Gmail", "Change a draft.", GMAIL, "update_draft"),
    _c("gmail.send_message", WRITE, "Gmail", "Send an email.", GMAIL, "send_message"),
    _c("gmail.reply", WRITE, "Gmail", "Reply in a thread.", GMAIL, "reply"),
    _c("gmail.forward", WRITE, "Gmail", "Forward an email.", GMAIL, "forward"),
    _c("gmail.label_thread", WRITE, "Gmail", "Add a label to a thread.", GMAIL, "label_thread"),
    _c("gmail.unlabel_thread", WRITE, "Gmail", "Remove a label from a thread.", GMAIL, "unlabel_thread"),
    _c("gmail.create_label", WRITE, "Gmail", "Create a label.", GMAIL, "create_label"),
    # --- Google Chat ---
    _c("chat.search_messages", READ, "Google Chat", "Search Chat messages.", CHAT, "search_messages"),
    _c("chat.list_messages", READ, "Google Chat", "Read messages in a Chat space or thread.", CHAT, "list_messages"),
    _c("chat.search_conversations", READ, "Google Chat", "Find a Chat space or direct message.", CHAT,
       "search_conversations"),
    _c("chat.list_memberships", READ, "Google Chat", "Who is in a space.", CHAT, "list_memberships"),
    _c("chat.send_message", WRITE, "Google Chat", "Send a Chat message.", CHAT, "send_message"),
    _c("chat.add_reaction", WRITE, "Google Chat", "React to a message.", CHAT, "add_reaction"),
    _c("chat.create_conversation", WRITE, "Google Chat", "Start a space or direct message.", CHAT,
       "create_conversation"),
    _c("chat.add_member", WRITE, "Google Chat", "Add someone to a space.", CHAT, "add_membership"),
    _c("chat.mark_as_read", WRITE, "Google Chat", "Mark a space as read.", CHAT, "mark_as_read"),
    # --- Google Calendar ---
    _c("calendar.list_events", READ, "Google Calendar", "List calendar events.", CAL, "list_events"),
    _c("calendar.search_events", READ, "Google Calendar", "Search calendar events.", CAL, "search_events"),
    _c("calendar.get_event", READ, "Google Calendar", "Read one event.", CAL, "get_event"),
    _c("calendar.list_calendars", READ, "Google Calendar", "List your calendars.", CAL, "list_calendars"),
    _c("calendar.suggest_time", READ, "Google Calendar", "Find a free time for people.", CAL, "suggest_time"),
    _c("calendar.create_event", WRITE, "Google Calendar", "Create an event or invite.", CAL, "create_event"),
    _c("calendar.update_event", WRITE, "Google Calendar", "Change an event.", CAL, "update_event"),
    _c("calendar.respond_to_event", WRITE, "Google Calendar", "Accept or decline an invite.", CAL,
       "respond_to_event"),
    # --- Google Drive ---
    _c("drive.search_files", READ, "Google Drive", "Search Drive files.", DRIVE, "search_files"),
    _c("drive.read_file_content", READ, "Google Drive", "Read a Drive file (Docs, PDFs...).", DRIVE,
       "read_file_content"),
    _c("drive.list_recent_files", READ, "Google Drive", "Your recent files.", DRIVE, "list_recent_files"),
    _c("drive.get_file_metadata", READ, "Google Drive", "File details: owner, dates, link.", DRIVE,
       "get_file_metadata"),
    _c("drive.create_file", WRITE, "Google Drive", "Create a file.", DRIVE, "create_file"),
    _c("drive.update_file", WRITE, "Google Drive", "Change a file.", DRIVE, "update_file"),
    _c("drive.copy_file", WRITE, "Google Drive", "Copy a file.", DRIVE, "copy_file"),
    _c("drive.share_file", WRITE, "Google Drive", "Share a file with someone.", DRIVE, "share_file"),
    # --- Google Sheets ---
    _c("sheets.get_values", READ, "Google Sheets", "Read cells from a sheet.", SHEETS, "get_values"),
    _c("sheets.get_spreadsheet", READ, "Google Sheets", "A spreadsheet's tabs and details.", SHEETS,
       "get_spreadsheet"),
    _c("sheets.append_values", WRITE, "Google Sheets", "Add rows to a sheet.", SHEETS, "append_values"),
    _c("sheets.update_values", WRITE, "Google Sheets", "Change cells in a sheet.", SHEETS, "update_values"),
    # --- Meetings ---
    _c("meetings.list_meetings", READ, "Meetings", "List recent meetings.", MEET, "list_meetings"),
    _c("meetings.get_meeting", READ, "Meetings", "Meeting summary and decisions.", MEET, "get_meeting"),
    _c("meetings.get_transcript", READ, "Meetings", "A meeting's transcript.", MEET, "get_meeting_transcript"),
    _c("meetings.get_action_items", READ, "Meetings", "A meeting's action items.", MEET, "get_meeting_action_items"),
    # --- Jira ---
    _c("jira.search_issues", READ, "Jira", "Search Jira issues with JQL.", JIRA, "searchJiraIssuesUsingJql"),
    _c("jira.get_issue", READ, "Jira", "Read a Jira issue.", JIRA, "getJiraIssue"),
    _c("jira.list_comments", READ, "Jira", "Read comments on a Jira issue.", JIRA, "listJiraIssueComments"),
    _c("jira.get_sites", READ, "Jira", "Find the Jira site id (cloudId) to use.", JIRA,
       "getAccessibleAtlassianResources"),
    _c("jira.create_issue", WRITE, "Jira", "Create a Jira issue.", JIRA, "createJiraIssue"),
    _c("jira.update_issue", WRITE, "Jira", "Change a Jira issue's fields.", JIRA, "editJiraIssue"),
    _c("jira.transition_issue", WRITE, "Jira", "Move a Jira issue to another status.", JIRA, "transitionJiraIssue"),
    _c("jira.add_comment", WRITE, "Jira", "Add a comment to a Jira issue.", JIRA, "addOrEditJiraIssueComment"),
    # --- Confluence ---
    _c("confluence.search", READ, "Confluence", "Search Confluence pages.", JIRA, "searchConfluence"),
    _c("confluence.get_page", READ, "Confluence", "Read a Confluence page.", JIRA, "getConfluenceContent"),
    _c("confluence.create_page", WRITE, "Confluence", "Create a Confluence page.", JIRA, "createConfluenceContent"),
    _c("confluence.update_page", WRITE, "Confluence", "Change a Confluence page.", JIRA, "updateConfluenceContent"),
    # --- Engine helpers ---
    ToolInfo("wait_for_reply", READ, "Engine",
             "Pause the run until someone replies in a Chat or Gmail thread."),
    ToolInfo("knowledge.search", READ, "Engine", "Search this task's knowledge. Answers must cite the source."),
    ToolInfo("update_summary", READ, "Engine", "Save the run's short running summary.", always_on=True),
]

BY_ID = {t.id: t for t in TOOLS}


def account_key(name) -> str:
    """How account names are compared: case, spaces and Salesforce marks (©, *, ®) don't matter."""
    return re.sub(r"[\s©®*]+", " ", str(name or "")).strip().casefold()


def match_account(name, accounts: list[str]) -> str | None:
    """The person's own account this name means, written the way their account list has it."""
    key = account_key(name)
    return next((a for a in accounts if account_key(a) == key), None) if key else None
