# Plane ↔ Slack bridge

A sidecar service that gives Plane Community Edition (tested against v1.5.1) a Slack integration. It talks to Plane only through the public REST API (`/api/v1/`, `X-API-Key`) and workspace webhooks, and to Slack as a normal HTTP-mode Slack app. Plane itself is not modified. One Slack workspace is connected to one Plane workspace.

## What it does

- `/plane` opens a "Create work item" modal (project, work item or intake, title, description, state, priority, assignees, labels). `/plane help` prints usage.
- Message shortcut **Create work item**: the same modal prefilled from the message, with a "Sync this thread with the work item" checkbox. The new item gets a card in the thread.
- Message shortcut **Link work item**: search by title or identifier (`PROJ-12`) and link the thread to an existing item.
- Thread sync (when ticked): Slack replies become Plane comments (create, edit, delete); Plane comments appear in the thread with the author's name (create, edit, delete); field changes appear as one-line notes and the card stays current.
- Project → channel notifications with per-event toggles (created, state changed, comment added with a **Reply** button, completed or cancelled), managed from the Home tab by Plane workspace admins.
- Opt-in personal DMs when you are assigned or @mentioned, with **View in Plane** and **Reply**.
- Link unfurls for work-item URLs with **View in Plane**, **Assign to me** and **Edit**.
- Home tab: mapping status, connect or disconnect a personal Plane token, DM toggle, project notifications. Plane workspace admins also get **User mappings** and **Access requests** there.
- Optional **GitHub** integration: pull requests that mention a work item get a link on it, and the item's state follows the PR (draft → In Progress, ready → In Review, merged → Done). See "GitHub".
- **Bug triage with Pockymoe**: in chosen channels `@Plane [bug] …` or `@Plane [feature] …` becomes a report for Pockymoe, and (with `TRIAGE_FOLLOWUPS=on`) `@Plane …` in a report's thread a follow-up; when the work item exists, its card is posted in the thread. See "Bug triage with Pockymoe".
- Optional **nightly digest** of a project's unfinished work items in its channel, and optional **stale reminders** by DM. Both off by default.
- Optional **work item queries** (`QUERY_MCP=on`): `/plane list <filters>` in Slack, and a read-only remote MCP endpoint (`POST /mcp`) that Claude Code, Codex and other MCP clients use with the person's own Plane API key. Answers come from a local index rather than from pulling whole projects; Plane is asked only for project memberships and people (cached), to check a person's key, and for comments in `plane_show`. See "Work item queries".
- **Request access**: someone who is not connected to a Plane member enters the email they sign in to Plane with; a Plane workspace admin approves (role, projects) or denies in Slack. See "Who is who" below.

## Who is who

A Slack user is connected to a Plane workspace member by the first of these that applies:

1. a personal API token the user connected (Plane then shows them as the author of what they do from Slack);
2. a manual mapping: set by a Plane workspace admin on the Home tab, by `BOOTSTRAP_USER_MAP`, or created when an approved access request becomes active;
3. the email of an approved access request, as soon as a workspace member with that email exists;
4. the Slack profile email, if a workspace member has the same email.

A mapping to someone who is no longer an active workspace member is ignored and shown as stale to admins. Without a personal token, changes are written by the bot account and start with "From Slack — <name>".

Admin rights in the bridge are the Plane workspace Admin role of the member a Slack user is connected to. It is checked again on every admin action, not only when a view is drawn. Mapping a Slack user to a Plane admin therefore makes them an admin of the bridge.

The first admin cannot be mapped by another admin. Either they connect a personal token, or you list them in `BOOTSTRAP_USER_MAP`.

### Access requests

1. The person clicks **Request access** (Home tab, or the "not mapped" message) and enters their Plane sign-in email. This Plane signs people in with GitHub, so the modal asks for the primary email of their GitHub account. One open request per Slack user; sending another replaces it.
2. Every Slack user who is connected to a Plane workspace admin gets a DM with **Approve** and **Deny**, and sees the request on the Home tab. If nobody is, the requester is told that nobody was notified.
3. **Approve** asks for the workspace role (Member or Guest) and the projects to add the person to. The bridge then creates a Plane workspace invitation for the email and DMs the person how to sign in. If the email already belongs to a workspace member, no invitation is made and the Slack user is connected to that member at once; this still needs the approval, otherwise anyone could claim another member's account.
4. Plane does not accept the invitation on sign-in. The person signs in and accepts it in Plane (it is shown after sign-in and at `/invitations/`). Plane sends no email for invitations made through its API, so the Slack DM is the only notice.
5. The bridge checks every `ACCESS_POLL_SECONDS` (and whenever the person or an admin uses the app) whether the email has become a workspace member. Then it adds the chosen projects, connects the Slack user and tells them.
6. An admin can **Revoke** an approval that is still waiting for the first sign-in; the invitation is deleted. The bridge never removes someone who is already a Plane member.

This needs the bot to be a workspace **Admin** in Plane (to invite) and an admin of, or a member of as workspace admin, the projects it adds people to.

## Configuration

