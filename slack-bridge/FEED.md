# Pockymoe event feed: the bridge contract

The Plane-Slack bridge keeps an append-only log of enriched Plane events and
serves it over HTTPS. Pockymoe's Plane plugin runs on a
machine behind NAT, so it long-polls this feed; nothing connects inbound to
the device. This document is the whole contract. Words in capitals (MUST,
SHOULD, MAY) are normative.

## Changes from the original sketch

1. **`head`, `oldest` and `epoch` in every response.** The plugin needs them to
   start at "now" on first connect, to see a gap, and to notice a reset bridge
   database (ids would start again from 1).
2. **`limit=0` is allowed.** It returns no events at once, skips the cursor
   range checks, and is the cheap probe used by `connect` and `status`.
3. **Every event has a `key`,** a stable string that stays the same if the
   same event is served again (after a bridge restart, a replay, or a reset
   cursor). Ids are only positions. The plugin's de-duplication journal and
   the Supervisor's idempotency key are built from `key`.
4. **`changes` is a list,** not one field. Plane sends one webhook per changed
   field. The bridge MAY merge deliveries that arrive within 2 s for the same
   work item and the same actor into one event (one entry per field). Until
   then, a list with one entry is fine.
5. **Errors have fixed codes:** `410 cursor_expired`, `409 cursor_ahead`, `401
   unauthorized`, `400 bad_request`. The plugin acts on the code, not on the text.
6. **New endpoint `GET /pockymoe/feed/latest?identifier=PROJ-12`,** used only by
   the plugin's `test` action to fetch the newest retained event for one work
   item. It is optional; `test` falls back to the plugin's local cache.
7. **The bridge does all enrichment and removes HTML and its own Slack
   attribution prefix.** Every display value is plain text. Raw Plane ids
   appear only in `id` fields.

### Revision 2 (with the bridge implementation, 2026-11-29)

8. **`origin`** (`"plane"` or `"slack"`; revision 3 adds `"github"`) on every event: `"slack"` when the
   bridge itself caused the change on behalf of a Slack user (bot account,
   a comment mirrored from Slack, or a personal-token write the bridge made in
   the last 5 minutes). Rules can ignore these with `match.origins`.
   `comment.viaSlack` is now the same thing for comment events.
9. **`enrichment`** (`"full"` or `"partial"`) and, for partial events,
   **`enrichmentError`**. An enrichment failure no longer drops the event
   (the first version said to skip a comment whose work item cannot be
   fetched): after 3 attempts the event is appended with what the webhook
   payload alone says; see "Partial events".
10. **`cycle`, `modules`, `type`, `estimate_point` changes have `old`/`new`
    `null`** (the bridge has no lookup for them; `modules` keeps `added`/`removed`
    as `[]`).
11. **For comment events, `workItem.createdBy` and `createdAt`** come from the
    newest earlier feed event for the same item (the public API's work item
    view does not carry them), else `null`; `updatedAt` is `null`.
12. **`429 too_many_waiters`** (with `Retry-After: 5`) when 20 requests are
    already waiting, and **`429 rate_limited`** (`Retry-After: 60`) after 30
    failed authentications from one client in a minute. On server shutdown a
    waiting request answers at once with an empty page.

### Revision 3 (GitHub pull requests, 2026-12-01)

13. **`origin` can be `"github"`.** With the bridge's GitHub integration on
    (`GITHUB_WEBHOOK_SECRET`), a `work_item.updated` event whose change is a
    `state` the bridge set because of a pull request (opened, ready for
    review, merged, …) has `"origin": "github"` instead of `"slack"`. The
    `actor` is still the bridge's Plane user, as Plane reports it. Nothing else
    in the event changes; no new event types, no new fields. Links the bridge
    adds to work items for pull requests cause no Plane webhook and so no
    event. With the integration off, no event ever has `"github"`.

    **Compatibility.** `origin` is an open set from now on: a consumer MUST
    accept a value it does not know (not reject the event, page or feed) and
    SHOULD treat it as "caused by an automation, not by a person in Plane",
    which is what `"slack"` already means for loop-avoidance purposes. So a
    consumer that only knows `plane` and `slack` should handle an unknown
    origin like `"slack"` (for example, if its default is to ignore events the
    bridge caused, it ignores these too). A `match.origins` filter matches only
    the values it lists; to react to GitHub-driven state changes, list
    `"github"` explicitly.

