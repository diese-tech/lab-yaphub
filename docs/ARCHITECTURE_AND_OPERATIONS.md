# YapHub Architecture and Operations

This document preserves the implementation, reliability, telemetry, deployment, and operational notes that are intentionally too detailed for YapHub's user-facing `README.md`.

## Room Tracking Invariants

The temporary-room lifecycle is built around five rules, pinned by `tests/test_incident_regression.py`:

1. **A managed room that still exists is never forgotten.** If YapHub cannot delete a room it created, the tracking record stays. It blocks a second room for that owner and reconciliation retries cleanup.
2. **Tracking is removed only on proof.** The room was either deleted successfully or Discord answered `404 Not Found`. A `403` or `5xx` is not proof.
3. **Ownership is proved by ID, never by name.** Rooms resolve through persisted `channel_id` and `guild_id`; a similarly named channel is never treated as managed.
4. **Every destructive step is guild-scoped.** A record from one guild cannot resolve to a channel in another.
5. **Repeating an action cannot amplify a failure.** Duplicate voice events, repeated lobby joins, cleanup passes, and reconciliation passes are idempotent.

These rules were formalized after an earlier failure mode could leave orphaned duplicate rooms behind.

## Concurrency and Load Testing

`tests/test_load_stress.py` re-proves the lifecycle invariants under concurrent load, including hundreds of guilds and members executing through `asyncio.gather` against the real per-`(guild, member)` lock and SQLite storage layer. Only Discord network I/O is faked.

The load tests run as part of normal `pytest`, so they execute in CI on every push. Changes touching locking, storage, creation, cleanup, or reconciliation should continue to answer one question: **do the lifecycle invariants still hold at scale?**

The suite is mutation-tested. Removing the per-user creation lock produces the `displaced_active_room` critical log emitted when a tracking record is clobbered and fails `test_duplicate_join_storm_across_every_guild_blocks_every_extra_attempt`.

If the lifecycle gains a new concurrency invariant, such as a new lock, shared cache, or cross-request state, extend this suite rather than creating a separate load-testing process.

All SQLite access runs off the event loop through `asyncio.to_thread`.

## Permission Preflight

Before creating a room, YapHub preflights the permissions required for the operation and skips creation with an actionable log entry if the known requirements are not satisfied.

It checks:

- **Manage Channels** and **Connect** where the room will be created. For a categorized room, this is resolved against the destination category. For a top-level room, guild-wide permissions apply. `Connect` matters independently because `Move Members` does not let the bot place a member into a channel the bot itself cannot join.
- **Move Members** on both the lobby the member is leaving and the destination.

The preflight fails **open** when a permission cannot be read. It is a guard, not a guarantee: Discord remains authoritative and can still reject an operation, so rollback and reconciliation remain the actual safety net.

## Persistence and Reconciliation

YapHub persists guild configuration, profiles, active temporary-channel tracking, permission state, and telemetry in SQLite.

One active owned temporary room is enforced per user per guild. On restart, reconciliation removes stale records and deletes empty orphaned managed rooms. A room record is retained when deletion cannot be proven successful so cleanup can be retried safely.

Cleanup keeps the guild rotation and processes each guild's earliest-due work first. Real departure work takes priority over periodic reconciliation when their deadlines are equal. Periodic sweeps discover missing work without resetting an existing retry deadline. An unexpected cleanup error therefore waits the full 60-second retry delay; Discord-deferred work keeps its recorded delay. A fresh departure can still wake work immediately.

## Usage Telemetry

YapHub stores durable, privacy-safe usage telemetry separately from `active_temp_channels`. Operational room state answers what Discord resources exist now; telemetry answers what YapHub has done over time. Historical telemetry therefore survives normal room cleanup and reconciliation.

### Storage shape

Defined primarily in `services/telemetry.py` and `storage.py`:

- `telemetry_daily_counts`: one row per `(day, event_type)`, incremented per event. Storage grows with elapsed calendar days and event types rather than usage volume. Rolling 7-day and 30-day windows sum trailing UTC calendar days, including today.
- `telemetry_known_users` and `telemetry_known_guilds`: one row per distinct pseudonymous entity ever observed, enabling exact lifetime-unique counts without storing raw Discord IDs.

