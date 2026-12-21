# Technical Architecture

Companion to: Feature Specification v2

---

## 1. Stack

| Layer | Technology |
|-------|-----------|
| Backend | Python 3.14, Django 6.1, Django Ninja |
| Frontend | Django templates, HTMX, Alpine.js |
| CSS | Tailwind CSS 4 via django-tailwind |
| Database | PostgreSQL 16+ (also serves as job queue) |
| Background jobs | django-background-tasks (PostgreSQL-backed, no Redis/Celery) |
| Caching | Redis (optional - not required at launch, add later for real-time features) |
| Media storage | Local filesystem (default) or S3-compatible (Cloudflare R2, AWS S3, MinIO, Backblaze B2) |
| Media processing | FFmpeg (video), Pillow (images) |
| Email | Resend (cloud), SMTP-configurable (self-hosted) |
| Web server | Gunicorn behind a TLS reverse proxy |

---

## 2. Project Structure

```
project/
├── config/
│   ├── settings/
│   │   ├── base.py
│   │   ├── development.py
│   │   ├── production.py
│   │   └── test.py
│   ├── urls.py
│   ├── wsgi.py
│   └── asgi.py
├── apps/
│   ├── accounts/               # F-5.1: Auth, registration, 2FA
│   ├── organizations/          # F-1.1: Org management
│   ├── workspaces/             # F-1.2: Workspace CRUD
│   ├── members/                # F-1.3: RBAC, invitations
│   ├── client_portal/          # F-1.4: Client views, magic links
│   ├── credentials/            # F-1.5: Platform API credentials
│   ├── settings_manager/       # F-1.6: Configurable defaults
│   ├── onboarding/             # F-1.7: Client onboarding, checklist
│   ├── composer/               # F-2.1: Post composer
│   ├── approvals/              # F-2.2: Approval workflows
│   ├── calendar/               # F-2.3: Calendar, scheduling, queues
│   ├── publisher/              # F-2.4: Publishing engine
│   ├── social_accounts/        # F-2.5: OAuth connection flows
│   ├── inbox/                  # F-3.1: Unified social inbox
│   ├── analytics/              # F-4.1, F-4.2: Analytics
│   ├── reports/                # F-4.3: Report builder
│   ├── whitelabel/             # F-5.2: White-label config
│   ├── integrations/           # F-5.3: Canva, stock media, Slack, AI, API, webhooks
│   ├── media_library/          # F-6.1: Media assets
│   └── notifications/          # F-7.1: Notification engine
├── providers/                  # Social platform provider modules
│   ├── base.py                 # Abstract SocialProvider interface
│   ├── facebook.py
│   ├── instagram.py
│   ├── linkedin.py
│   ├── tiktok.py
│   ├── youtube.py
│   ├── pinterest.py
│   ├── threads.py
│   ├── bluesky.py
│   ├── google_business.py
│   └── mastodon.py
├── theme/                      # django-tailwind theme app
│   └── static_src/
│       ├── src/
│       │   └── styles.css      # Tailwind directives + custom CSS
│       └── tailwind.config.js
├── templates/
│   ├── base.html
│   └── components/             # Reusable HTMX partials
├── static/                     # Compiled CSS, vendored JS (HTMX, Alpine.js)
├── .env.example
├── requirements.txt
├── Makefile
├── Procfile                    # Heroku
├── app.json                    # Heroku "Deploy" button manifest
└── README.md
```

---

## 3. Frontend Architecture

Server-rendered HTML. No JavaScript build step for the application. Only Tailwind CSS requires a build step (handled by django-tailwind).

**Tailwind CSS:**
- Managed via `django-tailwind`, which wraps Tailwind CLI in a Django app.
- Development: `make tailwind` watches templates and recompiles.
- Production: `make css` produces minified CSS.
- `tailwind.config.js` content paths include all template directories for correct purging.
- White-label theming (F-5.2): agency brand colors are injected as CSS custom properties on the `<html>` element at runtime, overriding Tailwind's default color tokens. This allows per-org color customization without rebuilding CSS.

