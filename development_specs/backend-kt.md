# Mento Social backend knowledge transfer

Mento Social lets a team manage social accounts for several clients. A **workspace** separates each client's work. A **Post** holds the team's shared content. A **PlatformPost** holds the decision, time and delivery outcome for **one destination account**. Start with that child record when someone asks why a post did or didn't go live.

[Open the flow diagram](backend-flow.svg) · [Local setup](../README.md#local-development) · [Operations](#operations) · [Troubleshooting](#troubleshooting) · [Developer handoff](#developer-handoff)

![Six steps from a scoped Django request to a confirmed publication, with independent inbox, analytics and notification flows](backend-flow.svg)

## Find the code for a screen

The workspace prefix below is `/workspace/<workspace_id>/`. It is singular. Workspace administration uses the separate plural [workspaces routes](../apps/workspaces/urls.py).

| If you are changing… | Open this route | Start in this code |
| --- | --- | --- |
| Organization settings or combined calendar | `/organizations/settings/`, `/organizations/calendar/` | [Organization views](../apps/organizations/views.py) |
| Login, invites or role assignment | `/accounts/login/`, `/members/` | [Account adapters](../apps/accounts/adapters.py), [member services](../apps/members/services.py) |
| A draft or its selected accounts | Workspace + `compose/`, `compose/save/` | [Composer views](../apps/composer/views.py) |
| Editorial decisions or queue slots | Workspace + `approvals/<post_id>/approve/`, `calendar/queues/` | [Approval services](../apps/approvals/services.py), [calendar services](../apps/calendar/services.py) |
| Messages or reports | Workspace + `inbox/`, `analytics/` | [Inbox views](../apps/inbox/views.py), [analytics views](../apps/analytics/views.py) |
| Automated clients | `/api/v1/`, `/api/v1/mcp` | [REST and MCP handoff](#programmatic-entry-points) |

## A two-channel example

An editor prepares a campaign for a Facebook Page and an Instagram account. The workspace requires internal and client approval.

1. **Compose.** The editor attaches an image, writes shared copy and shortens the Instagram caption. Django saves one post with two target rows.
2. **Review.** A reviewer approves both targets. The client can request changes or approve them in the portal. Final approval leaves each accepted target in `approved`.
3. **Schedule.** An authorized team member chooses 09:00 for Facebook and 11:00 for Instagram in the workspace timezone. The parent shows the earlier time. A proposal in a draft would never trigger delivery.
4. **Deliver.** The worker finds Facebook due first. Success stores the remote ID. Instagram remains scheduled. At 11:00, assume Instagram returns a permanent error. The parent now displays `partially_published`.
5. **Recover.** Inspect Instagram's attempt history, confirm its remote outcome and correct the failing target. Rescheduling the entire campaign risks duplicating the successful Facebook post. Incoming comments and engagement metrics arrive through separate jobs or callbacks.

This is an illustrative trace of the implementation. Provider permissions and external delivery require separate live verification.

## Runtime and ownership

This is a Django 6 modular monolith. The **web process** handles HTML, HTMX fragments, Django Ninja routes, OAuth and webhooks. The **Studio worker** imports the same apps and runs PostgreSQL-backed tasks. Both must see the same database, secrets and uploaded files. The [root URL configuration](../config/urls.py) and [middleware order](../config/settings/base.py) are the best starting points for tracing a request.

| Component | What it owns | Where to look |
| --- | --- | --- |
| PostgreSQL | Users, memberships, posts, delivery attempts, inbox history, metrics, queued and completed tasks | [Django settings](../config/settings/base.py), each app's `models.py` and migrations |
| Local filesystem or S3 | Uploaded bytes, thumbnails and versions. PostgreSQL holds references and metadata | [Media service](../apps/media_library/services.py), [storage helpers](../apps/media_library/storage.py) |
| Redis or local memory | Caches, rate-limit state and a separate `filmstrip` cache for frame previews. The worker reads tasks from PostgreSQL | [Cache settings](../config/settings/base.py) |
| Provider adapters | Platform-specific authorization, capabilities, payloads, delivery and reads | [Registry](../providers/__init__.py), [interface](../providers/base.py), [types](../providers/types.py) |
| Templates and assets | Django renders pages and fragments from `templates/`. Tailwind builds CSS from `theme/static_src/`. WhiteNoise serves collected static assets | [Templates](../templates/), [build commands](../Makefile) |

### Core data relationships

The diagram shows the main foreign keys. Read each line from the single parent on the left to its children on the right. A parent may exist before any child records are created.

```mermaid
erDiagram
    User ||--o{ OrgMembership : holds
    Organization ||--o{ OrgMembership : grants
    Organization ||--o{ Workspace : owns
    User ||--o{ WorkspaceMembership : holds
    Workspace ||--o{ WorkspaceMembership : grants
    Workspace ||--o{ SocialAccount : connects
    Workspace ||--o{ Post : contains
    Post ||--o{ PlatformPost : targets
    SocialAccount ||--o{ PlatformPost : receives
    PlatformPost ||--o{ PublishLog : records
    Post ||--o{ PostMedia : orders
    MediaAsset ||--o{ PostMedia : supplies
    Post ||--o{ ApprovalAction : records
    SocialAccount ||--o{ InboxMessage : receives
    InboxMessage ||--o{ InboxReply : has
    SocialAccount ||--o{ AccountInsightsSnapshot : measures
    PlatformPost ||--o{ PostInsightsSnapshot : measures
```

### Sign-in, invitations and access

- **First login.** [Account adapters](../apps/accounts/adapters.py) govern email and Google signup under `SIGNUP_MODE` (`open`, `invite`, `closed`). [User signals](../apps/accounts/signals.py) call the [account service](../apps/accounts/services.py) to provision an organization, default workspace and owner memberships, including for `createsuperuser`. The first user save and workspace setup share a transaction, so a failed membership insert releases the signup email. On invited signup, the service removes only the temporary organization created for that signup and preserves unrelated memberships. [Member services](../apps/members/services.py) handle acceptance, revocation, removal and role changes.
- **Browser request.** Session authentication, rate limits and terms acceptance run before workspace authorization. The [dashboard](../apps/accounts/views.py) sends a member to the last accessible, unarchived workspace calendar, then falls back to another membership or the dashboard. [RBAC middleware](../apps/members/middleware.py) resolves an explicit `workspace_id` against membership and rejects missing access. Global pages currently select the first organization membership. Revisit that assumption before adding an organization switcher.
- **Permissions.** Organization roles are owner, admin and member. Workspace roles are owner, manager, editor, contributor, client and viewer. A custom role supplies its own permission map. Use [the permission decorators](../apps/members/decorators.py) and scope the object query too. Editing a post requires `create_posts` plus authorship or `edit_others_posts`. Review and direct publication have separate permissions.
- **Settings.** For keys handled by [get_setting](../apps/settings_manager/helpers.py), resolution goes from workspace override to organization override to caller-supplied default, falling back to the app default. Fields such as approval mode live directly on [Workspace](../apps/workspaces/models.py).

### Three different links

| Link | Who uses it | What it does |
| --- | --- | --- |
| Team invitation | New or existing collaborator | [Invitation acceptance](../apps/members/services.py) assigns organization and workspace roles. |
| Account connection | Client connecting a social channel | [Onboarding](../apps/onboarding/views.py) checks the connection link, runs provider authorization for its workspace and records usage. This is separate from team membership. |
| Client portal | Reviewer | [Magic-link GET](../apps/client_portal/views.py) previews the invitation. POST consumes the token and creates a workspace-bound session. [Portal access checks](../apps/client_portal/decorators.py) recheck membership. Review, published content, activity and reports live under `/portal/`. |

## Connecting a social account

**Keep three identities separate.** Google sign-in identifies the Studio user. Platform authorization lets Studio act on a social account. The MCP OAuth server lets an external client act as a Studio user.

1. From `/social-accounts/<workspace_id>/connect/`, [connect_platform](../apps/social_accounts/views.py) checks `manage_social_accounts`. [Credential resolution](../apps/credentials/models.py) prefers a complete deployment configuration, then a configured organization credential. A partial environment entry does not mask a complete organization record.
2. [The provider factory](../apps/social_accounts/provider_factory.py) builds a registry adapter. A typical OAuth connection signs workspace, platform, user and nonce into state, stores session data and uses PKCE where supported. The callback at `/social-accounts/callback/<platform>/` rechecks state age, nonce, identity, platform and current permission before code exchange.
3. Select a Page or account when required. The save path creates or updates a [SocialAccount](../apps/social_accounts/models.py), unique by workspace, platform and remote account ID. Encrypted fields hold credentials. [Refresh locking](../apps/social_accounts/token_refresh.py) coordinates token updates.
4. [Webhook subscription](../apps/social_accounts/webhooks.py), [health checks](../apps/social_accounts/tasks.py) and [analytics backfills](../apps/analytics/signals.py) have separate triggers. A connected account can still lack analytics or messaging permissions. Check connection status, analytics status and subscription results independently.

The registry has separate Instagram and Instagram Login adapters, plus LinkedIn personal and company adapters. It also covers Facebook, TikTok, YouTube, Pinterest, Threads, Bluesky, Google Business Profile, Mastodon and DEV.to. Bluesky, DEV.to and Mastodon have dedicated connection views. Check [platform setup](../README.md#platform-credentials) and the adapter's supported methods before promising feature parity.

## Media and content creation

### Upload to usable asset

1. Workspace uploads enter `/workspace/<workspace_id>/media/upload/`. Shared assets enter `/organizations/media/shared/upload/`. [Media queries](../apps/media_library/managers.py) distinguish workspace-owned assets from organization assets with a null workspace. Include shared assets only where the operation allows them.
2. [Upload handlers](../apps/media_library/views.py), the composer, REST and MCP use [media services](../apps/media_library/services.py). Each upload or edit writes its asset or pending version and the processing job in the same PostgreSQL transaction. [Quota rules](../apps/media_library/quotas.py) consider organization overrides, plan limits and the default. The optional MCP direct-upload flow issues a presigned POST, tracks a `PendingUpload`, then inspects the stored object before registration.
3. [process_media_asset](../apps/media_library/tasks.py) advances processing from pending through processing to completed or failed. Pillow handles images. FFmpeg and ffprobe support video metadata, previews and edits. Image edits and video trims can finish an interrupted staging move. A temporary move failure leaves the edit pending for task retry. The worker recognizes jobs queued before media migration 0004 by their original file and missing output metadata. Upload workers only write metadata if the active file and revision still match their input. HEIF conversion updates pending edit inputs to the JPEG before removing the original. Edit and restore operations check the increase in active file size under the organization quota lock. Historical versions stay outside that total. A restore during publishing returns HTTP 409. Check the processing state separately from the HTTP upload result.
4. When an upload runs inside an outer transaction, [staging](../apps/media_library/staging.py) holds it under `upload_staging/`. The commit callback moves it to its final key. The processing worker can finish an interrupted move. The hourly sweep removes abandoned staging files after 24 hours.
5. With `USE_S3=false`, files live under `BASE_DIR / "media"`. With `SERVE_MEDIA=true`, [public routing](../config/urls.py) exposes only `media_library/`, `avatars/` and `workspaces/icons/` under `/media/`. Anyone with a public file URL can fetch it. Keep comment attachments behind permission checks. With S3, Django disables local serving. Changing the switch does not copy existing files.

### Composer and calendar

The [browser routes](../apps/composer/urls.py) include idea boards, conversion to posts, templates, previews, autosave and explicit saves. CSV imports use upload, preview and confirmation under `import/csv/`. Confirming a dated row can still produce a draft if review is required or the channel needs missing media or board details. Feed exploration and optional Unsplash search provide source material. [save_post](../apps/composer/views.py) handles multiple selected accounts, ordered `PostMedia`, channel overrides and version history. REST and MCP use the separate [create_post service](../apps/composer/services.py) for one account per creation. When changing validation, check both entry paths and the final publishing guard.

| Record | Meaning |
| --- | --- |
| `Post` | Shared title, caption, author, workspace, tags, category and suggested time. `PostVersion` holds snapshots. |
| `PlatformPost` | Unique per post and social account. Holds overrides, status, time, remote ID, retries, errors and first-comment outcome. |
| `PostingSlot`, `Queue`, `QueueEntry` | Recurring weekly availability, a named queue and its ordered entries. [Calendar services](../apps/calendar/services.py) lock the account while allocating a slot and write the child schedule. |
| `CustomCalendarEvent` | Workspace calendar context. Only scheduled channel records enter publishing. |

`proposed_publish_at` is a suggestion. `sync_post_scheduled_at` mirrors the earliest child schedule onto the parent and clears a superseded proposal. **Publish now** schedules for the current time. Django stores times in UTC. Compare the workspace timezone when investigating an unexpected calendar date. The [organization calendar](../apps/organizations/views.py) brings workspace schedules together.

### Recurring posts

1. Composer submits **Make recurring** with the first scheduled post. [The form](../apps/calendar/forms.py) accepts intervals of 1–365 days, weeks or months and an optional inclusive end date. The browser supplies a request ID scoped to the membership so a repeated submit reuses the series.
2. [configure_series](../apps/calendar/recurrence.py) locks the source and rule and creates independent posts, channel rows and media links up to 90 days ahead. The [daily worker](../apps/calendar/tasks.py) extends that window in the workspace timezone. A [deletion signal](../apps/calendar/signals.py) withdraws eligible copies before a rule disappears. Required reviews and blocked channels produce drafts. Scheduled channels enter the usual publisher.
3. [RecurrenceOccurrence](../apps/calendar/models.py) reserves each local date once per rule. Moving, editing or deleting a copy keeps that reservation. Two different series may share the same caption. The [series screen](../templates/calendar/recurring_series.html) lets editors change the pattern, skip one repeat, stop or resume. A resume can restore untouched drafts withdrawn by the series. Manually skipped copies stay out.

## Approval and delivery

### Review decisions

`none` and `optional` allow authorized direct scheduling. `required_internal` adds team review. `required_internal_and_client` adds client review after internal approval. [Approval services](../apps/approvals/services.py) operate on one target or the eligible children of a post, record `ApprovalAction` and track reminders. [Post comments](../apps/approvals/comments.py) support the review conversation.

```mermaid
flowchart TD
    D[Draft] -->|Submit| R[Pending internal review]
    R -->|Internal only| A[Approved]
    R -->|Internal approval in two-stage mode| C[Pending client review]
    C -->|Client approval| A
    R --> X[Changes requested or rejected]
    C --> X
    X -->|Revise and resubmit| R
    A -->|Client gives a reason| H[On hold]
    H -->|Reviewer resumes| A
    A -->|Choose a time or queue slot| S[Scheduled]
    D -->|Direct scheduling allowed| S
    S -->|Due and no sibling held| W[Publishing]
    W -->|Confirmed| P[Published]
    W -->|Retryable with budget| S
    W -->|Permanent or exhausted| F[Failed]
```

**Approval and scheduling are separate actions.** In two-stage mode the service briefly transitions through approved before requesting client review. A material edit can send approved content back for review. One held target blocks publication of its siblings. The diagram shows common paths. [PlatformPost.VALID_TRANSITIONS](../apps/composer/models.py) defines the full set. Persist all `TRANSITION_FIELDS` when using a restricted update.

[derive_post_status](../apps/composer/status.py) calculates the parent display status on read. An empty post displays draft. Mixed draft and scheduled targets display draft. A published and failed pair displays partially published. Query the children for exact state rather than filtering on a parent status column.

### What the worker actually does

```mermaid
sequenceDiagram
    participant UI as Composer or API
    participant DB as PostgreSQL
    participant W as Studio worker
    participant P as Provider adapter
    UI->>DB: Save scoped targets and schedule
    DB-->>UI: Saved
    W->>DB: Claim due publish cycle and select targets
    W->>DB: Lock siblings, recheck and commit publishing
    W->>P: Submit effective content and media
    alt Remote ID returned
        P-->>W: Published
        W->>DB: Record ID, timestamps and attempt
    else Processing continues remotely
        P-->>W: Submission handle
        W->>DB: Keep publishing with handle
        W->>P: Check status on confirmation cycle
        W->>DB: Persist outcome or await next check
    else Delivery failed
        W->>DB: Save retry time or terminal failure
    end
```

[PublishEngine.poll_and_publish](../apps/publisher/engine.py) uses child time with parent fallback, excludes active backoff and held groups, groups due targets by parent, and claims the main batch before network I/O. It revalidates content, resolves credentials and tokens, builds `PublishContent`, and calls the adapter. A separate pass handles due retries. The provider's deduplication support varies.

| Outcome | Persistent evidence and next action |
| --- | --- |
| Success | Target becomes `published`. Inspect `platform_post_id` and `published_at`. The engine removes the matching queue entry and may enqueue a first comment. Check `first_comment_status` independently. |
| Provider still processing | A TikTok submission can remain `publishing` with a handle. The confirmation cycle checks it again. Avoid submitting a second copy. |
| Retryable failure | Up to three retries, normally after 1, 5 and 30 minutes or at the provider reset. Inspect `retry_count`, `next_retry_at` and [RateLimitState](../apps/publisher/models.py). |
| Permanent failure or uncertain timeout | Inspect `publish_error` and [PublishLog](../apps/publisher/models.py) for that target. Verify the destination before rescheduling. An explicit reschedule can clear the previous handle and retry state. |

## Inbox, reporting and notifications

### How a comment becomes a reply

**Inbound.** [Inbox webhook routes](../apps/inbox/webhook_urls.py) accept Facebook, Instagram Login and YouTube events. [Handlers](../apps/inbox/webhooks.py) implement subscription challenges and signed delivery checks. Meta events are matched to the receiving account and its organization's app secret. YouTube receives Atom feed notifications. Comment polling remains important.

**Polling.** [InboxSyncEngine](../apps/inbox/tasks.py) checks account eligibility, quotas and cursors, fetches supported messages, links known published targets and upserts by `(social_account, platform_message_id)`. Opening the inbox can request a refresh. [YouTube cadence](../apps/inbox/youtube_cadence.py) considers recent comments, workspace activity and recent publication. A five-minute cycle does not imply a five-minute poll of every channel.

**Team workflow.** Comments, mentions, DMs and reviews enter [InboxMessage](../apps/inbox/models.py). Staff can assign, annotate, classify, resolve or archive them. [DM conversation logic](../apps/inbox/conversations.py) groups related rows. Internal notes stay in Studio. SLA checks can notify the team about overdue items.

**Outbound.** [Reply services](../apps/inbox/services.py) share draft, edit, discard and send operations across entry points. The send path locks the reply, checks [recipient and time-window eligibility](../apps/inbox/reply_policy.py), and calls the adapter during the request. A saved draft can become sent or failed. The immediate-send helper removes its temporary failed draft. Verify the remote outcome before retrying an interrupted send.

### Where dashboard numbers come from

[Signals](../apps/analytics/signals.py) detect connections, relevant credential updates and platform enablement. The [backfill service](../apps/analytics/backfills.py) records one pending request per account and attempts to queue it after commit. The task insert and request removal share a transaction. If queueing fails, the hourly sync retries up to 100 pending requests per run. [Analytics tasks](../apps/analytics/tasks.py) select eligible accounts and due posts. Each snapshot is unique by account or platform post, metric key and date. YouTube also has date-range reports. [Analytics services](../apps/analytics/services.py) assemble the series, [derive](../apps/analytics/derive.py) computes comparisons, and [freshness](../apps/analytics/freshness.py) identifies stale data. Check missing observations and permission gaps before interpreting a blank chart as zero engagement.

The normal post refresh interval changes with age. It starts hourly, changes to six hours at one day, daily at seven days and weekly at 30 days. Routine post refresh stops at 90 days. See `post_sync_interval` for the exact boundaries.

Two different limits matter. `RateLimitState` tracks a channel's publishing window. [ProviderQuotaBlock and ProviderQuotaSpend](../apps/analytics/models.py) track limits and usage shared across accounts using the same provider credentials. Check [quota logic](../apps/common/quota.py) before reconnecting an otherwise healthy account.

### Who receives a notification

[notify](../apps/notifications/engine.py) creates a user notification, evaluates preferences, quiet hours and digest mode, and records channel deliveries. In-app delivery is immediate. The badge, drawer, history and read actions share the channel decision recorded at creation. Older email-only and webhook-only deliveries are hidden. Direct historical records without delivery metadata keep their previous visibility. Each unbatched email and webhook gets a [worker job](../apps/notifications/tasks.py) containing only its delivery ID. The worker sees the job after the transaction commits and checks the recipient's active status and preferences before sending. A timed claim prevents overlapping attempts. The retry sweep handles transient failures and expired claims. Individual sends, retries, digests and in-app views recheck organization and workspace membership for notifications carrying a workspace ID. Review submissions and hold requests require internal approval permission. Inbox content requires inbox access. Quoted comments also require visibility of the source and its parent. Earlier mentions without a source link are withheld because visibility cannot be verified. Webhooks without a destination are marked failed. Switching daily mode on routes unsent emails into the digest. Turning it off finishes previously queued ordinary messages in one final digest, while publish failures retain their rolling window. [Mail handling](../apps/common/mail.py) applies budgets and suppression checks. Signed [Resend callbacks](../apps/common/webhooks.py) at `/webhooks/resend/` record bounces and complaints. Development email appears in the process console.

## REST, MCP and hosted Intelligence

### Programmatic entry points

| Caller | Entry point | Effective scope |
| --- | --- | --- |
| REST client | [Django Ninja](../apps/api/api.py) under `/api/v1/`, Swagger at `/api/v1/docs` | A bearer API key belongs to one workspace. Granted permissions intersect with the issuer's current permissions. Target accounts must be allowed. |
| MCP with API key | [JSON-RPC transport](../apps/mcp/transport.py) at `/api/v1/mcp` | Same scoped key model. [Tool handlers](../apps/mcp/handlers.py) validate individual operations. |
| MCP with OAuth | [Authorization server](../apps/oauth_server/urls.py) under `/oauth/`, discovery under `/.well-known/` | A valid token with `mcp` scope acts as its user. [Authentication](../apps/api/auth.py) chooses the last accessible active workspace or earliest joined active membership. This can change when the user switches workspace in Studio. |

Manage keys at `/organizations/api-keys/`. [Key services](../apps/api_keys/services.py) issue, verify and revoke credentials. [Key signals](../apps/api_keys/signals.py) invalidate cached scopes on key edits, allowlist changes and deletions. Check [request limits](../apps/api/limits.py), [usage counters](../apps/api/usage.py) and audit events when investigating an integration. Production bearer requests require HTTPS.

**Trace a draft without publishing it.** In the [REST routers](../apps/api/routers/), follow `GET /api/v1/me/` → `GET /api/v1/accounts/` → optional multipart `POST /api/v1/media/` → `POST /api/v1/posts/`. The last call requires `create_posts`. Its illustrative body is below. Replace the placeholder with an allowed account UUID.

```json
{
  "social_account_id": "<allowed-account-uuid>",
  "caption": "Our Friday update",
  "action": "draft"
}
```

- Read the saved result at `GET /api/v1/posts/{post_id}`. Scheduling through `POST /api/v1/posts/{post_id}/schedule` requires a timestamp, `create_posts` and `publish_directly`. The approval gate still applies. `POST /api/v1/posts/{post_id}/cancel` returns an eligible scheduled post to draft.
- On supported creation routes, reuse one `Idempotency-Key` for retries of the same operation. [Claim logic](../apps/api/middleware.py) fingerprints method, path and payload. A completed match replays its response. In-flight duplicates return 409 and changed input with the same key returns 422. An hourly sweep removes stale records after the 24-hour window. This protects request creation. A provider submission has its own outcome.
- For inbox and media lists, follow the returned cursor. Creating a reply draft requires `use_inbox`. Sending also requires `reply_from_inbox`. Inspect [schemas](../apps/api/schemas.py) for accepted fields and [REST/MCP parity tests](../apps/mcp/tests/test_rest_parity.py) before changing shared behavior.

### Optional hosted integration

[Mento Social Intelligence](../apps/intelligence/) stays installed for migrations. Routes and recurring reconciliation depend on all five settings being populated. These are `INTELLIGENCE_INTERNAL_URL`, `INTELLIGENCE_PUBLIC_URL`, `STUDIO_DEPLOYMENT_ID`, `STUDIO_SHARED_SECRET` and `STUDIO_BASE_URL`. [Clients](../apps/intelligence/services/client.py) separate internal provisioning from usage requests. Checkout attempts, pending activations, organization subscriptions and usage events track the lifecycle. [Background tasks](../apps/intelligence/tasks.py) retry provisioning and reconcile subscription state. Local publishing works with this integration disabled.

## Operations

### Processes and configuration

Use the [setup guide](../README.md#local-development) for a clean checkout. On an existing installation, preserve `.env`. Shell variables take precedence. The local configuration uses PostgreSQL `BrightBean`, local media, Redis, invite signup and console mail. These are deployment choices. Tests use [separate settings](../config/settings/test.py), local test media and a separate PostgreSQL database.

| When | Command from the repository root |
| --- | --- |
| Inspect the current installation | `.venv/bin/python manage.py check` and `.venv/bin/python manage.py migrate --plan` |
| Apply reviewed migrations and register recurring work | `.venv/bin/python manage.py migrate` |
| Bootstrap a first administrator if needed | `.venv/bin/python manage.py createsuperuser` |
| Start local web and worker processes when intended | Activate `.venv` in each terminal. Run `make server` in one and `make worker` in the other. The worker can perform real external actions. |
| Build styles or watch template edits | `make css` or `make tailwind` with the environment activated |

Production uses [production settings](../config/settings/production.py), explicit hosts, HTTPS origins, secure cookies and a trusted proxy that replaces forwarded protocol headers. Follow the [deployment guide](../README.md#production-deployment) for migrations, static collection, Gunicorn and worker startup. Keep debug mode local. Providers fetching media or sending callbacks need reachable URLs.

### Background work

App initialization connects `post_migrate` handlers. They call [register_recurring_task](../apps/common/background.py) to avoid duplicate registration by name. [run_studio_worker](../apps/common/management/commands/run_studio_worker.py) discovers jobs and starts [StudioWorker](../apps/common/worker.py). One execution slot is reserved for publish and confirmation cycles. One handles everything else. The publisher can open additional threads internally. Budget PostgreSQL connections across both processes.

| Nominal interval | Work |
| --- | --- |
| 15 seconds | [Find due publications](../apps/publisher/tasks.py) |
| 1 minute | Confirm pending submissions, retry notification deliveries, check email batches |
| 5 minutes | Check inbox sync eligibility and SLA obligations |
| Hourly | Analytics sync, approval reminders, pending upload cleanup, stale idempotency cleanup, retry YouTube revocations |
| 6 hours | Schedule account health checks and, when enabled, reconcile Intelligence |
| Daily | Extend recurring post schedules, expire sessions, reset mail counters, sweep orphaned media and run API usage and YouTube retention tasks |

These are registration intervals. Busy slots, retries, provider budgets and eligibility affect actual completion. Media processing, first comments, individual backfills and outbound notifications also arrive on demand. Check task logs for `lane`, `dispatch_delay_seconds` and `duration_seconds`.

### Data protection and deletion

Keep `SECRET_KEY` and `ENCRYPTION_KEY_SALT` independent, stable and backed up securely. [Encrypted fields](../apps/common/encryption.py) need both to read stored credentials. Restore matching secrets, PostgreSQL and media together. Verify a restore on an isolated instance with outbound jobs stopped. Plan a reverse migration or compatible restore before schema changes.

[Organization deletion](../apps/organizations/views.py) offers an owner-only scheduled path with a 14-day grace period and a separate immediate path. Personal account deletion also checks whether the user is a sole organization owner. The [scheduled job](../apps/organizations/tasks.py) checks cancellation and due time again. **YouTube cleanup begins when deletion is requested.** Cancelling later cannot restore those purged copies. [YouTube cleanup and revocation](../apps/social_accounts/youtube_compliance.py) have distinct paths from periodic retention enforcement.

## Troubleshooting

`GET /health/` returns a simple response from Django. It does not exercise the worker, database, storage or providers. Use these read-only commands against the intended environment before taking corrective action.

```bash
.venv/bin/python manage.py check --database default
.venv/bin/python manage.py migrate --check
.venv/bin/python manage.py quota_status
.venv/bin/python manage.py shell -c '
from background_task.models import Task
for row in Task.objects.order_by("run_at").values_list(
    "task_name", "run_at", "repeat", "attempts", "locked_at", "failed_at"
)[:30]:
    print(row)
'
```

For one campaign, open `.venv/bin/python manage.py shell`. Replace the two placeholders with the workspace and post UUIDs from the editor URL. This query prints timing and attempt counts without exposing captions, tokens or provider responses.

```python
from django.db.models import Count
from apps.composer.models import PlatformPost

targets = PlatformPost.objects.filter(post__workspace_id="<workspace-uuid>", post_id="<post-uuid>").annotate(
    attempts=Count("publish_logs")
)
for row in targets.values(
    "id",
    "social_account__platform",
    "status",
    "scheduled_at",
    "next_retry_at",
    "retry_count",
    "attempts",
    "published_at",
):
    print(row)
```

| Symptom | First checks |
| --- | --- |
| Calendar shows an overdue item | Check the child status, UTC time, sibling hold, retry deadline and worker dispatch delay. A proposed time or approval alone cannot trigger publication. |
| Stuck in publishing | Inspect the remote handle, confirmation cycle and provider dashboard. Defaults distinguish a 15-minute interrupted submission, 30-minute processing wait and six-hour unreachable confirmation window. |
| Upload works locally but remote publish fails | Check processing state, effective media override, `APP_URL`, routing prefix, file access from the worker and whether the provider can fetch the URL. |
| Inbox or analytics stopped | Compare grant health, scopes, last sync, webhook subscription and quota blocks. Confirm that the platform is enabled for analytics. |
| Integration returns 401, 403 or 429 | Check HTTPS and token validity, then workspace, issuer permissions, account scope and rate budgets. A scoped object lookup can also return 404. |
| Invitations or alerts seem missing | Check the development console, delivery rows, suppression, preferences, quiet hours, budgets and retry jobs. |

**Recurring dates and publisher confirmation**

- If dates stop appearing, check the rule, the original schedule, the workspace timezone and the daily `generate_recurring_posts` job registered by [CalendarConfig](../apps/calendar/apps.py). Deleted and skipped dates remain reserved.
- [Base settings](../config/settings/base.py) read `PUBLISHER_UNCONFIRMED_TIMEOUT` from `.env` in positive seconds. The default is 21600 (six hours). Restart the worker to load changes. If an accepted upload cannot be confirmed in time, the publisher marks it failed and keeps the remote ID. Check the remote account before manually resubmitting.

## Developer handoff

Start with a failing or representative test, then trace the route, permissions, service, database write and worker side effects. Check browser, REST and MCP callers separately. For workspace changes, test a second workspace and a user who has lost access.

| Change area | Regression tests to start with |
| --- | --- |
| Identity and scope | [Role authorization](../tests/test_member_role_authorization.py), [single-use invites](../apps/accounts/tests/test_invite_single_use.py), [OAuth](../tests/test_oauth_pkce.py) |
| Media and composition | [Media routing](../tests/test_media_routing.py), [channel overrides](../apps/composer/tests/test_platform_media_override.py), [transition persistence](../apps/composer/tests/test_transition_persistence.py) |
| Review and publishing | [Approvals](../apps/approvals/test_workflow.py), [queue rollback](../apps/composer/tests/test_queue_rollback.py), [worker](../apps/common/tests/test_worker.py), [confirmation](../apps/publisher/test_publish_confirmation.py) |
| Integrations | [Webhook tests](../apps/inbox/tests/test_webhooks.py), [reply tests](../apps/inbox/tests/test_send_reply.py), [analytics tests](../apps/analytics/tests/test_tasks.py), [API flow](../apps/api/tests/test_e2e.py), [MCP auth](../apps/mcp/tests/test_oauth_auth.py) |

Run a focused file with `.venv/bin/python -m pytest apps/approvals/test_workflow.py`. For a full change, activate `.venv`, then run `make lint`, `make typecheck` and `make test-cov`. For model changes, include migrations and verify `python manage.py makemigrations --check --dry-run`. Use dedicated test credentials and an isolated `TEST_REDIS_URL` for Redis-specific tests. Keep external publishing checks separate from the automated suite.