| Variable | Required | Meaning |
| --- | --- | --- |
| `PLANE_BASE_URL` | yes | Public URL of the Plane web UI. Used for links and to recognise URLs to unfurl. |
| `PLANE_API_URL` | no | Where the bridge reaches Plane's API, if different (private network). Defaults to `PLANE_BASE_URL`. |
| `PLANE_WORKSPACE_SLUG` | yes | The Plane workspace. |
| `PLANE_API_KEY` | yes | API token of the dedicated Plane bot member. |
| `PLANE_WEBHOOK_SECRET` | yes | Secret key Plane shows when the webhook is created. |
| `SLACK_BOT_TOKEN` | yes | Bot token (`xoxb-…`). |
| `SLACK_SIGNING_SECRET` | yes | Slack app signing secret. |
| `ENCRYPTION_KEY` | yes | Fernet key for stored personal tokens: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Changing it disconnects everyone's personal account. |
| `DATA_DIR` | yes | Directory for `bridge.db` (SQLite, WAL). Mount a volume here. |
| `PORT` | no | Listen port, default 8080. Listens on `::` dual-stack (IPv6 and IPv4). |
| `CACHE_TTL_SECONDS` | no | Cache for project, state, label and member lookups. Default 300. |
| `RECONCILE_INTERVAL_SECONDS` | no | How often deleted Plane comments are looked for. Default 300, `0` turns it off. |
| `BOOTSTRAP_USER_MAP` | no | Comma-separated `SLACK_USER_ID=plane-email` pairs, for example `U012ABCDEF=ada@users.noreply.github.com,U034GHIJKL=bo@example.com`. Applied at every start as manual mappings: a pair is skipped if that Slack user already has a manual mapping or no active workspace member has the email. Each pair's outcome is logged. A mapping removed in Slack comes back at the next start while its pair is still listed. A malformed entry stops start-up. |
| `ACCESS_POLL_SECONDS` | no | How often approved access requests are checked for the person having joined Plane. Default 60; `0` checks only when the person or an admin uses the app. Costs one Plane request per check while a request approved in the last 14 days is waiting. |
| `POCKYMOE_FEED_TOKEN` | no | Turns on `GET /pockymoe/feed`, the event feed for Pockymoe's Plane plugin (see "Pockymoe event feed"). At least 32 URL-safe characters: `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Unset: the route answers 404 and nothing else changes. |
| `GITHUB_WEBHOOK_SECRET` | no | Turns on `POST /github/webhook` (see "GitHub"). The secret you enter in GitHub's webhook form. Unset: the route answers 404, no tables, no worker. |
| `GITHUB_REPOS` | no | Comma-separated `owner/name` allow-list, case-insensitive. Empty: any repository whose webhook is signed with the secret. |
| `GITHUB_DONE_BRANCHES` | no | Which base branches make a merge "done", per repository. Empty: each repository's default branch. See "GitHub". |
| `GITHUB_STATE_DRAFT`, `GITHUB_STATE_READY`, `GITHUB_STATE_MERGED` | no | Target state names (any case). Defaults `In Progress`, `In Review` (falls back to the draft state when a project has no such state) and empty = the project's completed state. `-` turns a rule off. |
| `TRIAGE_CHANNELS` | no | Comma-separated Slack channel ids (`C…`, `G…`) where bug report detection is on. Plane workspace admins can turn it on in more channels on the Home tab. Empty and none turned on: triage is off. See "Bug triage with Pockymoe". |
| `TRIAGE_SEEN_EMOJI` | no | Reaction for a recorded report or follow-up, without colons. Default `eyes`. |
| `TRIAGE_RECORDED_EMOJI` | no | Reaction once the report's work item exists, or once a follow-up is answered on it. Default `memo`. |
| `TRIAGE_LINK_CREATORS` | no | Comma-separated Plane member ids or emails, besides the bridge's own Plane bot, whose work items may answer a report and whose comments answer follow-ups (for a Pockymoe that uses its own Plane key). Default: the bot only. |
| `TRIAGE_REPORTER_LIMIT`, `TRIAGE_CHANNEL_LIMIT` | no | At most this many reports and follow-ups per person, and per channel, per hour; more are dropped (logged, no reaction). Defaults 5 and 30; `0` = no limit. |
| `TRIAGE_ALLOW_EXTERNAL` | no | `on` also takes reports from people of other Slack teams (Slack Connect). Default off. |
| `TRIAGE_FOLLOWUPS` | no | `on` makes a reply that mentions `@Plane` in a report's thread a follow-up for Pockymoe (see "Bug triage with Pockymoe"). Default off: such replies are ordinary replies, which a linked thread already syncs to the work item as comments. |
| `TRIAGE_LINK_CHECK_SECONDS` | no | How often the fallback sweep looks for work items created for reports and answers to follow-ups (in case a webhook was missed). Default 600; `0` relies on webhooks only. |
| `STALE_REMINDERS` | no | `on` turns stale reminders on. Default off. See "Stale reminders". |
| `STALE_REMINDER_DAYS` | no | A work item is stale after this many days without a change. Default 7. |
| `STALE_REMINDER_CRON`, `STALE_REMINDER_TZ` | no | When reminders go out: five-field cron in that time zone. Default `0 10 * * 1-5` (weekdays 10:00), `America/Toronto`. |
| `STALE_REMINDER_STATE_GROUPS` | no | Comma-separated Plane state groups that count. Default `unstarted,started`. |
| `QUERY_MCP` | no | `on` turns on work item queries: the local index, `POST /mcp` and `/plane list`. Default off (the index tables are not created, `/mcp` answers 404). See "Work item queries". |
| `QUERY_RECONCILE_SECONDS` | no | How often the index looks for deleted work items (a `fields=id` sweep). Default 60, at least 10. |
| `QUERY_RECONCILE_MAX_REQUESTS` | no | Plane requests one such round may make; a sweep that needs more continues in the next round. Default 10. |
| `QUERY_REFRESH_SECONDS` | no | How often state and label names and module membership are refreshed and new projects are loaded. Default 1800, at least 60. |
| `QUERY_BUDGET_PER_MINUTE` | no | Plane requests (bot key) the index may make per minute in total. Default 20 of Plane's 60. |
| `QUERY_RATE_PER_MINUTE` | no | Queries per person per minute (MCP tool calls; `/plane list` separately). Default 30. |
| `QUERY_COMMENTS_PER_MINUTE` | no | Live comment reads (`plane_show`) per person per minute. Default 5; `0` never reads comments. |
| `QUERY_COMMENTS_TOTAL_PER_MINUTE` | no | Live comment reads of everyone together per minute (they use the bot key). Default 20. |
| `LOG_LEVEL` | no | Default `INFO`. Avoid `DEBUG` in production: Slack payloads, including a token pasted into the connect modal, are then logged. |