**HTMX handles:**
- Page partials, form submissions, view switching without full reloads.
- Composer live preview: debounced (500ms) `hx-post` returns rendered preview HTML.
- Approval actions: inline status updates via `hx-post` + `hx-swap`.
- Inbox infinite scroll: `hx-get` with `hx-trigger="revealed"`.
- Calendar view switching: swap calendar container via `hx-get`.
- Notification badge: polled every 30 seconds (upgrade to WebSocket with Redis later).

**Alpine.js handles (client-side only):**
- Drag-and-drop: calendar rescheduling, media reordering, report section reordering. Fires `hx-post` on drop.
- UI interactions: dropdowns, modals, tabs, toggles, emoji picker.
- Character counter: calculated client-side from platform limits in data attributes.

**Known limits:**
- Composer preview requires server round-trips. Mitigated by keeping the preview endpoint stateless (no DB queries).
- Calendar drag-and-drop uses optimistic UI (Alpine moves the card immediately, HTMX posts update, reverts on failure).
- Real-time inbox requires Redis + django-channels. Launch with 30-second polling.

---

## 4. Social Provider Architecture

Each platform has a dedicated module implementing an abstract base class. No third-party unified API providers.

```
SocialProvider (abstract):

  get_auth_url(redirect_uri, state) → str
  exchange_code(code, redirect_uri) → OAuthTokens
  refresh_token(refresh_token) → OAuthTokens
  get_profile(access_token) → AccountProfile
  publish_post(access_token, content) → PublishResult
  publish_comment(access_token, post_id, text) → CommentResult
  get_post_metrics(access_token, post_id) → PostMetrics
  get_account_metrics(access_token, date_range) → AccountMetrics
  get_audience_demographics(access_token) → Demographics
  get_messages(access_token, since) → list[InboxMessage]
  reply_to_message(access_token, message_id, text) → ReplyResult
  revoke_token(access_token) → bool

  platform_name → str
  max_caption_length → int
  supported_post_types → list[PostType]
  supported_media_types → list[MediaType]
  rate_limits → RateLimitConfig
```

**Adding a new platform:** Create one file in `providers/`, register in provider registry, add to `Platform` enum. No changes to publisher, inbox, analytics, or any other system.

---

## 5. Database

PostgreSQL as data store + job queue. django-background-tasks stores jobs in a PostgreSQL table polled by the worker. Eliminates Redis as a hard dependency.

**Background jobs:**

| Job | Frequency |
|-----|-----------|
| Publish scheduled posts | Every 15 seconds |
| Sync inbox messages | Every 5 minutes per account |
| Collect post analytics | Hourly (<48h old), daily (older) |
| Collect account metrics | Daily |
| Collect audience demographics | Weekly |
| Refresh OAuth tokens | Hourly (tokens expiring within 24h) |
| Generate recurring posts | Daily (90-day lookahead) |
| Generate scheduled reports | Per schedule config |
| Process media for upcoming posts | Posts within 60 minutes of publish |
| Send individual notification emails and webhooks | Worker picks up committed jobs on demand |
| Retry notification deliveries and check email batches | Every minute |
| Health check accounts | Every 6 hours |
| Cleanup expired data | Daily |

All intervals configurable via F-1.6.

**Data isolation:** Custom Django model manager auto-filters all queries by `organization_id`/`workspace_id`. Applied at ORM layer. Cloud version adds PostgreSQL Row-Level Security as defense-in-depth.

**Encryption:** OAuth tokens, API keys, credentials encrypted with AES-256-GCM via custom model fields. Key derived from `SECRET_KEY` env var via HKDF. Rotation supported via management command.

---

## 6. Deployment