### Revision 4 (Slack bug reports, 2026-12-03)

14. **New event type `slack.report`.** In a Slack channel where the bridge's
    bug triage is on (`TRIAGE_CHANNELS`, or turned on by a Plane workspace admin
    on the Home tab), a message from a person that contains `[bug]` (any case)
    or mentions the app becomes one `slack.report` event. It has its own shape
    (see "`slack.report` events" below): no `actor`, `workItem`, `changes` or
    `comment`, but `slack`, `reporter`, `text` and `ref`. Its `origin` is always
    `"slack"`.

    **Compatibility.** `type` is an open set from now on, as `origin` already is:
    a consumer MUST accept an event whose `type` it does not know (skip it, never
    reject the page or the feed) and MUST NOT assume that an event of an unknown
    type has `workItem`. A consumer that only knows revision 3 and skips unknown
    types keeps working unchanged; the `key` of a skipped event still advances
    the cursor. With triage off (no channel), no `slack.report` event is ever
    written.

### Revision 5 (tagged reports and follow-ups, 2026-12-11)

15. **New detection rules for `slack.report`.** A report is now a message that
    mentions the app **and** carries `[bug]` or `[feature]` (`trigger: "bug"` or
    `"feature"`); a tag alone or a mention alone no longer makes a report. A
    thread reply that mentions the app in the thread of a recorded report is a
    **follow-up** of that report, when the bridge's `TRIAGE_FOLLOWUPS` is on
    (default off; follow-ups are optional, since a linked thread already syncs
    its replies to the work item as comments): a `slack.report` event with
    `trigger: "followup"` and a new `followup` object (`parentRef`, `workItem`).
    The revision 4 values `bug_tag` and `mention` are no longer written.
    Follow-ups share the reports' limits and retention. The bridge marks a
    follow-up answered (recorded reaction) when a trusted member comments on the
    report's work item; see "`slack.report` events".

    **Compatibility.** `slack.trigger` is an open set from now on: a consumer
    MUST accept a `slack.report` event whose `trigger` it does not know (not
    reject the event, page or feed) and SHOULD handle it like a report of an
    unknown kind, or skip it. A consumer MUST NOT assume that `followup` is
    present unless `trigger` is `"followup"`, and MUST ignore other fields it does
    not know. Revision 4 consumers that only know `bug_tag` and `mention` and
    accept unknown triggers keep working, but treat follow-ups as new reports
    unless they read `followup`.

## Authentication

- The bridge reads one shared secret from the environment variable
  `POCKYMOE_FEED_TOKEN`, at least 32 random bytes encoded as URL-safe text. If
  it is unset, the feed routes answer `404` (the feature is off).
- Every request carries `Authorization: Bearer <token>`. The bridge compares in
  constant time (`hmac.compare_digest`).