### Privacy boundary

Raw Discord user and guild IDs are not stored in telemetry. When `YAPHUB_ANALYTICS_SECRET` is configured, unique entities use keyed pseudonymous identifiers:

```text
user_key  = HMAC-SHA256(YAPHUB_ANALYTICS_SECRET, "user:"  + discord_user_id)
guild_key = HMAC-SHA256(YAPHUB_ANALYTICS_SECRET, "guild:" + discord_guild_id)
```

The prefixes separate the user and guild namespaces. HMAC is keyed so the values cannot be recomputed from public source code without the analytics secret.

Counter-only metrics such as room totals and reliability counters store no user or guild reference. `YAPHUB_ANALYTICS_SECRET` is optional. Without it, counter metrics continue normally while unique-entity recognition pauses and logs a warning. Telemetry is best-effort: telemetry failure must never affect the temporary-room lifecycle.

`storage.get_telemetry_summary()` is the aggregate read path and never returns pseudonymous keys.

## Public Stats Endpoint

The GitHub Pages landing page at `docs/index.html` displays adoption metrics from a small public JSON endpoint served by the bot via `services/stats_server.py`:

```text
GET /stats.json
```

### Why the bot serves the endpoint

The Railway bot service and static GitHub Pages site do not share a filesystem. Having the bot commit a generated `docs/stats.json` would require a repository-write credential in Railway and give the bot process write access to its own source. A read-only public endpoint has a smaller blast radius. `aiohttp` is already available through discord.py.

### Cached, not live

`services/public_stats.py` builds a snapshot from `get_telemetry_summary()` hourly using `STATS_REFRESH_INTERVAL_HOURS` from `config.py`. The snapshot is persisted to the single-row `public_stats_snapshot` table and copied to `bot.public_stats_cache`.

The HTTP handler reads only the in-process cache and never queries storage per request. This prevents unauthenticated HTTP traffic from competing with Discord operations for the shared bounded thread executor used for SQLite work.

During startup, `setup_hook` warms the cache from the durable snapshot so a restart does not need to wait for the next scheduled refresh. A failed refresh leaves the previous durable and in-memory snapshot unchanged. The landing page exposes the snapshot's `as_of` value so cached metrics are not presented as real-time data.

### Allowlisted payload

`build_public_snapshot()` explicitly lists public fields rather than returning an internal object and removing sensitive fields. Current public fields are:

- `rooms_created_total`
- `rooms_created_7d`
- `rooms_created_30d`
- `active_profiles`
- `as_of`
- `servers_served`, when unique-entity telemetry is available
- `unique_users_served`, when unique-entity telemetry is available

The endpoint never exposes raw or pseudonymous Discord identifiers, guild or user lists, or live `active_temp_channels` state.

When `YAPHUB_ANALYTICS_SECRET` is absent, `servers_served` and `unique_users_served` are omitted rather than falsely reported as zero. The landing page renders a missing value as an em dash. Other counters do not depend on the secret, so zero remains a valid value for them.

### Existing-guild backfill

When the analytics secret is first enabled, `backfill_known_guilds()` folds every guild with at least one configured profile into `telemetry_known_guilds`. This avoids reporting zero servers until an already-established guild happens to create another room.

The backfill is guarded against secret rotation. `telemetry_backfill_state` stores a SHA-256 fingerprint of the configured secret. Reusing the same secret is idempotent; detecting a different fingerprint skips the backfill and logs a warning rather than silently double-counting guilds hashed under the previous secret.

### Deployment

Enable public networking for the Railway service. The server binds to Railway's `$PORT`. Set the generated service URL as the `STATS_ENDPOINT` constant in `docs/index.html`.

If the stats server cannot bind, it logs the failure and the Discord bot continues normally. Public stats are supplementary and must never block core bot functionality.

## Railway Volume Setup

For the current SQLite deployment model, mount a persistent Railway Volume and place the database on that volume.

Recommended configuration:

1. Add a Railway Volume to the bot service.
2. Mount it at a stable path such as `/data`.
3. Configure either:

