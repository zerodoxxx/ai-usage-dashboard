# Shared usage database

The dashboard's only usage source is `~/.local/share/ai-usage/usage.db`. Set `AI_USAGE_DB_PATH` to override it. Writers also accept `--db`. Native writers initialize empty databases and upgrade recognized unversioned AGY databases to version 1. They reject unknown layouts and newer versions. The optional T3 importer is a writer. Dashboard requests and status checks open the shared database read-only.

## Schema

`native/writer/schema.sql` defines the schema. The writer records version 1 in `PRAGMA user_version`. This schema version is separate from the per-row token semantics version.

| Table or view | Purpose |
|:--------------|:--------|
| `sessions` | One snapshot per `session_id`: provider, model, title, timestamps, token totals, call counts, cost fields, and allowed metadata |
| `token_events` | Per-call usage with model, timestamp, event identity, cost, and metadata; unique on `(session_id, step_index)` |
| `usage_capture_state` | Provider backfill state: `enabled`, `backfill_completed_at`, and `updated_at` |
| `provider_daily_summary`, `provider_model_summary` | Summaries grouped by provider and day/model |
| `daily_summary`, `model_summary` | Legacy Antigravity-only views |

Canonical providers are `codex`, `claude-code`, and `antigravity`. Codex IDs are stored as `codex:<native-id>` and Claude IDs as `claude-code:<native-id>`. **AGY session IDs remain raw**, preserving compatibility with the external tracker. Reads return native IDs. Old rows without a provider column are treated only as Antigravity data. The first writer checks the original columns and unique keys, adds the missing version 1 fields and indexes, and sets the schema version in one transaction. Existing usage and custom views are preserved.

Some databases contain both `<native-id>` and `antigravity:<native-id>` for the same AGY conversation. The dashboard combines them before applying date filters. It matches calls by event ID or, when both IDs are missing, by instant, model and normalized token counts. A call without a timestamp uses its own snapshot's session time. The same matches determine which reported charges count toward the bill.

Both usage tables retain input, cached input, output, reasoning output, cache writes (including 5-minute and 1-hour splits), and total tokens. Session activity fields support filtering; events preserve missing timestamps through `timestamp_missing`. `metadata_json` uses an allowlist for token provenance, capture revisions, response identities, and safe TPS facts. Transcript bodies, prompts, responses, and tool-output text are not stored.

## Token and cost semantics

New snapshots written through the shared API, including the current AGY writer, use `usage_semantics_version=2` and `cache_write_mode='additive'`:

- `input_tokens` includes uncached input and cached reads.
- `cached_input_tokens` is a subset of input.
- `cache_write_tokens` is separate input, added once; lifetime fields split that count.
- `output_tokens` includes reasoning output; reasoning is a subset.
- Codex can report either `input + output` or `input + output + cache writes` as `total_tokens`. SQLite keeps either value in both tables. The dashboard adds the components for its usage and cost estimates and exposes the original session count as `reported_total_tokens` when the counts differ.
- When Codex reports more tokens than the input, output and cache writes explain, the excess stays on the original call. It contributes to token totals without an invented component or rate.

Older Python writers sometimes added missing session usage to the last retained call's `total_tokens` without changing that call's detailed counts. When the Codex or Claude session breakdown accounts for the difference, the dashboard prices those components at the session time. Any remaining unexplained tokens stay on the original call. This calculation leaves the stored rows unchanged.

Legacy AGY rows use semantics version 1 and `cache_write_mode='embedded_in_input'`. Their cache-write estimate is already included in input and total. Readers preserve those totals but zero the cache-write fields to prevent double counting. The current AGY writer emits additive snapshots with zero cache writes: no cache-write field has been observed in agy's recorded usage, so AGY cache writes are recorded as 0.

The **cache hit rate** is `cache read / (uncached input + cache read + cache write)`, as a percentage. When a record has zero cache writes, this reduces to cache read / (uncached input + cache read). Claude previously showed about 100% because cache writes were left out of the denominator. The SQL views `provider_daily_summary` and `provider_model_summary`, and the legacy AGY-only `daily_summary` and `model_summary`, use the same definition, counting `cache_write_tokens` only for rows whose `cache_write_mode` is `additive`.