- A missing or wrong token gets `401` with
  `{"error":"unauthorized","message":"…"}` and a `WWW-Authenticate: Bearer`
  header. The bridge never logs the header value. After 30 failed attempts in
  a minute from one client (the rightmost `X-Forwarded-For` entry, which
  Railway's proxy adds, else the peer address) every request from that client
  gets `429 {"error":"rate_limited"}` with `Retry-After: 60` for the rest of
  the minute, including one with the right token.
- The plugin treats `401` as a configuration error. It stops polling until the
  owner runs `connect` again (status `needs_reauth`). Rotating the token means:
  set the new value on the bridge, then run `connect` with it.

## `GET {feedUrl}/pockymoe/feed`

`feedUrl` is the bridge's public origin, for example
`https://plane-slack-bridge.up.railway.app`, with no trailing slash. The plugin
adds `/pockymoe/feed`.

### Query parameters

| Name | Type | Default | Rules |
| --- | --- | --- | --- |
| `after` | integer ≥ 0 | required | Return events with `id > after`. |
| `wait` | integer seconds | `0` | Clamped to `0..50`. If no event with `id > after` exists, hold the request open until one is appended or `wait` expires. |
| `limit` | integer | `50` | Clamped to `0..100`. `0` returns no events at once, ignores `wait` and skips the out-of-range checks below (a pure probe: `after=0&limit=0`). |

A missing or non-integer `after`, `wait` or `limit` gets `400
{"error":"bad_request","message":"…"}`.

### Response `200`

`Content-Type: application/json; charset=utf-8`, `Cache-Control: no-store`.

```json
{
  "events": [ /* Event objects, ascending id, at most `limit` */ ],
  "cursor": 1289,
  "head": 1290,
  "oldest": 1,
  "epoch": "2026-11-29T18:00:00Z-6f1c",
  "more": true
}
```

| Field | Meaning |
| --- | --- |
| `cursor` | The id of the last event in `events`, or `after` when `events` is empty. Pass it as the next `after`. |
| `head` | The largest id in the log, or `0` when the log is empty. |
| `oldest` | The smallest retained id, or `head + 1` when the log is empty. |
| `epoch` | An opaque string created once when the log table is created. It MUST change if the log is recreated (ids start again). |
| `more` | `true` when events with `id > cursor` already exist (the page was cut at `limit`). |

Long-poll rules:

- If events with `id > after` exist, answer at once. Do not wait to fill a page.
- Otherwise wait up to `wait` seconds. When an event is appended, answer within
  1 s. A process-local `asyncio.Condition` set after the database commit is
  enough while the bridge runs as one replica.
- When `wait` expires, answer `200` with `events: []` and `cursor = after`.
- Ids MUST be assigned in commit order and never reused within an epoch, for
  example an SQLite `INTEGER PRIMARY KEY AUTOINCREMENT`. An event becomes
  visible only after its row is committed, so a reader never skips a lower id
  that is committed later. With a single writer this holds trivially.
- Railway's proxy allows long requests, but the bridge SHOULD send the response
  headers only when the body is ready. The plugin uses a client timeout of
  `wait + 15` s.
- At most 20 requests wait at once; another one that would wait gets `429
  {"error":"too_many_waiters"}` with `Retry-After: 5` (a request that does not
  need to wait is always served). A waiting request holds no database
  connection.
- If the client disconnects while waiting, the wait ends at once (the status
  sent, 499, is never seen by anyone).
- When the bridge shuts down, waiting requests answer at once with an empty
  page (`events: []`, `cursor = after`).

### Out-of-range `after`

| Case | Response | Plugin behaviour |
| --- | --- | --- |
| `after < oldest - 1` (events after it were pruned) | `410 {"error":"cursor_expired","oldest":N,"head":M,"epoch":"…"}` | Records a gap warning in `status` and continues from `oldest - 1`. Its journal stops duplicates. |
| `after > head` (the log was recreated, or the plugin talks to another bridge) | `409 {"error":"cursor_ahead","oldest":N,"head":M,"epoch":"…"}` | Records a warning and continues from `oldest - 1`. |

The plugin also compares `epoch` with the stored value. If it changes, the
plugin continues from `oldest - 1`, as for `cursor_ahead`.

### Other errors

`429` (with `Retry-After`; codes `too_many_waiters`, `rate_limited`) and
`5xx` are transient. The plugin retries on the
next scheduled run and shows `transient` in `status`. Error bodies MUST NOT
contain the token or Plane API keys.

## `GET {feedUrl}/pockymoe/feed/latest?identifier=PROJ-12`

Uses the same authentication. The identifier is matched case-insensitively.
The response is `200 {"event": Event}` with the newest retained event for that
work item (of any type), or `404 {"error":"not_found"}`.

## Retention

- Keep every event for at least **14 days** and at least the newest **20 000**
  events. Prune whatever falls outside both limits, at most once per hour, for
  example in the existing `housekeeping` loop.
- Retention MUST NOT depend on whether anyone has read the events. There is no
  server-side consumer state.

## Which Plane deliveries become events

Append an event after the bridge has verified the signature and de-duplicated
by `X-Plane-Delivery` (as it does today), independently of the Slack handling:

| Plane `event` / `action` | Feed `type` | Notes |
| --- | --- | --- |
| `issue` / `created` | `work_item.created` | |
| `issue` / `updated` | `work_item.updated` | Skip the fields in `SILENT_FIELDS` except `description_html`, which becomes `description` (see below). Skip a delivery with no `activity.field`. |
| `issue_comment` / `created` | `comment.created` | Include comments the bridge itself created from Slack, with `origin: "slack"` and `comment.viaSlack: true`. |
| `issue_comment` / `updated` | `comment.updated` | Only when `activity.field` is empty or `comment_html`. |

Plane sends no webhook for deletions, so the feed has no delete events.

`key` = `"plane:" + X-Plane-Delivery`. If several deliveries are merged into
one event, use the first delivery's id. If there is no `X-Plane-Delivery`, use
`"sha256:" + hex(sha256(raw body))`, as the existing de-duplication does.

`slack.report` events are not Plane deliveries: the bridge appends one when it
records a report (see below), with `key` = `"slack.report:" + ref`.

## Event object

This is the shape of the four Plane event types (`slack.report` has its own,
below). Every field shown is always present. Use `null` for an unknown scalar and `[]`
for an empty list. All strings are plain text. Times are RFC 3339 UTC with a
`Z` suffix.

```json
{
  "id": 1289,
  "key": "plane:5b0e8a4e-7d43-4f43-9a9e-0a3c1f6c2d11",
  "type": "work_item.updated",
  "occurredAt": "2026-11-29T18:03:12Z",
  "actor": {"id": "…uuid…", "name": "Ada Lovelace", "email": "ada@example.com"},
  "origin": "plane",
  "enrichment": "full",
  "workItem": {
    "id": "…uuid…",
    "sequenceId": 12,
    "identifier": "PROJ-12",
    "url": "https://plane.example.com/acme/browse/PROJ-12/",
    "title": "Crash when saving a draft",
    "description": "Steps: open a draft, press save …",
    "descriptionTruncated": false,
    "priority": "high",
    "state": {"id": "…uuid…", "name": "In Progress", "group": "started"},
    "labels": [{"id": "…uuid…", "name": "bug"}],
    "assignees": [{"id": "…uuid…", "name": "Grace Hopper", "email": "grace@example.com"}],
    "project": {"id": "…uuid…", "identifier": "PROJ", "name": "Project"},
    "createdBy": {"id": "…uuid…", "name": "Ada Lovelace", "email": "ada@example.com"},
    "createdAt": "2026-11-28T09:00:00Z",
    "updatedAt": "2026-11-29T18:03:12Z",
    "isIntake": false
  },
  "changes": [
    {
      "field": "labels",
      "old": ["bug"],
      "new": ["bug", "agent"],
      "added": ["agent"],
      "removed": []
    }
  ],
  "comment": null
}
```

### Field rules

- `type`: one of `work_item.created`, `work_item.updated`, `comment.created`,
  `comment.updated`, or `slack.report` (revision 4, its own shape below; revision 5 adds follow-ups).
  Consumers MUST skip types they do not know.
- `origin`: `"github"` if the bridge made this state change for a GitHub pull
  request (see revision 3), else `"slack"` if the bridge caused this change for
  a Slack user, else `"plane"`. Consumers MUST accept values they do not know
  and SHOULD treat them like `"slack"`. `"github"` is recognised by: the event
  is a `state` change, the actor is the bridge's Plane user, and the bridge
  recorded (in `bridge.db`, so it survives a restart) that it set this work
  item to this state for a pull request in the last 10 minutes. `"slack"` is
  recognised by: the actor is the bridge's own Plane user
  (`PLANE_API_KEY`); a comment carries the bridge's
  `external_source: "slack"` / `external_id` or is mapped as Slack-originated;
  or the bridge made this very write (same comment, or same work item and
  field, or the creation of this item) with a user's personal token in the last
  5 minutes. That last record is in memory, so a webhook that arrives after a
  bridge restart may say `"plane"` for a personal-token write.
- `enrichment`: `"full"`, or `"partial"` (see below) with `enrichmentError`, a
  short reason such as `"PlaneError: Plane API 503: …"`.
- `occurredAt`: Plane's `created_at` (created events) or `updated_at` (updated
  events) of the delivery's object, else the time the bridge received it.