```env
YAPHUB_DATA_DIR=/data
```

or:

```env
YAPHUB_DB_PATH=/data/yaphub.sqlite3
```

4. Deploy the bot worker.

This preserves guild configuration, profiles, telemetry, and active temporary-channel tracking across restarts and deploys.

## Environment Variables

```env
DISCORD_TOKEN=your_discord_bot_token_here
YAPHUB_DATA_DIR=./data
# Optional explicit override; wins over YAPHUB_DATA_DIR:
# YAPHUB_DB_PATH=./data/yaphub.sqlite3
# Optional; enables pseudonymous unique-user/guild telemetry:
# YAPHUB_ANALYTICS_SECRET=
```

Never commit the Discord token or analytics secret to source control.

## Testing Checklist

- Bot starts without schema errors.
- Slash commands sync successfully.
- `/yap setup` creates a default lobby.
- `/yap profile create` creates an additional category-scoped section.
- Joining a lobby creates a temporary voice channel in the correct category.
- Leaving the last member deletes the temporary room.
- Restarting preserves occupied rooms and cleans empty orphaned rooms.
- A user with an existing occupied room is blocked from creating a second room.

Run the automated suite with:

```bash
pytest
```

## Startup Log Warnings

Three voice/configuration warnings have been investigated:

| Warning | Verdict |
| --- | --- |
| `PyNaCl is not installed, voice will NOT be supported` | **Benign for YapHub.** YapHub manages voice channels through Discord REST operations and does not open audio voice connections. Installing PyNaCl only to silence this warning would add an unnecessary native dependency. |
| `davey is not installed, voice will NOT be supported` | **Benign for YapHub** for the same reason. |
| `Privileged message content intent is missing` | **Resolved.** YapHub has no prefix-command surface that requires message content. `command_prefix` uses `commands.when_mentioned`, `help_command` is `None`, and the privileged message-content intent remains disabled. |

`tests/test_discord_configuration.py` pins these expectations, including a control test that verifies the message-content warning remains detectable.

## Known Constraints

- SQLite is the only persistence target in the current phase.
- Voice-state events cannot send true ephemeral notices.
- **Single worker only.** Locks are in-process `asyncio.Lock` objects and SQLite lives on one Railway Volume. Multiple replicas could independently create rooms for the same owner. Horizontal scaling requires the Postgres and distributed-locking work tracked in `ROADMAP.md`.
- Fallback duplicate-room notices depend on channel messaging availability and permissions.
- Earlier in-memory MVP owner-control behavior that is not represented in the current canonical implementation should not be treated as supported merely because it existed historically.
## Discord REST recovery (Release A)

All Discord REST traffic uses one admission coordinator, including login,
creation, moves, deletion, panels, permissions, reconciliation and command sync.
discord.py retains its ordinary bucket handling. An aiohttp trace checks every
attempt, including internal retries, before transmission. A confirmed bucket
restriction is keyed by bucket and major resource; global and unclassified
restrictions pause all REST traffic. Requests already sent cannot be recalled.

UTC retry deadlines are persisted in `api_cooldowns` before admitting more
requests and restored before login. Runtime waits use monotonic time. A positive
finite Retry-After is never shortened. Missing or malformed timing uses a local
60-second exponential wait capped at 15 minutes, not an assumed Discord quota.
After expiry, one authenticated read probes a global restriction; a local
restriction admits one eligible operation. Failed/cancelled probes remain paused.

Deferred cleanup preserves ownership records. An authenticated 404 or a verified
gateway deletion event establishes absence; missing cache entries do not.
Channel creation transport failures and 5xx responses stop hidden client retries:
the mutation may have succeeded. Operators must verify the result before retrying.
Release B adds durable waiting-user recovery and unique creation intents.
Pending joins are keyed by (guild, owner), limited to 500 overall and 50 per
guild, and retained while the user is waiting. Four lifecycle workers rotate
guilds, with one reserved for cleanup and one operation per guild at a time.
A later lobby join replaces the target. Configuration, permissions, membership
and ownership are checked again before execution and membership before movement.