Follow the [native deployment guide](../README.md#production-deployment).
The TLS proxy forwards to Gunicorn on loopback. A separate Studio worker
shares PostgreSQL and media with the web process. Apply migrations once per
release before restarting both services. Recurring jobs register on migration.

---

## 7. Media Storage

Single env var switches backend:

```
USE_S3=false  →  FileSystemStorage (persistent MEDIA_ROOT)
USE_S3=true     →  S3Boto3Storage via django-storages
```

**Serving:**
- `s3` → django-storages hands out presigned URLs (private ACL, 1-hour expiry). `SERVE_MEDIA` is forced off.
- `local` → `SERVE_MEDIA` (default `true`) mounts `MEDIA_URL` → `MEDIA_ROOT` in `config/urls.py`, for every settings module rather than only under `DEBUG`. The route is unauthenticated by necessity: `apps/publisher/engine.py` sends `APP_URL + asset.file.url` to Instagram, Threads, Facebook, Pinterest, Google Business and dev.to, which fetch the file server-side and offer no byte-upload path.
- A reverse proxy can add byte-range support for local videos.
- Only the subtrees in `PUBLIC_MEDIA_PREFIXES` (`config/urls.py`) get a public route: `media_library/`, `avatars/`, `workspaces/icons/`. It is an allowlist, so a new `upload_to` prefix is private by default. `comment_attachments/` is deliberately excluded — `PostComment.visibility` can be `internal`, which the client portal filters out, so those are served by `approvals.views.comment_attachment` behind the workspace membership check.
- Uploads are stored under an extension derived from the sniffed MIME (`validators.storage_filename`), not the client's filename. Both `django.views.static.serve` and typical reverse proxies pick `Content-Type` from the suffix, so a PNG/HTML polyglot named `poc.html` would otherwise come back as same-origin HTML.
- `SERVE_MEDIA=false` is only correct when something else serves those prefixes at the same public path.

**Processing pipeline:**
- *On upload:* save, extract metadata, generate thumbnail (Pillow/FFmpeg).
- *Before publish:* background job processes media for posts within 60 minutes. Resizes images, converts formats, transcodes video (H.264/AAC/MP4). Processed versions stored alongside originals.
- *FFmpeg limits:* max 2 concurrent transcodes (configurable), 5-minute timeout per video.

---

## 8. Security

| Concern | Approach |
|---------|----------|
| Passwords | bcrypt, cost factor 12 |
| Sessions | DB-backed, HTTP-only/Secure/SameSite=Lax, 14-day sliding |
| OAuth login | django-allauth (Google, GitHub) |
| 2FA | TOTP via django-otp, encrypted secret, bcrypt-hashed recovery codes |
| Magic links | 32-byte token, stored as SHA-256 hash |
| API keys | 40-byte token, stored as SHA-256 hash, scoped per org |
| Encryption at rest | AES-256-GCM for tokens/keys/credentials, key from env var |
| Data isolation | Custom ORM manager auto-filters by org_id/workspace_id |
| CSRF | Django middleware, HTMX auto-includes token |
| CSP | Django CSP middleware and per-request script nonces |
| Rate limiting | django-ratelimit on login, API, OAuth endpoints |
| Audit log | Append-only, destructive actions, retained 1 year |
| GDPR | Export + deletion per workspace/org |

---

## 9. Backup & Restore

Back up PostgreSQL using `pg_dump` and verify `pg_restore` against a separate
database. Back up `MEDIA_ROOT` or the configured bucket, plus both application
secrets in a secure store. Restore these together. Verify stored connections
and attachments before restarting jobs. Keep restored test systems disconnected
from live social accounts.

---

## 10. Inbound Webhooks (Platform → Application)

The publishing engine sends content out to platforms (outbound). For real-time inbox updates, some platforms push data back to the application via webhooks (inbound). This is separate from the outbound webhook system in F-5.3.

### Supported Platforms

| Platform | Webhook Support | What It Delivers |
|----------|----------------|-----------------|
| Facebook | Yes (Graph API Webhooks) | Page comments, mentions, messages, post reactions |
| Instagram | Yes (via Facebook Graph API Webhooks) | Comments on media, mentions, story replies, messages |
| LinkedIn | No | - (polling only) |
| TikTok | No | - (polling only) |
| YouTube | Yes (YouTube Data API push notifications via PubSubHubbub) | New comments on videos |
| Pinterest | No | - (polling only) |
| Threads | No | - (polling only) |
| Bluesky | No (AT Protocol firehose exists but is not per-account) | - (polling only) |
| Google Business Profile | No | - (polling only) |
| Mastodon | Yes (Streaming API via WebSocket, not HTTP webhooks) | Notifications, mentions, new followers |

In practice, Facebook and Instagram are the only platforms where HTTP-based inbound webhooks meaningfully replace polling for inbox sync.

### Webhook Endpoint Architecture

The application exposes platform-specific webhook receiver endpoints:

```
POST /webhooks/facebook/     ← Facebook & Instagram webhook events
POST /webhooks/youtube/      ← YouTube PubSubHubbub notifications
```

Each endpoint:
1. **Verifies the request signature** before processing. Unsigned or incorrectly signed requests are rejected with 403.
2. Parses the platform-specific payload.
3. Maps the payload to the internal `InboxMessage` model.
4. Enqueues a background job to process the message (deduplication, sentiment tagging, notification dispatch).
5. Returns 200 immediately (platforms require fast responses - typically within 5 seconds or they retry/disable the webhook).

### Signature Verification

| Platform | Verification Method |
|----------|-------------------|
| Facebook / Instagram | HMAC-SHA256. Facebook signs the payload with the App Secret. The receiver computes `HMAC-SHA256(app_secret, raw_request_body)` and compares it to the `X-Hub-Signature-256` header. Reject if mismatch. |
| YouTube | PubSubHubbub verification: on subscription, YouTube sends a `GET` challenge with a `hub.challenge` parameter. The endpoint must echo back the challenge. On notification, payloads are Atom XML - verify the `hub.secret` HMAC if configured during subscription. |

The App Secret used for Facebook/Instagram signature verification is the same credential stored in F-1.5 (Platform API Credentials). The verification function reads it from the `PlatformCredential` model.

### Webhook Registration

**Facebook / Instagram:**
- Webhooks are configured in the Facebook App Dashboard (developer console) by the platform developer (cloud) or self-hoster.
- Required configuration: Callback URL, Verify Token, and subscribed fields.
- **Cloud version:** Callback URL is `https://app.yourdomain.com/webhooks/facebook/`. Configured once by the developer in the Facebook App Dashboard.
- **Self-hosted:** Callback URL is `https://<self-hosted-domain>/webhooks/facebook/`. The self-hoster configures this in their own Facebook App Dashboard. The setup wizard (first-run) provides the exact URL to copy and step-by-step instructions.
- Verify Token: a random string stored as an environment variable (`FACEBOOK_WEBHOOK_VERIFY_TOKEN`). Used during Facebook's initial GET verification handshake.
- Subscribed fields: `feed`, `mention`, `messages` (for Pages), `comments`, `mentions` (for Instagram).

**YouTube:**
- PubSubHubbub subscriptions are created programmatically when a YouTube account is connected (F-2.5).
- The application sends a subscription request to YouTube's PubSubHubbub hub for the connected channel's activity feed.
- Subscriptions expire (typically 10 days) and must be renewed by a background job.
- Callback URL follows the same pattern: `https://<domain>/webhooks/youtube/`.

### Self-Hosted Considerations

- **HTTPS required.** Facebook and YouTube reject webhook callbacks to HTTP endpoints. Self-hosters must configure TLS at their reverse proxy.
- **Public URL required.** The webhook endpoint must be reachable from the internet. Self-hosters behind NAT or firewalls must configure port forwarding or use a tunnel.
- **Different callback URLs per deployment.** Each self-hosted instance has its own domain, so each must register its own webhook callback URL with Facebook/YouTube. The setup wizard generates the correct URLs and provides copy-paste-ready instructions.
- **Fallback to polling.** If a self-hoster cannot configure inbound webhooks (e.g., their server is not publicly accessible), the platform falls back to the polling-based inbox sync (every 5 minutes). Webhook configuration is optional - polling is always active as a baseline.

### Data Flow

```
Platform (Facebook/Instagram) → POST /webhooks/facebook/
  → Verify signature (HMAC-SHA256 with App Secret)
  → Parse payload (identify event type, page/account, message content)
  → Match to workspace (lookup SocialAccount by platform account ID)
  → Deduplicate (check platform_message_id against existing InboxMessages)
  → Create InboxMessage record
  → Record in-app notifications and queue enabled email or webhook deliveries
  → Return 200
```

---

## 11. Environment Variables

See [.env.example](../.env.example) and the [local setup](../README.md#local-development)
for the settings used by both processes.

## 12. Development

Use the Python 3.14 virtual environment for management commands and tests.
CI checks lint, formatting, types, PostgreSQL migrations, tests, deployment
settings, static asset collection and secrets.
