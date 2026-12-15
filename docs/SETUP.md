# Setup and reference

## Dashboard features

- Token, cost, cache, and session totals with rolling odometers
- Model and session tables, session search, charts, and activity heatmaps
- Tool filters and all-time, month, rolling, and custom date ranges
- Analytics, period comparisons, and cost projections
- Auto-refresh every 1, 5, 10, 30, or 60 minutes (default 10 minutes)
- Token and cost provenance, capture-status chips, and database-health messages

## Setup

From the repository root, run the interactive setup and start the dashboard. Python 3.12 or newer is required.

```bash
./setup.sh
./launch.sh
```

Setup creates `.venv` and installs the required packages. It offers to configure the Model Simulator using a free Artificial Analysis API key, then asks separately about installing hooks and importing local history for Codex, Claude Code, and AGY. Each prompt defaults to no. AGY hook installation replaces the existing `agy-token-tracker` entry and saves a backup. After installing Codex hooks, open `/hooks` in Codex and approve the installed definitions, then start a fresh session or reopen Codex Desktop.

The launchers find the environment automatically, so activation and Conda are not required. On macOS, use `./launch_background.sh` to run the dashboard in the background. Both launchers synchronize dependencies when requirements change. Pass `--setup` to force a sync. For an already-running background instance, use `--restart --setup`.

For manual installation or additional options, follow the steps below. Hook installers pin the interpreter and database path, so keep the environment available and re-run installers after changing either path or the writer code. Set `AI_USAGE_DB_PATH` before installation to override `~/.local/share/ai-usage/usage.db`.

### Manual setup

