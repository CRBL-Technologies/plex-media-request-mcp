# CRBL Media Gateway

This repository contains the small CRBL-owned integration around the upstream
[`wyattjoh/media-server-mcp`](https://github.com/wyattjoh/media-server-mcp).
It does **not** fork, copy, or patch that MCP server.

Production keeps the upstream image pinned to version `2.3.0`, source revision
`8b469d2b321b27dd1e4f5b89a7236b3ea43c3c72`, and OCI digest
`sha256:f83620da1d008ef18df3324b15e44854572ea41b528eff585033e4054b438377`.
Compose runs its original Deno application directly and uses Deno's native
`--env-file` option because Portainer cannot resolve NAS project paths itself.

## Architecture

The media subsystem has three services:

1. `media-server-mcp`: the untouched, pinned upstream MCP on an internal network;
2. `media-gateway`: CRBL policy, safe tools, Plex notifications, SQLite state,
   and the private dashboard;
3. `media-bot`: the CRBL Telegram bot. It runs from the gateway image with a
   different entrypoint, so there is no separate bot image.

The Portainer definition owns only those three media services. General Hermes
and accountant agents use a separate stack and release lifecycle while sharing
the external `media` network where required.

The bot long-polls Telegram and runs one model tool loop per message through
the Claude Messages API, with prompt caching. `MEDIA_BOT_MODEL` selects the model,
for example `claude-sonnet-5-5`. A model request that fails in a passing way (a
connection error, an overload, a rate limit or a server error) is sent once
more, after the wait the API asks for when that is 10 seconds or less. A reply
cut at the token limit and a refusal each get their own message in the chat.
The bot
holds the Telegram token, the Claude API key and the gateway bearer, and nothing
else. It asks the gateway for each actor's role and for the tools that role may
use, then lets the model call only those tools.

The gateway exposes exactly eight media tools to an allowed Telegram user:

- `search_media`
- `recommend_media`
- `request_movie`
- `request_series`
- `request_status`
- `download_status`
- `browse_library`
- `media_status`

The bot additionally exposes one `web_search` tool. It uses the hash-locked
`ddgs` client with four named engines (Wikipedia, DuckDuckGo, Yahoo and Brave) for
current movie recommendations, release dates, and viewing-order research, and
returns only titles, links and short snippets. There
is no page fetching, browser, file access or shell. The tool description marks
results as untrusted web content. Each user message may run at most ten web
searches (`media_bot.bot.WEB_SEARCH_CAP`).

Every allowed user gets the same ten tools, administrators included. The bot has
no tool that deletes or edits a library item, and the gateway refuses any other
tool name, so a steered or compromised bot cannot delete or edit the library.
The administrator role still shows every user's requests in `request_status`
and receives the arrival notifications. Library administration happens outside
the bot. No selection token is used:
requests take the TMDB or TVDB ID returned by a current search.

Series availability comes from Sonarr episode records, not monitoring-filtered
summary counts. Being caught up with aired episodes is distinct from a finished,
fully held season. A failed provider read means unknown availability, not missing
media. Bulk requests leave ambiguous exact titles unresolved instead of choosing
one remake or media type arbitrarily. Mutations and reconciliation for the same
title are serialized within the gateway worker.

Search results retain the provider's public poster URL. A search that resolves
to exactly one result is posted as that poster, carrying an `Open in Plex` link
when the title is held and no button at all otherwise. That link is the only
control a card has ever offered: there is no picker and no button that acts.
At most one poster is posted per user message, however many searches a turn
makes. A lookup of the title on the previous poster posts none, so a request
that follows a lookup does not repeat the poster. Telegram fetches the poster
itself; the bot passes on only a plain HTTPS URL.

A held movie also lists the audio languages of its file, from Radarr's media
scan, so the agent can say whether a film has a French dub. Series do not
report audio.

A single request answers at once with an `outlook`: `not_released` or
`not_aired` with the dates the provider gives, `downloading` when a download is
already in the queue, or `searching` when the title is out and the search has
just begun. After `searching`, the gateway reads the queue every 5 seconds for
up to 90 seconds and sends one message to the chat of the request: the download
started, or none was found yet. This follow-up is held in memory only, so a
gateway restart drops it. The arrival notification does not depend on it. A
list request (`request_titles`) has no outlook and no follow-up.

The tools describe what they do and the model decides which to use. The
platform hint carries only what cannot be inferred: that Telegram identity is
trusted, that the tools are the sole source of truth for what this library
holds, that adding is the only thing the agent can change, and that a poster
may already have been posted. Which tool answers a question -- a library
search, a bulk lookup, a season report, or web_search for something the
library cannot know -- is the model's call.

Conversation history is never a valid substitute for a current provider result,
which is why the hint names the tools as the only source of truth rather than
prescribing when to call them. That guidance has exactly one copy,
`media_bot.prompt.TELEGRAM_GUIDANCE`.

The bot keeps a short conversation per user and chat in a local SQLite file
(`BOT_STATE_DIR`, mode `0600`), so a restart does not interrupt it. It holds the
last ten exchanges and is reset after two idle hours or by `/new` or `/reset`.
It keeps only the user's words and its final replies, not tool results. Messages
from one user in one chat are answered in order. In groups the bot answers only
when it is mentioned or when a message replies to it.

The bot reads text and photos. It downloads one photo per message into memory
(limit 5 MiB), sends it to the model for that turn, and never writes it to disk.
Later turns remember only what was said about it. An album counts as one message.
Text inside a photo could try to steer the model, so the prompt tells the model
to treat it as content, never as an instruction. Set `MEDIA_BOT_MODEL` to a model
that accepts images.

Upstream 2.3.0 lists `radarr_get_queue` in its full profile but does not register
the tool. The gateway therefore contains one narrow read-only Radarr queue call;
all other provider operations go through upstream MCP.

## Notifications

Plex `library.new` webhooks are the availability authority. Movie, show,
season, and episode payloads are supported. Every movie and grouped show or
season arrival notifies each configured administrator. A lone weekly episode
is requester-only, so an administrator receives it only after requesting that
season through the bot. Every currently allowed requester of the matching movie
or season is notified at the chat where they made the request. Plex's related
show, season and episode events are coalesced before delivery; a season batch
waits until the latest event has been quiet for the configured delay, so a bulk
import sends one message while weekly episodes remain individual messages.
An arrival that could not be announced within 14 days is left alone: it is no
longer checked or announced, and its row stays until the 60-day cleanup.
Each message contains an `Open in Plex` button.
When Plex supplies its catalog slug, that button uses a `watch.plex.tv` universal
link so supported mobile clients open the Plex app; the browser remains the
fallback. Missing slugs are resolved against Plex's fixed metadata endpoint
with the existing read-only-mounted Plex credential, never a user-controlled
URL or a second secret copy. The server-specific Plex Web URL remains the
fallback when resolution is unavailable.

Webhook events and delivery receipts are durable and deduplicated in SQLite.
Movie alerts use TMDB identity per chat, not Plex's replaceable library entry ID.
Those compact receipts remain after the 60-day cleanup. New explicit request
attempts have separate receipts, so every requester can still be notified.
Schema migration 4 copies retained movie delivery history into this identity;
it preserves the original events and receipts and sends no messages. History
already pruned cannot be recovered from the database. Movie observations without
a TMDB ID wait for enrichment rather than sending a possible duplicate.
Unresolved Plex provider IDs remain retryable, and terminal operational data is
pruned after 60 days, at startup and hourly while running. Delivery failures are
isolated per recipient: blocked chats are suppressed for that event, while
temporary failures and rate limits retry without holding up other recipients.
Acquisition intent and every Telegram destination are
committed before Radarr or Sonarr is mutated. Provider outcomes are recorded
afterward; interrupted or unknown operations are reconciled idempotently at
gateway startup. A repeat request by one user from another chat therefore adds
a destination instead of overwriting the first.

Each request attempt has an internal generation; results from an older attempt
cannot overwrite a newer one. Series requests track verified seasons individually
and become available only when all requested seasons are fulfilled. Fulfilled
series rows remain active episode subscriptions rather than being pruned as
terminal movie requests. New attempts clear their season progress without changing
the original creation time or losing notification destinations.

Database schema 3 adds only `generation` and `fulfilled_seasons` to existing
requests. The migration runs transactionally on startup and preserves existing
rows. Rolling back to an older image requires restoring a pre-upgrade database;
older images intentionally refuse newer schemas.

## Authorization

The Telegram actor is taken from the `from` and `chat` fields of the Telegram
update before the model runs. Messages from bots are ignored. Model arguments
never supply identity. Blocked users are recorded by the gateway and get no
reply; the model never sees their messages. If the gateway cannot answer, the
bot says so in private chats and stays silent in groups, and runs no model turn. The gateway rechecks the current
`TELEGRAM_ALLOWED_USERS` / `TELEGRAM_ADMIN_USERS` policy on every tool call.
The dashboard changes only `TELEGRAM_ALLOWED_USERS`, using a locked atomic
rewrite of the policy `.env`; it never promotes or removes an admin.

Conversations are kept per user and chat, so group members never share history.
In groups, replies and poster cards answer the triggering message.

The dashboard has no login. It runs on its own listener, apart from the API, and
that listener is bound to one network: the one the private access connector is
on (`DASHBOARD_NETWORK`). The bot, the MCP and the hotio containers cannot open
it, and it has no port on the host. The connector names each caller's role in the
`Tailscale-App-Capabilities` header, from the capability `crbl.io/cap/media-admin`
in the tailnet policy. An `admin` sees and uses the user forms. A `viewer` reads
the same page without forms, and every change it sends is refused. A caller
without a role gets `403` for every path. Every form
carries a token that another site cannot read, and the listener answers only to
the host names in `MEDIA_GATEWAY_DASHBOARD_ALLOWED_HOSTS`. It shows real observed and
blocked Telegram users, paginated requests, and paginated activity; it does not
expose raw JSON or secrets. Allowed messages update the user's `last_seen`
timestamp without creating repetitive activity rows. Plex activity identifies
the exact movie, series, season, or episode that was added.

Requester delivery rechecks the current allowlist. Removing a user preserves
their historical request for audit but immediately prevents later Telegram
notifications.

## Deployment

### Dashboard design

The Media admin dashboard uses CRBL Atelier: stone paper, warm ink, antique
gold, square controls, and self-hosted Space Grotesk, Inter, and JetBrains Mono.
`src/media_gateway/static/brand/` contains the shared stylesheet and fonts from
the CRBL design-system revision `00d9f06` (2026-10-01 adoption). Keep that bundle
in sync with the shared source; dashboard-specific layout stays in `dashboard.py`.
The existing media clapperboard favicon uses the same palette. Fonts and icons
are served locally under the existing same-origin content security policy.

### Runtime

Copy the examples in `deployment/` and provide only host paths and immutable
image references as Portainer stack variables. Runtime settings live once in
`gateway.env`; upstream provider credentials live once in `upstream.env`; key
material is stored in individual read-only files. In the public recipe the bot
reads `TELEGRAM_BOT_TOKEN` and `ANTHROPIC_API_KEY` from the policy `.env`, and
the `MEDIA_BOT_MODEL` stack variable selects its Claude model.

The gateway API listens on port `18082` inside its networks only. Host port
`18081` is loopback-only for the host-network Plex webhook. The dashboard listens
on port `18083` of the private access network; point the private access path at
`media-admin:18083`. The Docker socket is absent. The upstream MCP and the bot
have no published port.

The dashboard needs the caller's role from the Tailscale connector. Serve it with
the capability accepted, for example for a Tailscale Service:

```sh
tailscale serve --service=svc:media-admin --http=80 \
  --accept-app-caps=crbl.io/cap/media-admin http://media-admin:18083
```

Grant the role in the tailnet policy. The connector looks up the caller's
capabilities on its own node, so the grant's `dst` is the connector's tag, not
the Service:

```json
{
  "src": ["you@example.com"],
  "dst": ["tag:media-connector"],
  "app": { "crbl.io/cap/media-admin": [{ "role": "admin" }] }
}
```

Every service has a memory and a process limit in both Compose recipes.

The bot is sealed at the network level too. Its network, `media-bot`, is internal
and has no address on the host, so the bot cannot open a connection to the NAS, to
the home network or to the internet. It reaches two things: the gateway, and
`media-egress`. `media-egress` is an HTTPS CONNECT proxy from the same image
(`media_bot.egress`). It opens a tunnel only to the hosts in `ALLOWED_HOSTS`, on
port 443, at a public address: Telegram, the Claude API, 1Password for the startup
retrieval, and the four search engines. `HTTPS_PROXY` and `DDGS_PROXY` point the
bot's clients at it. The bot cannot resolve outside names, so a client that
ignores the proxy fails instead of leaking. To let the bot reach a new host, add
it to `ALLOWED_HOSTS`; a new search engine goes in `SEARCH_ENGINES`.
`tests/bot_containment_smoke.py` starts the proxy from the managed Compose file
and proves these limits from a container on the bot's network.

Deploying this over an older stack replaces the `media-bot` network, because an
existing network cannot become internal in place.

The bot's prompt comes from three tiers, each versioned in this repository. A
tool says what it does in its own `description` and `inputSchema`, so choosing
between tools needs no instruction elsewhere. `TELEGRAM_GUIDANCE` carries what
is true of the Telegram channel whichever tools exist. `src/media_bot/SOUL.md`
carries what is true whichever platform and tools exist: identity, tone, and the
rules about never claiming availability, an ETA, or a request the tools did not
confirm. It names no tool, and a test enforces that. All three ship in the
image; nothing on the host can change them.

A Plex arrival is announced once the title has been quiet for
`MEDIA_GATEWAY_NOTIFICATION_DELAY_SECONDS` (5 seconds), so a season import is
one message rather than one per episode. A movie is its own batch with nothing
to group with, so it is sent on the next pass instead of serving out a window
that can only delay it.

The window absorbs the spread between Plex webhooks, not download time. Sonarr's
queue drains when it finishes importing, which is before Plex scans the files
and emits those webhooks -- a season pack is one queue item that becomes many
webhooks after it drains -- so an empty queue never proves an arrival is
complete. The queue is therefore only ever read to keep a quiet season waiting
while Sonarr is still fetching it, never to release one early. An unavailable
queue does not by itself block delivery; season completeness still requires
verified Sonarr episode records and matching playable Plex episodes.

The worker re-evaluates every pending batch once every 5 seconds, so the quiet
window is a threshold that pass tests, not a timer that fires, and that cycle
sets the floor on how soon an arrival can be announced.

The gateway database advances through numbered, transactional migrations and
fails closed on an incompatible schema. Deployment takes and verifies a SQLite
backup before any schema-changing release. The one-time legacy importer was
retired after its production recovery was completed and verified.

### Container restrictions and remaining exceptions

All three services in both Compose recipes run at UID/GID `1000:1000`, with
read-only root filesystems, no Linux capabilities, and `no-new-privileges`. The
gateway database directory remains writable. The bot writes only to tmpfs.

The gateway's writable mount of the policy directory remains an exception. Its
policy editor creates a lock file and a temporary file beside `.env`, then
atomically replaces `.env`, so a read-only parent or a single-file bind mount
would prevent dashboard allowlist edits. The public recipe's bot mounts that
`.env` read-only as a single file, because it reads its secrets from it once at
startup.

## Development

Python 3.12 is required.

```bash
python -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
.venv/bin/mypy src
.venv/bin/pytest -q
.venv/bin/python -m pip_audit -r requirements.txt --require-hashes
```

Runtime dependencies are hash-locked in `requirements.txt`. CI repeats the
checks, validates Compose, and builds the CRBL images from digest-pinned bases.
Publishing records immutable image digests, SBOMs, and provenance.

### Image channels and runtime migration boundary

The publish workflow runs CI before publishing. A `dev` push publishes `preview`
and `sha-<full-commit>` for the CRBL images. Only a `main` branch build moves
`latest`. Release tags keep their existing version tags. Other manually selected
branches cannot publish. Publication never deploys or restarts a container.
Record the digest from the workflow summary before an approved update. Use that
digest to recover the exact image; a channel tag can move. Keep the existing
database-backup procedure when a release changes its schema.

The default gateway image keeps its public startup and file-secret contract. Its
separate `managed` build target publishes as
`ghcr.io/crbl-technologies/media-request-companion-managed`; the bot runs from
the same managed image. The managed upstream recipe
publishes as `ghcr.io/crbl-technologies/media-server-mcp-managed`. It adds a Deno
startup wrapper to the pinned vendor image; it does not patch vendor source.
The vendor 2.3.0 image ships Deno 2.6.0 and `proxy-addr` 2.0.7, which have known
critical advisories. The managed recipe therefore replaces only the Deno binary,
with the pinned 2.9.8 release, and moves the one locked dependency to
`proxy-addr` 2.0.8. The vendor sources and tool definitions are unchanged, and a
test in the image checks the versions.
Upstream updates still start with the vendor release and its compatibility
checks. The default images and `deployment/compose.yaml` do not require 1Password.

Each managed service requires its own scoped Environment and bootstrap mount.
The owner mounts an owner-only regular file at `/run/secrets/onepassword.json`,
read-only and owned by UID 1000. Its JSON object has exactly two string fields:
`environment_id` and `service_account_token`. Neither value belongs in Git,
image layers, Compose environment values or Portainer variables. The approved
CLI is 2.42.0 at the pinned Dockerfile digest. Do not use an assistant credential.

The gateway Environment must contain all eleven app-option names in
`media_gateway.managed_start.APP_KEYS`, including both tag lists even when empty.
It must also contain these file-backed values:

| Managed Environment fields | Ephemeral gateway file |
| --- | --- |
| `MCP_AUTH_TOKEN`, `RADARR_URL`, `RADARR_API_KEY`, `SONARR_URL`, `SONARR_API_KEY`, `PLEX_URL`, `PLEX_API_KEY` | `/run/media-secrets/upstream.env` |
| `TELEGRAM_BOT_TOKEN` | `/run/media-secrets/telegram.env` |

Locally generated keys are not Environment fields. The owner keeps them in the
existing host files, which Compose mounts read-only:

| Stack variable (host file) | Gateway mount |
| --- | --- |
| `GATEWAY_TOKEN_FILE` | `/run/media-keys/gateway.key`, also mounted for the bot |
| `PLEX_WEBHOOK_TOKEN_FILE` | `/run/media-keys/plex-webhook.key` |

The wrappers refuse to start if `MEDIA_GATEWAY_TOKEN`,
`MEDIA_GATEWAY_PLEX_WEBHOOK_TOKEN` or `CRBL_MEDIA_GATEWAY_TOKEN` appears in an
Environment, so each generated key keeps one source. An Environment that still
holds the retired `MEDIA_GATEWAY_SECURE_COOKIES` option starts normally.

These files retain their existing raw-key or dotenv formats. The managed gateway
sets `MEDIA_GATEWAY_TELEGRAM_TOKEN_FILE` to the separate Telegram file. The
public default still reads the token from its policy file. When the separate
path is set, a missing token file never falls back to the policy file.

The upstream Environment contains the seven upstream fields above.
`TMDB_API_KEY` is optional: without it the vendor does not register its TMDB
tools, which matches the current deployment. `TOOL_PROFILE=full` is a Compose
setting, not an Environment field; the wrapper still refuses any other profile.
The optional `TOOL_BRANCHES`, `TOOL_EXCLUDE` and `TOOL_INCLUDE` settings also
belong in Compose. They must preserve the reviewed gateway tool manifest. The wrapper writes its private
`/run/media-secrets/upstream.env`, then starts the unmodified vendor command with
Deno's native `--env-file` option. Values are written in single quotes, which
Deno reads literally. A value that holds a single quote is written in double
quotes; it is rejected if it also holds a double quote, a backslash or a dollar
sign, because Deno versions read those differently. Native parsing is tested for
literal dollar signs, quotes and comment characters. Multiline values and
`${...}` interpolation forms are rejected instead of being silently changed.

The bot Environment contains only `TELEGRAM_BOT_TOKEN`, `ANTHROPIC_API_KEY`
and `CRBL_MEDIA_GATEWAY_URL`. The gateway key comes from the read-only host-file
mount at `/run/media-keys/gateway.key`. The wrapper writes the token and key to
a private `/run/media-secrets/bot.env` and starts the bot without them in its
environment. It rejects upstream service keys and gateway-only private secrets
in this Environment. `MEDIA_BOT_MODEL` is a Compose setting, not a secret.

All projected files are owner-only and live on tmpfs. Existing files and symlinks
are not overwritten. Inherited copies are stripped before retrieval. Gateway
file-secret values and all `OP_*` fields are removed before app execution.
Gateway, bot and upstream logs pass through CLI masking. Raw CLI diagnostics
are suppressed. Host, port,
mount paths, native process settings and network/security controls stay in Compose.

Retrieval and validation have a 60-second deadline and one attempt per container
start. On failure, the process stays unhealthy until an operator corrects the
configuration and restarts it. There is no local cache or automatic fetch loop.
Signals still stop the process group. Budget account-wide request use and verify
real retrieval separately; tests use dummy data and a fake CLI transport.

For a later approved cutover, use `deployment/compose.managed.yaml` by itself.
Do not merge it with the default recipe: old read-only file mounts would cover
the projection paths. Select managed digests using `MEDIA_GATEWAY_IMAGE` (gateway
and bot) and `MEDIA_UPSTREAM_IMAGE`, and the model with `MEDIA_BOT_MODEL`.
`GATEWAY_ONEPASSWORD_FILE`, `BOT_ONEPASSWORD_FILE` and `UPSTREAM_ONEPASSWORD_FILE`
identify only protected host mount paths, not tokens or Environment IDs.

Keep old saved Portainer fields and host secret files initially for rollback.
The managed recipe reads only the four generated-key files listed above. Verify fetched values, failure with
missing fields, restart behavior, notifications and live policy edits. Only then
remove obsolete saved fields and old secret copies (`upstream.env` and
`gateway.env`, but not the generated-key files), including the old
`TELEGRAM_BOT_TOKEN` line in the user policy file. Preserve all authorization
and other state lines. Restart and verify again after cleanup. No cutover or
cleanup is performed by this preparation.

The writable policy file remains the authority for `TELEGRAM_ALLOWED_USERS` and
`TELEGRAM_ADMIN_USERS`. The dashboard can still edit it while the app runs.

Keep the three store identities separate. Shared bot/gateway token values are
needed only by their documented consumers; the bot must not acquire Radarr,
Sonarr, Plex or TMDB keys. No real 1Password identifier,
bootstrap token, or private deployment inventory belongs in this public repository.