An intent is persisted before create and its UUID is placed in the audit reason.
Returned channel ID and ownership commit together. Deferred movement keeps the
owned room protected from reconciliation. A departure queues cleanup instead of
moving the member back. Panel backfill resumes without creating another room.
Successful lifecycle telemetry commits once with the intent completion.

A lost create response, 5xx, cancellation after transmission or interrupted
tracking write leaves an unresolved intent that blocks another create for that
owner. Exact attributable audit evidence can attach the channel automatically.
Staff with Manage Channels can inspect `/yap recovery list`, then use
`/yap recovery resolve intent_id:<uuid> verified:true channel:<exact room>`.
Omit channel only after verifying no room exists. Matching room names is never
sufficient evidence. These commands cannot be delivered through a blocked REST
path; the unresolved intent remains durable until verification is possible.
Startup/reconnect scans enqueue members still in configured lobbies; unavailable
guild/member cache state waits for evidence instead of declaring departure.

The HTTP listener starts before Discord login. `GET /healthz` reports process
liveness; configure Railway health checks to use it. `GET /readyz` returns 503
while starting, disconnected, or globally restricted; local restrictions report
partial availability. `GET /status.json` serves an in-memory aggregate snapshot,
including observation/retry times and rolling request/error counts. Public reads
perform no Discord or SQLite calls and expose no guild/user identifiers.

`api attempt`, `api rejected` and `api recovered` log normalized routes, status,
duration and allowlisted bucket/scope/Cloudflare metadata. Never log credentials,
request bodies or raw webhook URLs. A Cloudflare request ID is evidence for
correlation, not proof that another Railway tenant caused the restriction.

## Rollout and recovery gates

Use Python 3.13 and the pinned Discord/aiohttp versions. Before each rollout,
create a WAL-consistent SQLite backup with the backup API and verify its integrity:

```powershell
python -m scripts.backup --database /data/yaphub.sqlite3 --output /data/backups/recovery-a.sqlite3
```

Keep one production worker, no deployment overlap, and preserve all known retry
deadlines. Additive tables are retained on rollback. An older revision that does
not read durable cooldowns must not be restarted before those deadlines expire.
A deployment marked SUCCESS is not acceptance: require gateway readiness and a
complete create/move/panel/leave/cleanup flow in SAL and YSL with coordinated test
users, followed by 24 hours of observation. See issue #31 and ROADMAP.md.
## Error snapshots in Railway

### Empty-room cleanup timing

Filter deployment logs by the exact channel ID. Use the application's timestamp inside each message; Railway's ingestion timestamps can batch several events together.

- `temp_room last_member_left`: a human channel-change event arrived and the tracked room's cached member list was empty. This is emitted before storage awaits and measures gateway receipt, not the exact moment the user's client disconnected.
- `temp_room cleanup_enqueued`: that empty-room cleanup was persisted. The gap from `last_member_left` includes departure handling and storage work.
- `temp_room cleanup_started`: a worker picked up cleanup and observed an empty cached room. The gap from enqueue shows queue/worker waiting; `source` distinguishes departure work from periodic reconciliation.
- `temp_room delete_started`: YapHub is about to call Discord's channel deletion method. The gap from worker pickup includes tracking/protection checks and channel resolution. Existing `api transmission`, `api attempt`, `gateway_deletion_confirmed`, and `cleanup_ok`/`reconcile_cleanup_ok` logs cover the REST attempt and completion.

`cleanup_deferred` identifies creation protection or the minimum-room-age guard. `cleanup_retry_scheduled` records the actual retry delay after API/runtime deferral or an empty room remaining tracked. These events use guild/channel IDs and contain no member names; only the paired open/close lines below do. None of them add message contents, credentials, or extra Discord requests. Compare the latest matching departure and subsequent attempts; members can rejoin and leave again before deletion. Bot-member events remain excluded by the existing handler guard. These logs cannot measure the client-visible removal delay.

### Paired room open/close lines

Each room logs one line when YapHub starts tracking it and one when its tracking record is removed:

```text
temp_room opened "Sir_Scoobthy" (1/2) user=42 guild=1 channel=500
temp_room closed "Sir_Scoobthy" (2/2) user=42 guild=1 channel=500 open_for=3h05m via=departure
```