1. Create and activate the environment. Installing `tiktoken` enables the tokenizer for AGY's fallback estimate, used only for sessions with no recorded token counts; without it the writer falls back to a regex estimate.

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   python -m pip install -r requirements.txt tiktoken
   ```

2. Install the Codex hooks:

   ```bash
   python scripts/install_codex_usage_hooks.py
   ```

   In Codex CLI, open `/hooks` and approve the exact installed definitions **after every install**. Start a fresh Codex session or reopen Codex Desktop before relying on capture. `Stop` and `SubagentStop` have a 25-second deadline. `Interrupt` and `SessionEnd` have 2.5 seconds.

3. Install the asynchronous Claude Code `Stop`, `SubagentStop`, and `SessionEnd` hooks:

   ```bash
   python scripts/install_claude_usage_hooks.py
   ```

4. Install AGY's `PostInvocation` and `Stop` hooks. This replaces the `agy-token-tracker` entry that invoked the external `~/.gemini/.../track_usage.py`, saving a timestamped configuration backup.

   ```bash
   python scripts/install_agy_usage_hooks.py
   ```

5. Backfill each tool with local history:

   ```bash
   python scripts/codex_usage_writer.py --backfill
   python scripts/claude_usage_writer.py --backfill
   python scripts/agy_usage_writer.py --backfill
   ```

   Codex `--backfill` imports history once. Use `python scripts/codex_usage_writer.py --refresh-history` to replay retained Codex rollouts for new metrics such as TTFT. Claude and AGY backfills can be repeated to refresh snapshots. These scripts import only history that is still present locally. For existing AGY capture, follow the upgrade order in [How it works](../HOW_IT_WORKS.md#antigravity-agy).

6. Optionally migrate `~/.gemini/antigravity-cli/token_usage.db`. Migration copies a database; it does **not merge** history. If step 5 created the target, replacement requires `--force`, which saves a backup but replaces the history just backfilled. Close capture tools and wait for writers to finish. Use this only when the legacy snapshot should become the active database:

   ```bash
   python scripts/migrate_usage_db.py --force --dry-run
   python scripts/migrate_usage_db.py --force
   ```

   For an unused target, omit `--force`. The source is archived after a verified copy unless `--keep-source` is used. Backfill remaining local history as needed; Codex still skips if the copied store marks capture enabled. See [migration options](SHARED_USAGE_DB.md#migration) for a separate inspection target.

7. Check capture configuration and database health:

   ```bash
   python scripts/doctor.py
   ```

   Review failures and warnings, including stale captures or deployed writers that differ from this checkout. Doctor cannot approve Codex hooks; use `/hooks` for that.

8. Optionally enable 15-day Codex retention on macOS. **This deletes transcripts and removes the ability to resume those conversations.** Usage rows remain in SQLite. Deletion requires Codex to be closed, independently verified capture, and a fresh verified backup (install with `--no-backup` to skip the backup). Preview first:

   ```bash
   python scripts/codex_retention.py
   python scripts/install_codex_retention.py
   launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.zerodoxxx.ai-usage-dashboard.codex-retention.plist"
   ```

   The installer writes the job; `bootstrap` enables it. Disable it with:

   ```bash
   launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.zerodoxxx.ai-usage-dashboard.codex-retention.plist"
   ```

   The supported Codex version is pinned to `0.159.2`. After Codex updates, deletion stops until compatibility is reviewed and the job is reinstalled and reloaded. See [retention](CODEX_RETENTION.md).

9. Start the dashboard:

   ```bash
   python run.py --open
   ```

   Open http://127.0.0.1:8765. Calendar-month and custom-date filters use the machine's local timezone. To override it:

   ```bash
   AI_USAGE_TIMEZONE=America/New_York python run.py --open
   ```

   `run.py` also accepts `--host`, `--port` (default 8765), and `--no-reload`. With `--open`, the browser opens after the server's local health check succeeds. Chart.js and Google Fonts load without blocking the first bill request. Pricing rates are cached at `~/.cache/ai-usage-dashboard/litellm-pricing.json`. Set `AI_USAGE_PRICING_CACHE` to move that file.

   The eligible default staged monthly bill can reuse a private derived-data cache at `${XDG_CACHE_HOME:-$HOME/.cache}/ai-usage-dashboard/priced-month.cache`. Cache writes run in a worker after bill aggregation. The file is owned by the current user, limited to 16 MiB, and checked against database identity, the complete session-marker set, pricing, timezone, and the current time window. When the database or WAL changes, per-session usage fingerprints detect in-place SQLite corrections so affected prices and monthly totals are rebuilt while unchanged sessions remain reusable. When all priced entries and the derived model and calendar aggregate fit, both are cached. The aggregate contains no session rows or display metadata. Partial hits reuse priced sessions and rebuild the aggregate. A first-ever launch still builds the bill normally. Missing or invalid cache data, write errors, or platforms without private-file support trigger a rebuild from the usage database. The cache does not change the database schema. To clear it, stop the dashboard and remove only `priced-month.cache` from that directory. The next eligible monthly bill rebuilds it.

   `launch.sh` starts the server in the foreground. `bash launch_background.sh` manually starts the independent macOS background app from a runtime copy in `~/.ai-usage-dashboard/app/`, or reuses a healthy managed instance. The background app survives quitting terminal apps in the same macOS login session, with no login item or automatic restart. Use `--status`, `--stop`, or `--log` to manage it, and `--restart` to refresh the runtime copy from the current checkout, transition any prior managed instance, and run the new launcher to apply code or configuration changes. The launchers use an existing named Conda environment at `AI_USAGE_CONDA_BASE` when explicitly set, otherwise the checkout's `.venv`, then an existing legacy default Conda environment. If none exists, they create `.venv`.

   When a local `.venv` exists, the macOS background launcher copies it with the app so the detached process does not need to access the checkout on the Desktop, and `--restart` refreshes the copy.

   Use `launch_background.sh --no-browser` for a headless launch. It skips startup prewarming unless `AI_USAGE_PREWARM=1` is set. The visible launch checks server health before opening the browser. Logs go to `~/.ai-usage-dashboard/`. Set `DASHBOARD_NICE` to an integer from 0 to 20 to choose the background server's scheduling priority (default 10).

## Optional Model Simulator setup

The Model Simulator can use the Artificial Analysis Intelligence Index to estimate the cost of the selected workload on another model. Create a free key in [Artificial Analysis API key management](https://artificialanalysis.ai/api-key-management-redirect). Run this command from the repository root.

```bash
python scripts/configure_artificial_analysis.py
```

The prompt hides the key and saves it in the owner-only file `~/.config/ai-usage-dashboard/artificial-analysis.key`. Setup requires private POSIX file-permission support. On unsupported platforms, the simulator uses token-pricing fallback. Run the command again to replace the key, then refresh or reopen the simulator. The key is optional and is never entered in the browser.

When the simulator is first opened, the server uses the key to fetch the paginated benchmark catalog. It sends no usage data to Artificial Analysis. The private catalog cache is stored at `${XDG_CACHE_HOME:-$HOME/.cache}/ai-usage-dashboard/aa-task-costs.json` for seven days. Stale data remains available while a refresh runs in the background. The dashboard credits Artificial Analysis as the source and does not redistribute its data. See the [API documentation](https://artificialanalysis.ai/data-api/docs) and [access terms](https://artificialanalysis.ai/data-api) for details.

For each model in a pair, the simulator uses the Medium reasoning effort cost per task for Gemini Neon and GPT Astra and High for all other models, regardless of recorded session effort. If a key or usable snapshot is unavailable, or either model lacks a unique benchmark for its required effort, the simulator falls back to estimating with the observed tokens and target model rates. It does not substitute another effort benchmark.

## Optional capability assessment setup

The opt-in capability assessment reads `~/.config/ai-usage-dashboard/capabilities.json` on the server. It works offline and needs no API key. Supply a dated snapshot that you are authorized to use. The application reads it without writing to it and does not combine its scores or task costs with the separate Artificial Analysis catalog cache. Keep the file private and owned by the dashboard user, with no group or other permissions. It must be a regular file, not a symbolic link.

The following values are synthetic and illustrate the format. Scores are in percentage points and `cost_per_task` is positive USD per Intelligence Index task.

```json
{
  "date": "2026-12-15",
  "source": "Synthetic example",
  "versions": {
    "intelligence": "5.0.2",
    "frontiercode": "2.0",
    "terminalbench": "4.1"
  },
  "units": "percentage_points",
  "rows": [
    {"provider": "claude", "model": "Claude Opus 5.5", "effort": "high", "intelligence": 50, "frontiercode": 40, "terminalbench": 60, "cost_per_task": 4},
    {"provider": "claude", "model": "Claude Opus 5.6", "effort": "high", "intelligence": 50, "frontiercode": 38, "terminalbench": 54, "cost_per_task": 1}
  ]
}
```

Use `claude`, `antigravity`, or `codex` for the provider, the exact model generation, and one row per supported effort. To add a generation, add complete rows for its efforts and retain older generation rows needed for historical comparisons. Evidence matching requires an exact generation or an explicit generation-specific alias. A Claude model ID with a valid `-YYYYMMDD` suffix matches its explicit base generation. A price match alone does not establish benchmark identity. Both sides of an assessment must have complete entries in the same snapshot and compatible suite versions. The available efforts come from those entries. Defaults are Medium for Gemini Neon and GPT Astra and High for other models, and an unavailable default is not silently replaced.

If the assessment reports `snapshot_invalid`, check the file locally without displaying its contents:

1. Run `test -f ~/.config/ai-usage-dashboard/capabilities.json && test ! -L ~/.config/ai-usage-dashboard/capabilities.json` to check that it is a regular file and not a symbolic link. Success produces no output.
2. Run `ls -l ~/.config/ai-usage-dashboard/capabilities.json` and `id -un`. The file owner must be the dashboard user and permissions must grant no access to group or others, such as `-rw-------`.
3. Run `python -m json.tool ~/.config/ai-usage-dashboard/capabilities.json > /dev/null` to check JSON syntax without printing the snapshot.

Also check the path, source and date, units, suite versions, and numeric values. Repeated JSON object keys or duplicate provider/model/effort rows are ambiguous. Correct the file and retry. The assessment stays unassessed until it has usable evidence. The ordinary simulator remains available with its existing fallback. When upgrading or rolling back the application, preserve this file and the separate catalog cache. To roll back the feature, use the ordinary simulator or restore the previous application version and restart it. No usage database migration is required.

## Data sources

| Tool | Database provider | Writer inputs | Capture |
|:-----|:------------------|:--------------|:--------|
| Codex | `codex` | Codex rollout JSONL and thread metadata | Synchronous hooks and one-time backfill; reported usage |
| Claude Code | `claude-code` | `~/.claude/projects/**/*.jsonl`, including subagents | Asynchronous hooks and repeatable backfill; reported usage |
| AGY | `antigravity` | AGY CLI, App, and IDE history and T3 Code's managed conversation databases | Standalone hooks and backfills, plus automatic import of T3 Code's recorded usage |

The dashboard reads usage from `~/.local/share/ai-usage/usage.db` (or `AI_USAGE_DB_PATH`). The Sessions tab also reads local provider metadata to identify parent sessions. It never reads provider transcript contents at request time. Codex and Claude session IDs are prefixed with their provider in the database; AGY IDs remain raw for compatibility. A provider with no rows shows as empty. A missing or unreadable database produces a health banner. See [the shared database guide](SHARED_USAGE_DB.md) for schema, backup, restore, and migration.

Sessions shows one row per driver, with an indented breakdown for the driver and each provider that ran linked subagents. Totals reflect the selected date and tool filters. Sessions with unresolved parents remain visible on their own.

Standalone AGY capture checks `antigravity-cli`, `antigravity`, `antigravity-ide`, and `antigravity-acp` under `~/.gemini` for conversation databases and transcripts. For a custom Gemini home, pass `--gemini-home` to the hook installer and writer. To backfill a single data directory, use `--agy-dir`. Reinstall the AGY hooks when upgrading to enable discovery across these directories. [Antigravity storage paths](https://antigravity.google/docs/hooks#common-input-fields)

### T3 Code

Codex and Claude Code `delegate_task` runs use the usual provider hooks. Antigravity runs, including delegates, are imported from `~/.t3/userdata/providers/antigravity/*/antigravity-acp/conversations/` when the dashboard starts and periodically while it runs. Checks run every 30 seconds during capture and slow down when history is unchanged or absent. If T3 Code uses a custom `T3CODE_HOME`, set it in the dashboard's environment too. The importer sees the conversation files on the host where it runs.

To import retained T3 Code Antigravity history without starting the dashboard, run `python -m src.t3_agy_usage`. Use `--t3-state-dir` for a custom T3 state directory or `--db` for a custom usage database.

## Run tests

```bash
python -m pytest
```

## API

| Endpoint | Description |
|:---------|:------------|
| `GET /api/usage` | Aggregated usage for all tools over the past 30 days by default, with analytics, pricing, and a `store` health block |
| `GET /api/usage?tool=all&time_range=all` | All-time usage for all tools |
| `GET /api/usage?tool=codex&time_range=30d` | Codex usage for the past 30 days |
| `GET /api/usage?tool=agy&time_range=month` | AGY usage for the current calendar month |
| `GET /api/usage?tool=claude-code&time_range=7d` | Claude Code usage for the past 7 days |
| `GET /api/usage?tool=all&time_range=custom&start=2026-10-01&end=2026-10-15` | Inclusive local-date range; `end` is optional |
| `GET /api/usage?view=summary` | Same analytics without session rows. Per-tool costs are returned as `tool_costs`. `view=full` (default) is cached separately. Use `include_window_bounds=false` to omit the exact analytics timestamps |
| `GET /api/usage/sessions` | One page of sessions searched across the store. `q` matches title, model, tool, or id (case-insensitive). `offset` ≥ 0 and `limit` 1-100 (default 100). Use `grouped=true` to count and page driver sessions with a `breakdown` of driver and subagent usage. |
| `GET /api/pricing` | Model rates and `__meta__` source/freshness |
| `GET /api/health` | Server health check |

## Project structure

```text
run.py                         # Server entry point
setup.sh                       # Interactive environment and capture setup
launch.sh                      # Foreground launch with environment setup
launch_background.sh           # Detached launch with --status and --stop
scripts/
├── codex_usage_writer.py       # Codex capture and one-time backfill
├── install_codex_usage_hooks.py
├── claude_usage_writer.py      # Claude capture and backfill
├── install_claude_usage_hooks.py
├── agy_usage_writer.py         # AGY capture and backfill
├── install_agy_usage_hooks.py
├── migrate_usage_db.py         # Legacy database migration
├── backup_usage_db.py          # Verified, rotated SQLite backups
├── doctor.py                   # Read-only health checks
├── codex_retention.py          # Retention preview and deletion
└── install_codex_retention.py  # macOS LaunchAgent installer
src/
├── app.py                     # FastAPI endpoints and response cache
├── usage_store.py             # Shared SQLite schema, reads, and writes
├── agy_conversation_usage.py  # Recorded AGY per-call tokens from conversations/*.db
├── pricing.py                 # Pricing catalog and memoized resolution
├── litellm_pricing.py          # Pricing feed parser
├── timezones.py               # Local-calendar boundaries
├── parsers/
│   ├── store_source.py        # Dashboard's database-only adapters
│   ├── codex.py               # Codex writer/backfill parser
│   ├── claude.py              # Claude writer/backfill parser
│   ├── file_cache.py          # Transcript parser cache
│   ├── contracts.py           # Normalized usage contracts
│   ├── source_registry.py     # Provider registry
│   └── aggregator.py          # Session cache, time filtering, costs, and analytics
├── static/
│   ├── css/                   # Dashboard and chart styles
│   └── js/                    # Dashboard, charts, tables, and display helpers
└── templates/index.html       # Dashboard layout
docs/
├── SETUP.md
├── SHARED_USAGE_DB.md
└── CODEX_RETENTION.md
HOW_IT_WORKS.md                # Read path, estimates, pricing, and caches
test/                          # Pytest suites
```