The service exits at start-up with a message naming any missing or invalid variable.

Endpoints: `POST /slack/events` (events, interactivity, slash command, option loads), `POST /plane/webhook`, `GET /healthz`, with `POCKYMOE_FEED_TOKEN` set `GET /pockymoe/feed` and `GET /pockymoe/feed/latest`, with `GITHUB_WEBHOOK_SECRET` set `POST /github/webhook`, and with `QUERY_MCP=on` `POST /mcp`.

```
docker build -t plane-slack-bridge .
docker run -p 8080:8080 -v bridge-data:/data --env-file bridge.env plane-slack-bridge
```

## Pockymoe event feed

With `POCKYMOE_FEED_TOKEN` set, every Plane work item and comment webhook the bridge receives is also written to an event log in `bridge.db`, and `GET /pockymoe/feed?after=<cursor>&wait=<seconds>&limit=<n>` (header `Authorization: Bearer <token>`) serves it. The Pockymoe plugin long-polls it from a machine behind NAT and sends matching work items to agent threads. The exact contract is [FEED.md](FEED.md).

- Off by default. Without the token the feed's tables are not even created, no worker runs and the routes answer 404 like any unknown path. Turning it on later adds three tables (`feed_events`, `feed_pending`, `feed_meta`) to the existing database at start-up; turning it off leaves them unused.
- A delivery is stored (`feed_pending`) before Plane gets its 200, then enriched by its own worker, separate from the Slack worker, so a slow Plane never delays Slack and a restart never loses an event. Events keep the order Plane delivered them in.
- Enrichment uses the same cached lookups as the Slack side (`CACHE_TTL_SECONDS`) and the 60 s work item cache. Extra Plane requests: none for work item events while the caches are warm, at most one per comment event, one per parent change. A rate limit is waited out for at most 30 s; after 3 failed attempts the event is written with `"enrichment": "partial"` (the payload's own values, lookups `null`) instead of being dropped.
- Events the bridge itself caused for a Slack user carry `"origin": "slack"` (rules can ignore them).
- Limits: `wait` at most 50 s, `limit` at most 100 events, 20 requests waiting at once (then `429`), 30 failed authentications per client per minute (then `429` for a minute). Retention: at least 14 days and at least the newest 20 000 events, pruned hourly. Waiting requests are released at once on shutdown.
- To rotate the token: set a new value, redeploy, then run the plugin's `connect` with it.

## Bug triage with Pockymoe

People report bugs and feature requests where they already talk, by addressing the app in a triage channel. Pockymoe (through the event feed) triages each report and creates the work item; the bridge then answers in Slack. The bridge never runs agents and Pockymoe never holds Slack credentials.

How to report:

- `@Plane [bug] export to CSV hangs on large projects` reports a bug, `@Plane [feature] export to Parquet` asks for a feature. Both the mention and the tag are needed (the tag in any case, anywhere in the message); a thread reply works too and starts a report in that thread, unless the thread already has one (then it is a follow-up).
- To add to a report (more detail, a question, "still happening"), just reply in the report's thread: once the work item exists the thread is synced, so replies become comments on it. A tagged `@Plane [bug] …` reply there does not start a second report (one thread, one work item).
- Optional follow-ups (`TRIAGE_FOLLOWUPS=on`, default off): a reply in the report's thread that mentions the app (`@Plane it also fails on Firefox`, no tag needed) is also a follow-up for Pockymoe, which answers it with a comment on the work item. With the setting off, such a reply is ignored by triage (no reaction, no event) and syncs like any other reply.
- Without the mention nothing happens: `[bug]` alone and ordinary chat are left alone, and so is `@Plane` without a tag outside a report's thread.

What happens:

1. The bridge reacts at once with :eyes: (`TRIAGE_SEEN_EMOJI`) as the app, records the report (or follow-up) and, with `POCKYMOE_FEED_TOKEN` set, adds a `slack.report` event to the feed ([FEED.md](FEED.md), revision 5): trigger (`bug`, `feature` or `followup`), channel, message ts, permalink, reporter (and their Plane member when mapped), the text as plain text (at most 8000 characters) and a `ref`; a follow-up also names its report and that report's work item (`null` until it exists).
2. Pockymoe's triage thread gets each one as a task. For a report it decides project and assignee and creates the work item as the bot with `external_source = "slack"` and `external_id` = the `ref` without `slack:`. For a follow-up it answers with a comment on the report's work item.
3. When Plane reports that work item (webhook; a sweep every `TRIAGE_LINK_CHECK_SECONDS` catches a missed one), the bridge posts the work item card in the report's thread, links the thread to the item with thread sync on (replies become comments and back, as with **Link work item**) and replaces :eyes: with :memo: (`TRIAGE_RECORDED_EMOJI`). This happens once per report.
4. Follow-ups only (`TRIAGE_FOLLOWUPS=on`): when the bot (or a member in `TRIAGE_LINK_CREATORS`) comments on that work item, every follow-up of the report recorded before the comment gets :memo: instead of :eyes:, provided the thread is linked to that work item with sync on (so the answer, which reaches the thread through thread sync, shows there; a sweep that finds a missed comment posts it there first). Comments by other people, comments mirrored from Slack (including the follow-up itself) and comments the bot wrote for a Slack user do not count. The sweep also checks the comments of up to 10 work items (taking turns) with follow-ups from the last 7 days still waiting.

What counts: one report or follow-up per message (Slack sends a mention twice, as `app_mention` and `message`; that is still one), from people of this Slack workspace only (bots and apps, including this one, are ignored, and so are people from other teams in a Slack Connect channel unless `TRIAGE_ALLOW_EXTERNAL=on`); an edit within 10 minutes of posting that adds the missing tag or mention makes the message a report (still only once), a later edit never does; a tag or mention inside `code`, a code block or a quote (`>` line, `>>>` block) does not count; with both tags, the first one decides. Beyond `TRIAGE_REPORTER_LIMIT` reports and follow-ups per person (5) or `TRIAGE_CHANNEL_LIMIT` per channel (30) in an hour, they are dropped and only logged. Reports and follow-ups are kept 30 days; after that a mention in an old report's thread is nothing.

Who can answer: only a work item created by the bridge's own Plane bot (or by a member in `TRIAGE_LINK_CREATORS`; for an `external_id` set later, the member who set it) is posted back, and only if it names a report the bridge recorded (not a follow-up). Pockymoe should therefore create work items with the bridge's Plane key, or have its own key's member listed. Without this, any Plane member could make the bridge post into, and sync comments with, a thread they cannot see. If someone already linked the thread to another work item by hand, that link stays and no card is posted (the reaction still changes).

The feed event says whether the channel is private (`slack.isPrivate`), so Pockymoe can keep a private channel's report text out of public places.

Setup:

- Turn triage on per channel: list channel ids in `TRIAGE_CHANNELS` (channel details → bottom of the About tab), or as a Plane workspace admin use **Bug triage → Turn on in a channel** on the Home tab. The app posts a short note in the channel, which also checks that it is a member (`/invite @Plane` first). Channels from `TRIAGE_CHANNELS` can only be turned off by changing the variable.
- The app needs the triage scopes and the `app_mention` event (see "Slack setup"). Without the Pockymoe feed the reactions and link-back still work, but nothing reaches Pockymoe.
- Costs: per report or follow-up, `users.info` for the reporter (cached), `conversations.info` once per channel, `chat.getPermalink`, up to three reactions; in Plane, one workspace member lookup (cached) and, for a follow-up of a linked report, one work item lookup (cached). The sweep reads the 100 newest work items of each project (at most 20) only while a report from the last 7 days is still unlinked, and the comments of at most 10 work items only while a follow-up from the last 7 days waits for an answer.

## Nightly digest

A Plane workspace admin can add a digest to any project notification (Home tab → **Add project notification**, or **Edit** on an existing one): tick **Post a digest of unfinished work items**, then adjust:

- **Schedule**: five-field cron (`minute hour day-of-month month day-of-week`; `*`, lists, ranges, steps and `MON`–`SUN`, `JAN`–`DEC`), read in the **time zone** (an IANA name). Default `0 22 * * *` in `America/Toronto`, every day at 22:00, following daylight saving time.
- **State groups** that count as unfinished. Default backlog, unstarted and started.
- **Notify the channel**: starts the message with `@channel`. Default off.
- **At most** this many items (1–50, default 20); the message says how many more there are.

The digest is one message in the mapping's channel listing each work item's identifier (linked), title, state, assignees and age in days, started items first, then by priority and age. It is off unless ticked; turning it on (or changing its schedule) counts from that moment, so a time already past today is not sent at once. A scheduled time missed because the bridge was down is sent when it is back within 2 hours, otherwise skipped. Each digest reads the project's work items (up to 10 Plane requests of 100 items, stopping at the first finished one).

## Stale reminders

With `STALE_REMINDERS=on`, at each time `STALE_REMINDER_CRON` names (default weekdays at 10:00 `America/Toronto`), every work item in the `STALE_REMINDER_STATE_GROUPS` (default unstarted and started) that has not changed for `STALE_REMINDER_DAYS` (default 7) is reminded to its assignees: one DM per person listing their stale items (at most 20). Only people who are still members of the item's project and are mapped to a Slack user who turned **Personal notifications** on get one; others are skipped. A person is reminded about the same work item at most once per 7 days (recorded in `bridge.db`). Any change to the item in Plane resets its clock. Off by default; there is no Home tab control. A run reads at most 30 pages of work items (all projects together) and pauses 3 seconds between projects, so it spreads its Plane requests over about a minute.

Digests and reminders assume **one** running bridge per `bridge.db` (one Railway replica on one volume). A second replica would keep its own state and send everything twice. When clocks fall back, a local time that happens twice is sent once.

## Work item queries

Plane CE v1.5.1's public API ignores list filters, so finding "everything started in CLOUD assigned to me with label Bug" means downloading whole projects through a 60-requests-per-minute key. With `QUERY_MCP=on` the bridge keeps a copy of the work items of every project its bot is a member of in `bridge.db` and answers filtered queries from it, for people in Slack and for coding agents, whether or not they run Pockymoe.

### Filters

The same in Slack and over MCP. Filters combine with AND; several values of one filter with OR (except `label_all`).

| Filter | Values |
| --- | --- |
| `project` | identifiers (`CLOUD`) or names; default every project you can see |
| `state` | state names, any case (`"In Review"`) |
| `state_group` (Slack: `group`) | `backlog`, `unstarted`, `started`, `completed`, `cancelled` |
| `assignee` | a name, an email, `me`, or `none` (unassigned) |
| `label`, `label_all`, `label_none` | has any of / all of / none of these labels |
| `module` | module names |
| `parent` | direct children of an item (`CLOUD-12`), or `none` for top-level items |
| `children_of` | all descendants of an item |
| `priority` | `urgent`, `high`, `medium`, `low`, `none` |
| `text` | text in the title or the description excerpt (in Slack: any words without `key:`) |
| `updated_since` (Slack: `updated`) | a date (`2026-11-30`) or an age (`30m`, `12h`, `3d`, `2w`) |
| `created_by` | a name, an email or `me` |
| `limit` | rows to show: MCP default 50, at most 200; Slack default 20, at most 50 |

Rows: `IDENT | title | State (group) | assignees | labels | parent`, started items first, then unstarted, backlog, completed, cancelled, each by priority and most recently updated; then `N matching, M shown` and whether the list was truncated. `|` inside a title is shown as `¦`.

### In Slack

`/plane list project:CLOUD state:started assignee:me label:Bug` answers only to you, with the rows linked to Plane. Values with spaces go in quotes (`state:"In Review"`), several values are comma-separated (`label:Bug,Infra`). You need to be connected to a Plane member (see "Who is who").

### MCP (Claude Code, Codex, other clients)

`POST https://<bridge>/mcp` is a remote MCP server (Streamable HTTP, JSON responses, no sessions) with two read-only tools:

- `plane_query`: the filters above.
- `plane_show` (`identifier`): one item's fields, parent and children, modules, a plain-text description excerpt (at most 2000 characters), and its last 5 comments, read live from Plane (cached 60 s; at most `QUERY_COMMENTS_PER_MINUTE` live reads per person and `QUERY_COMMENTS_TOTAL_PER_MINUTE` for everyone together, otherwise the answer says the comments were skipped).

It authenticates with **the person's own Plane API key**, the same one the official Plane MCP server is configured with (Plane → Profile settings → Personal access tokens), as `Authorization: Bearer <key>` or `X-API-Key: <key>`. Nothing has to be registered in the bridge.

Claude Code:

```
claude mcp add --transport http plane-query https://<bridge>/mcp --header "Authorization: Bearer $PLANE_API_KEY"
```

Codex (`~/.codex/config.toml`), with the key in the environment variable `PLANE_API_KEY`:

```toml
[mcp_servers.plane-query]
url = "https://<bridge>/mcp"
bearer_token_env_var = "PLANE_API_KEY"
```

How the key is used:

- The bridge checks it once with `GET /api/v1/users/me/`, sent with that key to `PLANE_API_URL`, and requires the user to be an active member of the workspace. The answer is remembered for 5 minutes (a refused key for 1 minute), in memory, under an HMAC of the key with a random per-process salt. So a key revoked in Plane, or a person removed from the workspace, keeps working here for up to 5 more minutes (removal from a project takes effect within `CACHE_TTL_SECONDS`).
- The key itself is never stored (not in `bridge.db`, not on disk), never logged, and sent nowhere else. Queries are answered from the index; Plane reads (comments) use the bridge's bot key.
- Every failure is the same `401`, whether the key is unknown, revoked, or belongs to someone outside the workspace. After 30 failures per minute from one client address, that address gets `429` for a minute. The address is the last `X-Forwarded-For` entry for requests through Railway's public edge, and the peer address for requests over the private network (IPv6 `fc00::/7`), where the header could be forged. After 300 failures per minute in total, keys that were not verified recently get `429` for a minute too; people whose key was verified in the last 5 minutes are not affected. If Plane cannot be asked, the answer is `503`, not `401`.
- Requests with an `Origin` header (browsers) are refused, bodies are limited to 64 KB, and there are no write tools. Tool calls are limited to `QUERY_RATE_PER_MINUTE` per person (`429` with `Retry-After`).

Output marks Plane text as untrusted: every answer starts with a note that titles, names, descriptions and comments are data written by Plane users, and long text (descriptions, comments) is fenced between `<<<BEGIN UNTRUSTED PLANE TEXT <nonce>>>>` and `<<<END UNTRUSTED PLANE TEXT <nonce>>>>`, with a random nonce per answer (named in its first line), so the text cannot close the fence itself. Answers never contain email addresses. In Slack, Plane text is escaped, so it cannot mention anyone or form links.

### Who sees what

- A person sees the projects whose Plane membership includes them (project members, re-read every `CACHE_TTL_SECONDS`), among the projects the bot is a member of. Over MCP the person is the owner of the key; in Slack, the Plane member their Slack account is connected to.
- **Guests** (role Guest in a project) see only the work items of that project they created themselves, which is Plane CE's default for guests; they do not see items they are only assigned to, nor the comments of other items. An item they cannot see answers "not found", the same as an item that does not exist. Workspace guests cannot filter by email, and a name or module that matches nothing simply gives no rows (members get an error naming the typo), so guests cannot probe who or what exists.
- Workspace admins see only projects they are members of, as in Plane's own lists.
- A project the bot can no longer read (removed, archived) is dropped from the index at once and left out for one `QUERY_REFRESH_SECONDS` interval; other projects keep answering.

### How the index stays current

- **Webhooks:** every work item webhook is applied to the index in the webhook request itself (local only, no Plane request), so changes show within a second. Intake items, archived and draft items are not indexed.
- **Deletions** (Plane sends no webhook): every `QUERY_RECONCILE_SECONDS` (60) a round of at most `QUERY_RECONCILE_MAX_REQUESTS` (10) requests pages each project's work item ids (`fields=id,updated_at`, 100 per request). A sweep that does not fit in a round continues in the next. An item is dropped when two complete sweeps in a row did not list it: Plane pages by offset, so a single sweep can skip an item when others are deleted meanwhile. A project with more than 20 000 items is not checked for deletions. The same sweep notices items that changed while a webhook was missed and re-reads them one by one (more than 30: the whole project is read again). A 429 pauses the sweep for the time Plane asks.
- **Refresh:** at start and every `QUERY_REFRESH_SECONDS` (30 min): new projects are read in full (pages of 100 with states, labels and assignees; the position is stored after every page, so a restart continues where it stopped), state and label names are updated, and module membership is re-read (one request per module). Module changes made in between also arrive by webhook.
- All index requests share the `QUERY_BUDGET_PER_MINUTE` budget (20 of the bot key's 60 per minute) and run in background tasks, never in the webhook or Slack request path. For a workspace of 3 projects under 100 items each, the steady state is 3 requests per minute plus one refresh of a few requests per module every 30 minutes.
- While a project's first full sync is running, its answers say that results may be incomplete.
- Three tables are added to `bridge.db` when the feature is first turned on (`query_items`, `query_modules`, `query_sync`); turning it off leaves them unused. A deleted work item stays visible in answers until the second complete sweep after its deletion (normally about two minutes).

## GitHub

Plane Community Edition has no GitHub integration. With `GITHUB_WEBHOOK_SECRET` set, the bridge receives GitHub's `pull_request` webhooks and, for every work item a pull request references, keeps one link on the item and moves its state as the PR progresses.

### Setup

1. Pick a random secret (`python -c "import secrets; print(secrets.token_urlsafe(32))"`), set it as `GITHUB_WEBHOOK_SECRET` and redeploy.
2. In GitHub, add a webhook at the organisation (Settings → Webhooks, covers every repository) or on single repositories (Settings → Webhooks):
   - Payload URL `https://<bridge>/github/webhook`
   - Content type **application/json** (the form-encoded type is not accepted)
   - Secret: the same value
   - Events: **Let me select individual events** → **Pull requests** only. Other events are answered and ignored.
3. GitHub sends a `ping` at once; the bridge answers it (Recent Deliveries shows 200).
4. Optionally restrict repositories with `GITHUB_REPOS`, and set `GITHUB_DONE_BRANCHES` (below).

The bridge verifies `X-Hub-Signature-256` over the raw body (constant time; 401 otherwise), ignores a delivery id it has already seen (`X-GitHub-Delivery`), answers at once and does the work afterwards. It never calls GitHub: it needs no GitHub token.

### References

Identifiers are `PROJECT-123` for projects the bot is a member of, in any case, as whole words (`CLOUD-12` matches in `fix(CLOUD-12)`, `cloud-12-fix-login`, `feature/cloud-12_fix`; not in `XCLOUD-12` or `CLOUD-12a`). References to projects or items that do not exist are ignored silently.

| Where | Example | Effect |
| --- | --- | --- |
| PR title | `feat(api): login retries (CLOUD-428)` | link + state |
| head branch | `cloud-428-login-retries` | link + state |
| body, after a closing keyword | `Fixes CLOUD-428`, `closes: CLOUD-9`, `Resolved CLOUD-3` | link + state |
| body, anything else | `Refs CLOUD-12`, `part of CLOUD-12`, `related to CLOUD-12`, bare `CLOUD-12` | link only |

Closing keywords are GitHub's: close, closes, closed, fix, fixes, fixed, resolve, resolves, resolved, optionally followed by a colon. As on GitHub, a keyword applies to the one reference right after it: `Fixes CLOUD-1, CLOUD-2` closes CLOUD-1 and only links CLOUD-2; write `Fixes CLOUD-1, fixes CLOUD-2`.

The PR is re-read on every event, including `edited`. A reference that is no longer in the PR stops driving the state and **its link is removed** (the usual reason is a typo; the item's state is left where it is). An item that moves from title to a plain body mention keeps its link and stops driving the state.

### Links

Each referenced item gets exactly one link per pull request: the PR URL, titled `PR #527 · <PR title> · <status>` with status `draft`, `open`, `merged` or `closed`, updated as the PR changes. Re-processing the same event, or a link that already exists with that URL never adds a second one. A link deleted by hand in Plane comes back with the PR's next event while the PR still references the item.

### State rules

For closing references:

| Pull request event | Target state |
| --- | --- |
| opened or reopened as draft, converted to draft | `GITHUB_STATE_DRAFT` (In Progress) |
| opened or reopened ready, ready for review, review requested | `GITHUB_STATE_READY` (In Review if the project has it, else In Progress) |
| merged into a done branch | `GITHUB_STATE_MERGED` (the project's completed state, "Done") |
| merged into another branch | no change (the link says "merged") |
| closed without merging | no change, except as below |
| edited | the rule for the PR's current status, only for references that are new (or newly closing) |

- **Forward only**: backlog/unstarted → started → In Review → completed. Nothing ever moves back, and an item that is completed or cancelled is never touched. Intake items are not touched.
- **A human wins**: if someone moved the item after the bridge's last automatic change, later non-merge events leave it alone. A merge into a done branch still completes it.
- **Several pull requests**: the item is completed only when no PR into a done branch that references it is still open. When the last such PR merges, the item completes; when it is closed without merging but an earlier one into a done branch had merged, the item completes then. PRs into other branches neither complete the item nor hold it back. An item whose only remaining PR targets a non-done branch (for example a stacked PR into a feature branch) is moved to In Progress / In Review by that PR but is completed only when a PR into a done branch that references it merges, so put the identifier on the final PR too (title or branch).
- State names are resolved per project from the cached state list. A project without a suitable state logs a warning once and is skipped.

**Done branches.** By default a merge counts only into the repository's default branch, read from `repository.default_branch` of each webhook (so a changed default branch takes effect with the next event). `GITHUB_DONE_BRANCHES` overrides that per repository. Entries are separated by spaces; each is `owner/repo=pattern` with several glob patterns separated by `:`, plus an optional `*=pattern` for every repository without an entry. Spaces and `:` cannot occur in git branch names or GitHub repository names, so the format is unambiguous. Examples:

```
GITHUB_DONE_BRANCHES=acme/platform=dev
GITHUB_DONE_BRANCHES=acme/platform=dev:hotfix/* *=main:release/*
```

The first changes nothing for other repositories (they keep their default branch); in the second, every other repository counts `main` and `release/*`, not its default branch. A malformed value stops start-up with a message.

### In Slack and the feed

The bridge writes state changes with the bot account. Linked threads and project channels show them through the normal Plane webhook, once, with GitHub named as the cause: `State changed from *In Progress* to *In Review* by GitHub (org/repo#12 ready for review)`. In the Pockymoe feed these events have `"origin": "github"` (FEED.md, revision 3). Link changes send no Plane webhook, so they appear in neither.

### Limits

- Only `pull_request` events are used: no commits, pushes, reviews or checks. Events for a PR that happened before the integration was on are unknown to it.
- A webhook older than the newest one applied for the same PR (by `pull_request.updated_at`) is ignored, so a late redelivery cannot undo a merge.
- Work is queued in memory: a delivery acknowledged right before a restart can be lost. A redelivery from GitHub that carries the same delivery id is ignored as a duplicate; to replay, edit the PR: an `edited` event re-reads its references and links, and applies the state rule to references the bridge has not seen as closing before.
- Every event costs one Plane request per referenced item (fresh state), plus link writes when the title changes and one request for a state change.
- Only projects the bot is a member of are recognised.

## Plane setup

1. Create a dedicated user for the bridge (for example `plane-slack-bot@…`) and invite it to the workspace as **Admin**. Access requests need Admin: Plane lets only workspace admins create invitations. Everything else should work with **Member** going by the permission classes in the source, but that was not tested.
2. Add the bot to every project the bridge should serve, as project **Admin** (it needs to edit and delete comments it wrote). Projects it is not a member of do not appear in Slack.
3. Sign in as the bot and create an API token (Profile settings → Personal access tokens). That is `PLANE_API_KEY`.
4. As a workspace admin, add a webhook under Workspace settings → Webhooks:
   - URL `https://<bridge>/plane/webhook`
   - Events: **Work items** and **Work item comments**. **Projects** is optional (it only refreshes the cached project list sooner).
   - Copy the secret key shown on creation into `PLANE_WEBHOOK_SECRET`. Plane generates it; you cannot choose it.
5. If the bridge is reached over a private address, Plane refuses the webhook URL unless the host or IP is allowed: set `WEBHOOK_ALLOWED_HOSTS` or `WEBHOOK_ALLOWED_IPS` on Plane's `api` and `worker` services. The host name must contain a dot (a bare service name such as `bridge` fails Plane's URL validation) and cannot be `localhost` or `127.0.0.1`.
6. To offer "Add as: Intake" for a project, enable Intake in that project's features.

Plane limits each API key to 60 requests per minute (`API_KEY_RATE_LIMIT`). The bridge caches lookups and waits out a 429 for background work; a busy workspace may still want a higher limit for the bot.

## Slack setup

1. In `slack-app-manifest.yaml` replace `__BASE_URL__` (public https URL of the bridge) and `__PLANE_HOST__` (host of `PLANE_BASE_URL`).
2. api.slack.com/apps → Create New App → From a manifest → paste it. The bridge must already be running, because Slack verifies the events URL.
3. Install the app to the workspace. Copy the Bot User OAuth Token (`SLACK_BOT_TOKEN`) and, under Basic Information, the Signing Secret (`SLACK_SIGNING_SECRET`).
4. Invite the app (`/invite @Plane`) to every channel where threads are linked or notifications are posted. It cannot post or see replies elsewhere.
5. Each user opens the app's Home tab once to see their mapping, and optionally connects a personal token or turns on DMs. Someone who is not connected uses **Request access** there. A Plane workspace admin adds project → channel notifications and user mappings there and handles access requests.

Bug triage added scopes and an event to the manifest: `reactions:write`, `app_mentions:read`, `channels:read`, `groups:read` and the `app_mention` bot event. An app installed from an earlier manifest keeps working without them, but triage needs them: paste the new manifest under the app's **App Manifest** page (replace the placeholders again), save, and **reinstall** the app to the workspace when Slack asks (OAuth & Permissions → Reinstall). The bot token normally stays the same; if Slack shows a new Bot User OAuth Token, update `SLACK_BOT_TOKEN`. Digests and stale reminders need nothing new. Work item queries reuse `/plane` and need no new scope; the manifest only changed the command's description and usage hint (`[list <filters> | help]`), which updates when you paste the manifest again (reinstall if Slack asks).

## Known gaps versus the official integration

- No AI agent (`@Plane` assistant).
- **Deletions are not pushed by Plane.** v1.5.1 sends no webhook when a comment or a work item is deleted. A deleted Plane comment disappears from the Slack thread at the next reconcile sweep (default every 5 minutes, for threads with mirrored comments from the last 14 days). A deleted work item leaves its cards and links in Slack.
- **Intake items** take only title, description and priority through the public API. A pending intake item cannot be read back, searched or linked, so its card has only "View in Plane" until Plane reports a change to it. Creating one or accepting it sends no webhook.
- A Plane comment mirrored to Slack is posted by the app with the author's name in the text, not under the author's Slack identity. A comment that came from Slack and is later edited or deleted in Plane is not changed in Slack (an app cannot edit a user's message).
- Without a personal token, Plane shows the bot as the author of comments, items and field changes; only text carries the "From Slack — name" line.
- One thread links to one work item; linking again re-points the thread. Thread sync covers public and private channels, not DMs. Files in Slack replies are noted, not uploaded. Replies posted by other bots are not mirrored.
- Unfurled cards are refreshed when someone uses their buttons, not when the work item changes elsewhere. Cards posted in linked threads do follow changes.
- Whoever posts a link to a work item the bot can read gets it unfurled; there is no per-viewer check. Search, linking, editing and replying are limited to people who are members of the project in Plane. Anyone in a synced thread can comment through it, whether or not they have a Plane account.
- Slack mentions become Plane mentions only when the mentioned person's Slack email matches a Plane member.
- Plane's webhook reports one delivery per changed field with raw ids; fields the bridge has no wording for are shown as "<Field> changed".

## Tests

```
pip install -r requirements-dev.txt
python -m pytest            # unit tests, no network
```

The end-to-end script (`../scratch/integration/run.sh`) runs the built image against a local Plane instance and a fake Slack Web API server.

## Deploying

The service builds from this directory's `Dockerfile` and listens on `$PORT` (default 8080). On Railway, set the service's root directory to `/slack-bridge`, attach a volume at `DATA_DIR`, and use `/healthz` as the health check path.