- `actor`: the user in `activity.actor`. `name` is `user_name()` as in
  `plane_client.py`; `email` comes from workspace members, or `null`. For text
  the bot posted for a Slack user, `name` is `"<Slack name> (via Slack)"`, as
  `_author()` does today.
- `workItem` is the state when the bridge received the delivery (`view_from`
  on the delivery's `data`), not the current state.
  - `identifier` is `PROJECT-SEQ`; `url` is `IssueView.url` (the intake URL for
    intake items).
  - `title`: at most 300 characters.
  - `description`: `description_html` converted to plain text (block elements
    become newlines; mentions become `@Name`; images and attachments become
    `[image]` or `[file: name]`), whitespace runs collapsed, at most **4000**
    characters. `descriptionTruncated` says whether it was cut. Remove the
    bridge's own `From Slack — …` attribution line.
  - `priority`: one of `urgent`, `high`, `medium`, `low`, `none`.
  - `state.group`: one of `backlog`, `unstarted`, `started`, `completed`,
    `cancelled`, `triage`.
  - `labels[].name` and `assignees[].name`: at most 100 characters each.
    `assignees[].email` comes from workspace members (or `null`).
  - `createdBy`: from `data.created_by`, resolved like `actor`.
- `changes`: `[]` for anything other than `work_item.updated`. Each entry:
  - `field`: the name normalized as in `FIELD_ALIASES`, with two renames:
    `name` becomes `title` and `description_html` becomes `description`.
    Expected values: `title`, `description`, `state`, `priority`, `labels`,
    `assignees`, `start_date`, `target_date`, `parent`, `cycle`, `modules`,
    `estimate_point`, `type`. Others pass through as Plane names them.
  - `old`, `new`: display values. A state is its name, a priority its value, a
    date `YYYY-MM-DD`, a parent its identifier. For `labels`, `assignees` and
    `modules` they are lists of names. They are `null` when unknown or empty,
    and **always `null` for `description`** (the new text is in
    `workItem.description`). Strings are at most 300 characters.
  - `added`, `removed`: only for list fields (`labels`, `assignees`,
    `modules`), as lists of names. For `assignees` there are also
    `addedEmails` and `removedEmails` (lists of emails; leave out members with
    no email).
- `comment`: `null` for work item events. For comment events:

```json
{
  "id": "…uuid…",
  "text": "Plain text of comment_html, at most 4000 characters",
  "textTruncated": false,
  "author": {"id": "…", "name": "…", "email": "…"},
  "createdAt": "2026-11-29T18:03:12Z",
  "viaSlack": false
}
```

  `author` is the comment's author, not the editor, as in `comment_updated`.
  `viaSlack` equals `origin == "slack"`.
  For comment events, `workItem` is the item the comment belongs to (fetched
  with `get_issue`, through the bridge's 60 s work item cache); its `createdBy`
  and `createdAt` come from the newest earlier feed event for that item, else
  `null`, and `updatedAt` is `null`.
- `changes` for `cycle`, `modules`, `type` and `estimate_point` have `old` and
  `new` `null` (no lookup); `modules` has `added: []`, `removed: []`.

### Partial events

Enrichment needs Plane lookups (projects, states, labels, members, and for
comments the work item). They come from the bridge's caches; a rate limit is
waited out for at most 30 s per lookup. If enrichment fails 3 times (5 s and
20 s apart), the event is appended anyway, in order, with
`"enrichment": "partial"`:

- Filled from the webhook payload: `key`, `type`, `occurredAt`, `actor`, and for
  work item events `workItem.id`, `sequenceId`, `title`, `description`,
  `priority`, `state`, `labels`, `assignees` (Plane expands them in the
  payload), `project.id`, `createdBy.id`, `createdAt`, `updatedAt`; for
  comment events `workItem.id`, `project.id` and the whole `comment`.
- `null`: `workItem.identifier`, `workItem.url`, `project.identifier`,
  `project.name`, `createdBy.name`/`email`; for comment events every other
  `workItem` scalar (lists are `[]`).
- `changes[0]` keeps `field`; `old`/`new` are filled only for `title`,
  `priority`, `start_date` and `target_date` (raw values), else `null`.
- `origin` is `"github"` as for full events (that check needs no Plane
  lookup); otherwise `"slack"` only when the actor is the bridge's Plane user or
  the comment carries the bridge's external id.

A rule that tests projects or labels by name will not match a partial event
whose values are `null`; the plugin's data block says the event is partial.

## `slack.report` events

```json
{
  "id": 1234,
  "key": "slack.report:T012:C034:1764800000.123456",
  "type": "slack.report",
  "occurredAt": "2025-12-03T22:13:20Z",
  "origin": "slack",
  "enrichment": "full",
  "slack": {
    "teamId": "T012",
    "channelId": "C034",
    "channelName": "el-agente-benchmark",
    "isPrivate": false,
    "ts": "1764800000.123456",
    "threadTs": null,
    "permalink": "https://acme.slack.com/archives/C034/p1764800000123456",
    "trigger": "bug"
  },
  "reporter": {"slackUserId": "U056", "name": "Varinia", "planeMemberId": null, "email": null},
  "text": "plain text of the message, mrkdwn stripped, at most 8000 characters",
  "ref": "slack:T012:C034:1764800000.123456"
}
```

A follow-up (revision 5) is the same event with `"trigger": "followup"` and one
more field after `ref`:

```json
  "ref": "slack:T012:C034:1764800100.000200",
  "followup": {"parentRef": "slack:T012:C034:1764800000.123456", "workItem": "CLOUD-331"}
```

Every field shown is always present (`null` when unknown); `followup` is
present only when `trigger` is `"followup"`.

- When (revision 5): a message (not from a bot or app) in a
  triage channel that
  - mentions the app and contains `[bug]` or `[feature]` in any case is a
    **report**, `trigger: "bug"` or `"feature"` (the first tag in the message
    decides). Top-level messages and thread replies both count: a tagged,
    mentioning reply in a thread that has no report starts a report there.
  - is a thread reply that mentions the app, in a thread whose root or an
    earlier reply is a recorded report, is a **follow-up** of that report,
    `trigger: "followup"`, with or without a tag (one thread, one work item),
    when `TRIAGE_FOLLOWUPS=on`. With it off (the default) such a reply,
    tagged or not, is nothing: no event, no reaction; a linked thread syncs it
    to the work item as a comment like any reply. Consumers MUST NOT rely on
    receiving follow-ups.

  A tag without a mention, or a mention without a tag outside a report thread,
  is nothing. A tag or mention in a code span, code block or quoted line does
  not count (a `>>>` quote covers the rest of the message). An edit within
  10 minutes of posting counts like the message itself (the mention or tag
  added a moment later; the event carries the edited text, and `occurredAt`
  is still when the message was posted); later edits never count. One event per message: Slack sends a mention as two events
  (`app_mention` and `message`), and these, a retried delivery or a later edit
  of the same message never add another event. The bridge reacts to the message
  with `TRIAGE_SEEN_EMOJI` (default `eyes`) when it records it. No event for
  people of another Slack team (Slack Connect) unless `TRIAGE_ALLOW_EXTERNAL=on`,
  nor past the flood limits (`TRIAGE_REPORTER_LIMIT` per person, default 5, and
  `TRIAGE_CHANNEL_LIMIT` per channel, default 30, per hour; reports and
  follow-ups count together): those messages are dropped without a reaction.
- `slack.trigger`: `bug`, `feature` or `followup` (revision 4 wrote `bug_tag`
  and `mention`). An open set: consumers MUST tolerate values they do not know.
- `followup.parentRef`: the `ref` of the report whose thread the follow-up is
  in. `followup.workItem`: the identifier (`CLOUD-331`) of the work item that
  report is linked to when the follow-up is recorded, `null` if it is not linked
  yet (the consumer may find it later by the report's `ref`).
- `occurredAt`: the message's `ts` as RFC 3339 UTC.
- `slack.threadTs`: the parent's ts when the report is itself a thread reply,
  else `null`. `channelName` (without `#`) needs the `channels:read` /
  `groups:read` scopes and is `null` without them; `permalink` is `null` if
  Slack does not give one.
- `slack.isPrivate` (revision 4, added before any consumer shipped): `true`
  for a private channel, always a boolean. Without the read scopes the bridge
  guesses from the id (`G…` is private, else `false`). A consumer should not
  copy the text of a private channel's report anywhere more public than the
  work item.
- `reporter.name`: the Slack display name. `planeMemberId` and `email` (the
  Plane member's) only when the bridge maps the Slack user to a Plane member
  (see the README, "Who is who"), else `null`.
- `text`: the message as plain text: user, channel and link markup resolved
  (`@Name`, `#channel`, `label (url)`), bold/italic/strike/code/quote markers
  removed, attached files as `[file: name]` lines, at most **8000** characters
  (cut with `…`).
- `enrichment` is always `"full"` for this type.
- `ref`: `"slack:<teamId>:<channelId>:<ts>"`, for a follow-up too (the
  follow-up's own message).

**Linking back.** To answer in Slack, the consumer creates the work item with
`external_source = "slack"` and `external_id = ref` without its `slack:`
prefix (`T012:C034:1764800000.123456`; the bridge also accepts the prefixed
form). On the Plane work item webhook (created, or a later change of
`external_id`/`external_source`), and in a fallback sweep every
`TRIAGE_LINK_CHECK_SECONDS` over the 100 newest work items of each project
while a report from the last 7 days is unlinked, the bridge, once per report:
posts the work item card as a reply in the report's thread (the parent thread
for a reply), links that thread to the item with thread sync on (unless someone
already linked the thread to another item, which is left alone), and replaces
the seen reaction with `TRIAGE_RECORDED_EMOJI` (default `memo`). An
`external_id` that names no report the bridge recorded does nothing.

Only a trusted member can link: the work item's creator (for a later change of
`external_id`/`external_source`, the member who made that change) must be the
bridge's own Plane bot (the `PLANE_API_KEY` user) or be listed in
`TRIAGE_LINK_CREATORS` (Plane member ids or emails). **Pockymoe should create
the work item with the bridge's key, or its own key's member must be listed.**
Anything else is ignored, so a Plane member cannot make the bridge post into,
and sync comments with, a Slack thread they cannot see. The bridge checks the
work item as Plane returns it at that moment, not only the webhook. Reports are
forgotten 30 days after they were made; a work item for an older one is
ignored. The work item's own webhooks become the usual `work_item.*` events.
A work item whose `external_id` names a follow-up links nothing.

**Answering a follow-up.** The consumer answers with a comment on the parent's
work item (`followup.workItem`), made by a trusted member as above (the bot, or
`TRIAGE_LINK_CREATORS`). When the bridge sees such a comment (comment webhook;
the fallback sweep also reads the comments of at most 10 work items, taking
turns, with follow-ups from the last 7 days still waiting, and first posts a
missed comment into the thread), every follow-up of that work item recorded
before the comment (10 s of clock tolerance) whose thread is linked, with
thread sync on, to that work item gets `TRIAGE_RECORDED_EMOJI` instead of the
seen reaction, once. A follow-up in a thread linked by hand to another item, or
with sync off, keeps the seen reaction (the answer would not show there). Comments the bridge mirrored from Slack (including the
follow-up itself, in a synced thread) and comments the bot wrote for a Slack
user do not count. The comment reaches the Slack thread through the usual
thread sync when the thread is linked.

## Event size

One event MUST be at most 32 KiB of JSON, which the caps above already ensure.
The plugin rejects a response over 4 MiB.

## Example request

```
GET /pockymoe/feed?after=1288&wait=45&limit=50 HTTP/1.1
Host: plane-slack-bridge.up.railway.app
Authorization: Bearer ****
```

## Test checklist for the bridge implementation

- An empty log with `after=0&wait=1` returns `events: []`, `cursor: 0`,
  `head: 0`, `oldest: 1` after about 1 s.
- An event appended during a wait is returned within 1 s.
- `limit=0` returns at once.
- A pruned `after` returns 410 and `after > head` returns 409, both with
  `oldest`, `head` and `epoch`.
- A wrong token returns 401 and the token is not in the logs.
- Serving the same webhook delivery twice yields one event (de-duplication by
  `X-Plane-Delivery`).
- A message mentioning the app with `[bug]` in a triage channel yields one
  `slack.report` event with the fields above although Slack sends two events;
  a tag or a mention alone, bot messages, edits more than 10 minutes after
  posting and other channels yield none.
- With `TRIAGE_FOLLOWUPS=on`, a reply mentioning the app in a report's thread yields one event with
  `trigger: "followup"` and `followup`; a bot comment on the linked work item
  then swaps its reaction to the recorded one.

The bridge's implementation is `slack-bridge/bridge/feed.py` and
`bridge/feed_store.py`, tested in `tests/test_pockymoe_feed.py`; `slack.report`
is `bridge/triage.py`, tested in `tests/test_triage.py`.
