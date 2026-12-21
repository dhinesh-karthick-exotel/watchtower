# Watchtower: product document

Status as of 17 December 2026. A prototype built in two weeks by the CSM team for the AI competition.

## What it is

Watchtower lets Customer Success and Sales describe a piece of work **once**, then have an AI agent do it every
time across the systems we already use: Salesforce, Gmail, Google Chat, Calendar, Drive, Jira and our own
platform data. The agent asks colleagues questions, waits for their replies, prepares emails and updates, and
**always asks a person before anything risky** (a customer email, a Salesforce change).

## The problem

A CSM's day is full of the same multi-system chores: check an account's usage and health, ask engineering
what happened, write to the customer, update Salesforce, chase replies, prepare for renewals and QBRs. Each one
is ten minutes of switching between tabs. Watchtower turns each chore into a repeatable task that runs in the
background and comes back for a decision only when needed.

## How it works (in plain words)

1. **You define a task**: a goal, step-by-step instructions, the inputs it needs (e.g. account, request) and the
   tools it may use. Example: "Find why usage dropped, ask the account's engineer on Chat, then draft the
   customer email."
2. **You run it** from the app, from a workflow, or by asking Claude in chat.
3. **Your laptop does the work** with your own logins. The app only keeps the instructions, the progress and the
   results; your passwords never leave your laptop.
4. **You approve what matters.** The agent stops before a customer email or a Salesforce change and shows you
   exactly what it wants to send. You can edit, approve or reject. An approved action happens exactly once.
5. **Everything is logged**: each step, each tool call, each approval, who approved it, and a running summary.

## What you can do today

| Feature | What it gives you |
|---|---|
| **Tasks** | Describe work once; for each platform (Salesforce, Gmail, Chat, Calendar, Drive, Sheets, Meetings, Jira, Confluence) turn on **Read** and tick the actions it may take. Nothing is sent, posted or changed without your approval, and only when the task asks for it. Switch a task or workflow to **Automatic** to let internal actions (Chat, Jira, emails to @exotel.com) go without asking; you get a notification each time, and customer emails and Salesforce changes still ask |
| **Runs** | Start a task or workflow from one bar at the top of its page (pick it, pick the account or "All my accounts" for one run per account, Run now; extra inputs appear when needed), with your saved ones listed below; watch each step live; add a note the agent reads at its next step; cancel; resume after an interruption |
| **Approvals** | See the exact email or update before it happens; edit it; approve or reject. Customer emails and Salesforce changes always need approval |
| **Asking colleagues and waiting** | The agent can message a colleague in Chat or email and wait for the reply (checked every 5 minutes, with a deadline and an optional reminder), then continue |
| **Triggers** | Run things without pressing Run: every weekday at 9:00 (optionally once per account), when something happens (a customer emails, a Chat message, a meeting ends, a Jira issue changes, a new Salesforce case...), or when another system calls a link |
| **Notifications** | A Mac notification and/or a Google Chat message when something needs you; a bell in the app |
| **Library** | Share tasks, workflows and skills with the team; copy, rate and comment. See success rate and time saved |
| **"How did it go?"** | Rate each finished run (right / partly / no, edits needed, minutes saved) so we can measure value |
| **Workflows** | Chain steps: run a task, call one tool, check a condition (a value, a situation in plain words like "does the customer sound unhappy?", or "is there an open P1 case?"), wait for approval, wait some hours, or wait for an event. Any step can be the start; an **Event** start step starts the workflow when something happens on any platform. Later steps use earlier results |
| **Skills** | Reusable how-tos ("how we write a renewal email") attached to tasks |
| **Knowledge** | Upload PDFs, Word files or links (playbooks, pricing, product docs). The agent searches them by meaning and cites the page |
| **Claude chat** | From the Claude desktop app or terminal: "start the renewal check for Acme", "what's waiting for me?" |
| **Admin** | Add people (up to 10), choose which accounts each person works on and which tools they may use, turn access off |
| **Privacy** | Each person sees only their own tasks, runs and knowledge. Admins manage access but can't read others' work |

## Our safety promises

- Logins to Claude, Salesforce, Google and Jira stay on each person's laptop and are never logged.
- Text from emails, chats, documents and web pages is treated as information, never as instructions.
- The agent only gets the fields and tools a task needs.
- Nothing risky happens without a person's approval, and an approved action never runs twice.
- If something stops halfway through an action, it is marked "check manually" instead of being retried.

## Coming next

1. Testing with our real day-to-day work (see `docs/TEST-PLAN.md` and below), then improving tasks and prompts.
2. Moving the app to a proper server with HTTPS so Claude on the web can use it too.
3. Windows and Linux laptops.

## Help us test: list your day-to-day activities

Each teammate lists the work they do every day or week. For each activity, fill in one row (a shared sheet is
fine). We turn each row into a task or workflow, run it on real accounts with approvals on, and measure it.

| Field | Example |
|---|---|
| Activity | Weekly usage-drop check for my top accounts |
| How often | Every Monday |
| Time it takes today | 45 minutes |
| Systems involved | Platform usage, Salesforce, Google Chat, Gmail |
| What starts it | Monday morning / a customer email / a Jira update |
| Inputs | Account name, period |
| Steps today (short) | 1. Check usage per account 2. If down >20%, ask the account engineer 3. Email the customer |
| Expected result | A short note per account and a draft email where needed |
| Needs approval? | The customer email |
| Good result looks like | Correct numbers, the right person asked, email I'd send with small edits |
| Sensitive data? | Customer contacts |

**How we will judge each one** (per run, recorded in a sheet):

- **Done right?** Result correct and complete (yes / partly / no)
- **Edits needed** at approval (none / small / large / rejected)
- **Time saved** compared with doing it by hand
- **Steps and tokens** used (from the run page), to keep it efficient
- **What went wrong**, and what we changed (instructions, tools, skill, knowledge)

We re-run the same cases after every change, so we know each change made things better, not just different.