The **estimated flag is metadata**, not a standalone table column: `metadata_json.estimated` and `token_source` distinguish token provenance. Current AGY snapshots take their counts from one of three sources per session (see [Writers and hooks](#writers-and-hooks)). Snapshots built from usage that agy recorded set `estimated: false` and `token_source: "reported"`, with `token_origin` naming the source (`agy-conversation-db` or `agy-transcript-json`). Only the transcript-text fallback sets `estimated: true` and has no `token_origin`; legacy AGY reads default to estimated. Codex and Claude default to reported token counts. Being stored in SQLite does not make estimates reported.

Cost provenance is separate. `cost_usd` retains the compatible payable/estimated amount; `cost_source`, `reported_cost_usd`, `cost_cached_estimate_usd`, `cost_uncached_usd`, `savings_usd`, and `cost_currency` retain the distinctions. A calculated cost remains estimated even when its token counts are reported. Unknown rates remain unpriced.

The AGY hook prices using the bundled catalog and local feed cache. A missing rate leaves the usage unpriced. The SQL summaries use the saved cost. The dashboard can reprice estimated usage using newer rates.

## Writer contract

Writes replace full session snapshots and their event lists atomically; they are not token deltas. Replaying a snapshot cannot add the same session twice, and a shorter corrected snapshot removes old tail events. Stable event IDs support deduplication. Codex/Claude capture revisions prevent an older parse from replacing a newer snapshot; Claude additionally claims response ownership to avoid counting copied history twice.

The first session to record a Claude response ID keeps that response. A resumed transcript can supply a later cumulative usage record for the same ID without moving the response to the resumed session. A newer revision of the winning transcript can also correct a count at the same response timestamp. These updates require transcript revisions on both sides. An unrevisioned legacy session cannot be replaced from a copied fragment.

For AGY the store ranks snapshots by `token_origin`: `agy-conversation-db` above `agy-transcript-json` above none. A lower-ranked snapshot never replaces a higher-ranked one, and a snapshot with fewer calls, or the same number of calls with fewer total tokens, never replaces a real one of the same rank, because agy may prune old conversation databases. Replays are idempotent. Check an apparent overcount on a private copy before considering [recovery](#backup-and-restore).

Capture state records backfill completion, not hook configuration or approval. Dashboard reads do not require `enabled=1`.

## Writers and hooks

All three installers deploy frozen, content-addressed executables and pin the database path. Reinstall after code or path changes; branch switches do not change a deployed release.

| Tool | Writer | Hook events | Configuration |
|:-----|:-------|:------------|:--------------|
| Codex | `codex-hook` | Synchronous `Stop`, `SubagentStop`, `Interrupt`, and `SessionEnd` | `~/.codex/hooks.json` |
| Claude Code | `claude-hook` | `Stop`, `SubagentStop`, `SessionEnd`; asynchronous | `~/.claude/settings.json` |
| AGY CLI, App, and IDE | `agy-hook` | `PostInvocation`, `Stop` | `~/.gemini/config/hooks.json` |

```bash
target/release/ai-usage-dashboard install-hooks codex
target/release/ai-usage-dashboard install-hooks claude
target/release/ai-usage-dashboard install-hooks agy
```

**Review new or changed Codex definitions in `/hooks` after installation.** The four handlers execute the native binary at the fixed path `~/.codex/usage-publisher/launch.py` (or under your `CODEX_HOME`). Migrating from a Python interpreter command or a versioned Rust executable changes the command. [Codex skips changed hooks until you trust them](https://developers.openai.com/codex/hooks/#review-and-trust-hooks). Start a fresh session or reopen Desktop after approval.

This approval also covers future builds you install at that path while the definitions stay the same. Install only builds you trust. The installer verifies the staged executable against the release digest before replacing the active file. The doctor checks the active file against the frozen release without running either. To roll back a native update, run the previous stable-path build's `install-hooks codex` with the same database and home. To return to the old Python command, restore its matching launcher and settings backups and ensure the pinned interpreter is still available.

Installers save timestamped backups of changed configuration. AGY's installer replaces the external `agy-token-tracker` entry and preserves other named entries.

Codex parses only the hook transcript and matching thread metadata. `SubagentStop` uses `agent_id`/`agent_transcript_path`. Hook stdout is `{}`; diagnostics go to stderr and failures are nonfatal. Claude parses the named transcript, captures subagents separately, and sweeps the subagent directory at session end; it emits no hook stdout and exits 0 on hook errors.

AGY takes token counts from the best source available for each session, in priority order:

1. **Conversation database.** Real per-call usage that agy records in `conversations/<conversationId>.db` under its data directory (table `gen_metadata`, protobuf). Google does not document this schema; the field layout was reverse engineered and verified locally, and it may change between agy releases. Each call gives uncached input, cache-read tokens, output tokens (with the thinking subset), and the model that ran. Snapshots carry `estimated: false`, `token_source: "reported"`, and `token_origin: "agy-conversation-db"`. If more than 5% of a conversation database's non-empty rows fail to decode (a sign the undocumented schema changed), the database is treated as unrecognised and the session falls to the next tier instead of storing partial numbers as recorded. agy's databases are opened read-only and never modified; reading through a live write-ahead log may update agy's own shared-memory index, which holds no durable data. The call count is the number of real model calls, one per `gen_metadata` row with non-zero usage. Events carry the per-call model id as recorded (for example `gemini-3.8-flash`), and a session that used several models is labelled `mixed`. Routing variants such as `gemini-3.7-flash-tiered` are priced through explicit aliases in `native/pricing/feed.rs`. The aliases assume a variant has the same per-token rates as its base model. That is an inference: Google does not publish them, and a "tiered" variant may in reality be priced differently. Unknown ids stay unpriced.
2. **Transcript JSON.** Plain JSON keys `input_tokens` (uncached input only; cached reads are the separate `cache_read_tokens`), `cache_read_tokens`, and `output_tokens` on each `PLANNER_RESPONSE` line of `brain/<id>/.system_generated/logs/transcript.jsonl`. Each line holds that call's own counts, not running totals. They exist only for sessions started on or after 2026-10-03 and are used only when every such line has them (all or nothing). Reasoning tokens are unknown and stored as 0. Snapshots carry `estimated: false`, `token_source: "reported"`, and `token_origin: "agy-transcript-json"`.
3. **Estimate.** If both recorded sources are missing, the standalone writer estimates tokens from transcript text using a regex with a character-count fallback. Estimates are labeled in the dashboard.

All three tiers use zero additive cache writes. The AGY hook emits `{}` and nonfatal diagnostics.

```bash
target/release/ai-usage-dashboard codex-hook --backfill
target/release/ai-usage-dashboard claude-hook --backfill
target/release/ai-usage-dashboard agy-hook --backfill
target/release/ai-usage-dashboard codex-hook --status
target/release/ai-usage-dashboard claude-hook --status
target/release/ai-usage-dashboard agy-hook --status
```

Codex `--backfill` imports history once. Use `target/release/ai-usage-dashboard codex-hook --refresh-history` to re-import retained rollouts after a parser update. Claude and AGY backfills can be repeated. The AGY backfill re-imports every conversation, conversation databases first and then transcript-only sessions, and is idempotent. Take a backup with `scripts/backup_usage_db.py` before refreshing the store. Claude's `--no-enable-capture` suppresses its backfill flag. Status commands report database counts/state, not hook approval. Use `--codex-dir`, `--claude-dir`, or `--agy-dir` on the corresponding writer for alternate history roots.

## Concurrency

Schema setup enables SQLite WAL mode. Writes use `BEGIN IMMEDIATE` and atomic snapshot replacement; per-provider reads use a single read-only transaction. Connections use a 2,000 ms busy timeout. Locked/busy writes retry up to three attempts with short exponential delays.

Codex's `--deadline-seconds` bounds parsing and database waits/retries together. Its installed stop hooks use 25 seconds, and interrupt uses 2.5 seconds. SQLite waits shrink to the remaining deadline; expiry rolls back instead of committing a partial snapshot. A later successful hook can capture newer usage.

## Backup and restore

Create a verified backup:

```bash
python scripts/backup_usage_db.py
```

The SQLite backup API includes committed WAL data. The script checks integrity plus per-provider session/event counts and both token sums against one source snapshot, then publishes `<db dir>/backups/usage-<UTC timestamp>.db`. It retains the newest 14 backups by default. `--db`, `--dest-dir`, `--keep`, and `--json` are supported. Retention requires a new successful backup before deletion; installing hooks does not schedule regular backups.

To restore, close Codex, Claude Code, AGY, and the dashboard, and wait for hook/backfill processes to finish. Disable an installed retention job:

```bash
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.zerodoxxx.ai-usage-dashboard.codex-retention.plist"
```

With **all database users stopped**, the following restores the newest backup from the resolved database's `backups` directory. It checks the backup first and moves the replaced database and any old WAL/SHM files into a separate recovery directory so they cannot be replayed onto the restored file:

```bash
python - <<'PY'
from datetime import datetime, timezone
from pathlib import Path
import shutil
import sqlite3
from scripts.maintenance_store import resolve_db_path

db = resolve_db_path().expanduser().resolve()
backups = sorted((db.parent / "backups").glob("usage-*.db"))
if not backups:
    raise SystemExit("No backups found")
backup = backups[-1]
with sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True) as conn:
    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise SystemExit("Backup failed integrity check")
saved = db.parent / datetime.now(timezone.utc).strftime("pre-restore-%Y%m%dT%H%M%S.%fZ")
saved.mkdir()
for suffix in ("", "-wal", "-shm"):
    old = Path(str(db) + suffix)
    if old.exists():
        shutil.move(str(old), str(saved / old.name))
shutil.copy2(backup, db)
print(f"Restored {backup}; previous files saved in {saved}")
PY
python scripts/doctor.py
```

For an older snapshot, change the `backup` selection in the snippet to the desired file. Once doctor reports a readable store, restart capture tools and the dashboard. Restoring changes usage history to the backup's contents; it does not restore deleted Codex transcripts. Re-enable retention with the bootstrap command in [the retention guide](CODEX_RETENTION.md) if desired.

Doctor is read-only. It exits 0 for OK, 1 for failures, and 2 for warnings. Its immutable SQLite check describes the checkpointed database and warns when live WAL data is present.

## Migration

Run `./setup.sh` for the [native upgrade](SETUP.md#upgrade-and-rollback). Stop writers and database users before copying history. Setup reads existing version 1 databases directly. For an unversioned store or a summary view repair, it takes and verifies a backup before changing the schema in a transaction. It prints the private backup's path beside the source database.

If the shared file is missing, setup offers to copy the old `~/.gemini/antigravity-cli/token_usage.db` or a file pinned by the selected hooks. The Rust installer uses SQLite's backup API to include committed WAL records. It checks integrity and compares per-provider counts and token sums for both tables. It upgrades the staged copy before publishing it, keeps the original, and refuses to overwrite an existing target or reuse orphaned journal files.

### Optional Python migration utility

The standalone utility is useful for a manual path change or a dry run. Its default source is `~/.gemini/antigravity-cli/token_usage.db`. Stop writers and database users before migrating or replacing a target, as for restore.

```bash
python scripts/migrate_usage_db.py --dry-run
python scripts/migrate_usage_db.py
```

Migration uses SQLite backup to include WAL data, verifies per-provider session/event counts and session token sums plus integrity, then publishes the copy. It does not merge databases or run schema migration. The source is archived as `token_usage.db.migrated-YYYY-MM-DD` with sidecars unless `--keep-source` is used.

An existing target is refused, including during `--dry-run`. To preview and intentionally replace it:

```bash
python scripts/migrate_usage_db.py --force --dry-run
python scripts/migrate_usage_db.py --force
```

`--force` first backs up the target to a timestamped `.bak` beside it, then replaces it. This removes target-only rows from the active database. If you already backfilled all tools, do not treat migration as an additive import. `--source` and `--target` can instead select a separate destination for inspection.

A path migration copies the original schema. Keep the original file as a backup. The first native write to a recognized unversioned AGY copy upgrades that copy to version 1. An unrecognized layout requires inspection before capture can proceed. When changing database paths, reinstall the selected hooks, approve changed Codex definitions with `/hooks`, and run doctor. Backfill any remaining local history into the migrated store as needed. Codex skips backfill if the copied store already marks capture enabled.
