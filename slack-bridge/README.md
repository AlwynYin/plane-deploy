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
| `LOG_LEVEL` | no | Default `INFO`. Avoid `DEBUG` in production: Slack payloads, including a token pasted into the connect modal, are then logged. |

The service exits at start-up with a message naming any missing or invalid variable.

Endpoints: `POST /slack/events` (events, interactivity, slash command, option loads), `POST /plane/webhook`, `GET /healthz`, and with `POCKYMOE_FEED_TOKEN` set `GET /pockymoe/feed` and `GET /pockymoe/feed/latest`.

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

Neither user mappings nor access requests need a new scope or event; the manifest is unchanged.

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