Search by `channel=<id>` to match a pair; names are not unique. The name is the opener's server display name captured at open. It is stored with the room, so both lines show the same name and user ID through renames, ownership transfers and restarts. The name is JSON-quoted so it cannot forge a log line.

`via` says which path removed the record. Several paths can race after a deletion; only the one that actually removes the record logs the close:

- `departure`: cleanup after the last member left.
- `channel_delete`: Discord's gateway reported the channel deleted, by YapHub or by anyone else. It can arrive before `departure` is recorded, so it does not by itself mean a manual deletion.
- `cleanup_queue`: the periodic cleanup pass deleted an empty room, including one whose member could not be moved in.
- `not_found` / `not_voice_channel`: the tracked channel no longer exists, or is not a voice channel.

`reconcile`, `replaced_missing`, `replaced_empty` and `create_rollback` exist only on the older direct create/reconcile path, which production no longer calls.

A `(1/2)` without a `(2/2)` normally means the room is still open or its cleanup is stuck. Before concluding that, check for `storage displaced_active_room` (a record overwritten without a close line), a process stop or crash at the moment of closing, and whether the bot was removed from the server (its records are kept). A stop at the moment of opening can likewise lose the `(1/2)` of a room that later logs a named `(2/2)`. Rooms opened before this release have no `(1/2)` and close as `"unknown"` with `user=unknown`. A quoted `"unknown"` with a real user ID means the opener was not cached when recovery attached the room. Railway's log retention limits how far back pairs can be searched: an old room's `(1/2)` may have expired.

These lines and the `active_temp_channels` table hold the opener's display name and Discord user ID. The lines are private operational logs; neither value is ever added to public stats or telemetry. The database row is deleted when the room closes, but log lines last until Railway's retention expires and database backups keep the rows they captured. Redact names and IDs before sharing logs.

### Diagnostic snapshots

Search production logs for `diagnostic_snapshot`. Each entry is one JSON record
with a schema version and unique `error_id`; Railway's log timestamp records when
the failure was observed. These are private operational logs, separate from public
stats and aggregate analytics.

Snapshots cover room-creation preflight permission failures, rejected room creates
and moves, blocked panel publication, lifecycle worker operation failures, managed
room deletion failures, profile/reset lobby deletion failures, and unhandled slash
command or room-panel actions. Other existing log messages do not automatically
receive a snapshot.

The record includes the guild ID and cached guild name, bot ID, relevant room,
lobby and category IDs, operation, and (where available) profile/intent IDs and
lifecycle phase. `permissions` contains the bot's effective grants at guild,
lobby, category and room scope. Compare these scopes to see whether a permission
is absent server-wide or denied on a particular channel/category. It does not
identify which individual overwrite caused the effective result.

`missing_permissions` preserves the existing preflight's missing-permission list;
it is not an exhaustive permissions audit. `http_status`, `discord_code` and
`exception_type` describe rejected Discord calls without copying response bodies.
A 403/50001 means Missing Access; 403/50013 means Missing Permissions. Cached
permissions can differ from Discord's state at request time. Null values mean
unknown/not applicable, never proof of a grant or denial.

Snapshots use cached objects only: no new Discord requests, database writes or
background jobs. They exclude bot/interaction tokens, command arguments, message
content and exception messages. Guild names are bounded and JSON-escaped, and
permission fields use an allowlist. Existing exception traceback logs remain
alongside snapshots; redact operational IDs and any sensitive text before sharing
logs publicly. If collection fails, `diagnostic_snapshot collection_failed` is
logged and the original error handling continues.

To investigate: search by `guild_id`, then inspect the event's operation, missing
permissions and effective scope grants. Correlate nearby request and lifecycle
logs using channel/intent IDs and timestamp. A later success in another guild
does not establish recovery for the failing guild. No snapshot can reconstruct
the server behind older context-free errors.

Validation uses mocked Discord permission/HTTP failures and the existing lifecycle
suite. Deploying the code is required before new production errors include these
fields. Rollback is a code revert/redeploy; there is no data migration or stored
diagnostic state to undo.
