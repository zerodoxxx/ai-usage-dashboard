# Setup and reference

## Dashboard features

- Token, cost, cache, and session totals with rolling odometers
- Model and session tables, session search, charts, and activity heatmaps
- Tool filters and all-time, month, today, rolling, and custom date ranges
- Analytics, period comparisons, and cost projections
- Auto-refresh every 1, 5, 10, 30, or 60 minutes (default 10 minutes)
- Token and cost provenance, capture-status chips, and database-health messages

## Setup

Run the following from the repository root. The build needs current stable Rust with Cargo and a C compiler. On macOS, the Xcode command line tools provide the C toolchain. Cargo downloads the locked dependencies on the first build.

```bash
./setup.sh
./launch.sh
```

`setup.sh` builds `target/release/ai-usage-dashboard` with Cargo. It never runs Python, pip or Conda, or creates a virtual environment. To build without prompts, use `./scripts/build_native.sh`.

1. Skip the optional simulator key to keep your existing key and cached data.
2. Choose the harnesses you use. Enter numbers or names separated by commas or spaces, such as `1,3` or `codex claude`. Enter `all` for all three or press Enter for none.
3. Confirm whether to install or migrate the selected hooks. Setup checks every selected configuration before changing any hooks. Backups of changed files are saved alongside the originals. Unselected configurations stay untouched.
4. Choose history imports individually. You can import without installing hooks. Skip imports if the database already contains your history.

| Choice | Harness | Default hook configuration |
|---|---|---|
| `1`, `codex` | Codex | `~/.codex/hooks.json` |
| `2`, `claude` | Claude Code | `~/.claude/settings.json` |
| `3`, `agy`, `antigravity`, `gemini` | Antigravity CLI, App and IDE | `~/.gemini/config/hooks.json` |

The third choice installs Antigravity's `agy-token-tracker` hooks. It leaves Gemini CLI's separate settings alone. The menu shows the actual paths, including overrides from `CODEX_HOME`, `CLAUDE_CONFIG_DIR` (or `CLAUDE_DIR`) and `GEMINI_HOME`. Check those paths if you used the previous Python installers with default homes. All changes require an explicit choice. Pressing Enter at every prompt only builds the executable.

Rust handles HTTP, analytics, pricing, T3 import, hook installation, capture and history imports. The executable embeds the desktop interface and capability data. The browser loads Archivo and Chart.js from the same external URLs as before. Curl is used for optional server-side feed updates.

### Upgrade and rollback

Run `./setup.sh` from the updated checkout. If you use a custom database, export `AI_USAGE_DB_PATH` with its absolute path in the environment used for both setup and launch. Setup checks the database paths pinned in the selected hooks. It stops on conflicting paths unless you choose a target explicitly. Review any prompt to redirect capture, since the unselected hooks will still write to their old paths.

- The shared database defaults to `~/.local/share/ai-usage/usage.db`. Rust reads a healthy Python version 1 store directly, preserving sessions, events and backfill state.
- Before upgrading an unversioned Antigravity database in place or repairing outdated summary views, setup saves a verified private SQLite backup next to the database and prints the path. Unsupported schemas block hook installation.
- If the shared file is missing and setup finds `~/.gemini/antigravity-cli/token_usage.db` or a database pinned by the selected hooks, it offers to copy and verify that file. Close active writers first. The original stays in place. Setup never merges two databases or replaces an existing target. You can choose `none` at the harness prompt to prepare a database on its own.
- On macOS, setup offers to replace a recognized running Python dashboard on its existing port without opening a browser. The replacement uses the environment of the current setup command. Decline to keep the existing server running. Stop any foreground Python server yourself before launching Rust on the same port.

After installing Codex hooks, review the four commands in `/hooks` and start a new session. For each selected provider, capture a new turn and check the dashboard. The [writer reference](SHARED_USAGE_DB.md#writers-and-hooks) lists status commands and the [database guide](SHARED_USAGE_DB.md#migration) covers recovery and manual migration.

To try the new server on a second port with only read access to usage history and no backend network refreshes, run the command below. Existing hooks keep capturing independently.

```bash
AI_USAGE_T3_SYNC=0 AI_USAGE_OFFLINE=1 ./launch.sh --port 8766
```

Run `./launch_background.sh --restart --setup` from a changed checkout to rebuild and replace an older managed server. A plain restart reuses an existing executable, including its embedded interface. A failed build leaves the previous server running.

Changing only the server leaves installed hooks unchanged. Setup retains the old `.venv`, frozen releases, key and caches. Keep any interpreter still used by unselected hooks or separately installed maintenance jobs. To roll back the server, stop it and launch the previous release against the same SQLite file. To roll back a hook, restore its settings backup and, for Codex, the matching launcher backup. Restoring an older database would discard newer usage from the active view and is unnecessary for an application rollback.

### macOS background launcher

```bash
./launch_background.sh
./launch_background.sh --status
./launch_background.sh --log
./launch_background.sh --restart --setup --no-browser
./launch_background.sh --stop
```

The launcher stages the binary and launch script in `~/.ai-usage-dashboard/app`. It waits for the managed process to own the port and pass its health check. Logs are in `~/.ai-usage-dashboard/dashboard.log`. A plain start reuses a running native instance. Use `--restart` for port or environment changes, and add `--setup` to rebuild after changing code or embedded assets.

Both launchers default to `127.0.0.1:8765` and accept `--port` and `--no-browser`. A headless background launch skips prewarming unless explicitly enabled. Set `DASHBOARD_NICE` to an integer from 0 to 20 for the background scheduling priority (default 10).

| Setting | Effect |
|---|---|
| `AI_USAGE_DB_PATH` | Shared usage file for the server and newly installed hooks |
| `AI_USAGE_TIMEZONE` | IANA timezone for dashboard dates. Otherwise uses the local zone |
| `AI_USAGE_T3_SYNC=0` | Disable the T3 Antigravity importer. Dashboard requests always read SQLite in read-only mode |
| `AI_USAGE_PREWARM=0` | Skip startup work on the current monthly bill |
| `AI_USAGE_STAGED=0` | Return complete summary analytics for staged requests |
| `AI_USAGE_OFFLINE=1` | Disable server requests to LiteLLM and Artificial Analysis |
| `AI_USAGE_PRICING_CACHE` | Override the local LiteLLM cache path |

### Capture and history

To inspect the hook definitions locally before installing, use the dry runs below. Their output may include other hooks from the same configuration.

```bash
bin=target/release/ai-usage-dashboard
"$bin" install-hooks codex --dry-run
"$bin" install-hooks claude --dry-run
"$bin" install-hooks agy --dry-run
```

Remove `--dry-run` for each provider you want to install. Each installer stores a frozen executable under the provider's `usage-publisher/releases` directory, pins the database path and backs up changed configuration. The AGY installer replaces the managed `agy-token-tracker` commands. Use `--uninstall` to remove managed hooks. The other providers' settings are independent.

Codex runs `$CODEX_HOME/usage-publisher/launch.py` directly (by default, `~/.codex/usage-publisher/launch.py`). Despite its historical name this file is a native executable. The installer backs up the recognized Python launcher and refuses to replace an unknown file or symlink.

The installer recognizes a symlink to the Codex home and the four matching definitions from the old installer, including custom Python wrappers. It never runs a wrapper to identify it. If an unrecognized hook still invokes the Python launcher, migration stops before replacing it. This check covers customized launcher paths starting with `~/`, `$HOME` or `$CODEX_HOME`. Inspect the command in `hooks.json` and update that hook before reinstalling.

On first install or migration from Python or a versioned Rust command, review the four changed definitions in `/hooks`, then start a fresh session or reopen Codex Desktop. Later binary-only installs switch the executable atomically and leave `hooks.json` untouched. Changes to the hook command, including the database path, still require review. A service restart alone does not update installed hooks. Check the [writer reference](SHARED_USAGE_DB.md#writers-and-hooks) for provider paths, backfill and status commands.

### Maintenance tools

The optional backup, migration, diagnostic and [Codex retention](CODEX_RETENTION.md) scripts use Python 3.12+ and its standard library. Run `python3 scripts/doctor.py` to inspect the database, backups, launch agent and hook configuration. It never approves hooks. Its immutable database check reports the last checkpoint and warns when the WAL contains newer data.

Doctor checks all three providers, including any you skipped in setup. If your home or a provider home is a symlink, doctor recognizes hook commands using either the symlink or its resolved directory. It still rejects symlinks at the native publisher directory, release directories and executable.

## Optional Model Simulator setup

When capability adjustments are turned off, the cost-only simulator can use the Artificial Analysis Intelligence Index to estimate the cost of the selected workload on another model. The default capability assessment instead uses bundled chart data and selectable efforts without a key. To configure cost-only estimates, create a free key in [Artificial Analysis API key management](https://artificialanalysis.ai/api-key-management-redirect). Run this command from the repository root.

```bash
target/release/ai-usage-dashboard configure-aa
```

The prompt hides the key and saves it in the owner-only file `~/.config/ai-usage-dashboard/artificial-analysis.key`. Setup requires private POSIX file-permission support. On unsupported platforms, the simulator uses token-pricing fallback. Run the command again to replace the key, then refresh or reopen the simulator. The key is optional and is never entered in the browser.

When the cost-only simulator is used, the server uses the key to fetch the paginated benchmark catalog. It sends no usage data to Artificial Analysis. The private API catalog cache is stored at `${XDG_CACHE_HOME:-$HOME/.cache}/ai-usage-dashboard/aa-task-costs.json` for seven days. Stale data remains available while a refresh runs in the background. The repository separately includes values from user-supplied charts for the capability assessment. See the [API documentation](https://artificialanalysis.ai/data-api/docs) and [access terms](https://artificialanalysis.ai/data-api) for details.

For each model in a pair, the cost-only simulator uses the Medium reasoning effort cost per task for Gemini Neon and GPT Astra and High for all other models, regardless of recorded session effort. If a key or usable snapshot is unavailable, or either model lacks a unique benchmark for its required effort, it falls back to estimating with the observed tokens and target model rates. It does not substitute another effort benchmark.

## Capability assessment data

The dashboard enables capability adjustments by default. Clear **Adjust savings for model capabilities** to use the cost-only simulator. Direct API callers opt in with `capability=true` to preserve existing API behavior.

The assessment reads only [the bundled chart data](../src/data/capabilities.json) for scores and fixed-effort task costs. It needs no key or user configuration and makes no Artificial Analysis API call or API response parsing. The data comes from user-supplied Artificial Analysis charts dated 14 December 2026 and uses Intelligence Index 5.0.2, FrontierCode-AA 2.0, and Terminal-Bench 4.1. It contains 44 complete model and effort entries across nine generations. Two incomplete entries are recorded but not scored. GPT-6 Luna Low has a task cost shown as less than $0.01, and GPT-6.3 Astra Persistent has no Terminal-Bench score. GPT-6.1 Sol is absent and is not substituted with another generation.

Use `claude`, `antigravity`, or `codex` for the provider, the exact model generation, and one complete row per supported effort. Scores use percentage points and `cost_per_task` is positive USD per Intelligence Index task. Evidence matching requires an exact generation or an explicit generation-specific alias. A Claude model ID with a valid `-YYYYMMDD` suffix matches its explicit base generation. A price match alone does not establish benchmark identity. Both sides must have complete entries and compatible suite versions. Defaults are Medium for Gemini Neon and GPT Astra and High for other models, and an unavailable default is not silently replaced.

### Add or update model capability scores

1. Collect matching Intelligence Index, FrontierCode-AA, Terminal-Bench, and cost-per-Index-task charts for the same date and benchmark suite versions. Check the model generation shown in the simulator. Use that exact generation and the effort shown in the charts.
2. Open [capabilities.json](../src/data/capabilities.json). To correct a score, edit the existing row in `rows`. To add a model or effort, append one complete row. Use `claude`, `antigravity`, or `codex` for the provider and `low`, `medium`, `high`, `xhigh`, `max`, or `non-reasoning` for effort. Each normalized provider, generation, and effort combination must be unique.
3. Enter the Index score as shown, FrontierCode and Terminal-Bench scores in percentage points, and a positive USD `cost_per_task`. For example, a score of 45% is `45`, not `0.45`. Scores must be finite and between 0 and 100. This existing complete row illustrates the format.

   ```json
   {"provider":"codex","model":"GPT-6.3 Astra","effort":"high","intelligence":61,"frontiercode":45,"terminalbench":64.1,"cost_per_task":1.95}
   ```

4. Record the chart source and ISO date in the file metadata. Keep older generations needed for comparisons, but only when their data belongs to the same dated snapshot and suite versions. Do not mix dates or suites or relabel older scores as newly measured. The reader accepts the versions in `native/capability.rs`. A new suite version requires a coordinated reader and test update after checking compatibility.
5. Move an entry from `incomplete_rows` to `rows` only when all four exact values are available and its effort is supported. Do not estimate missing values. Duplicate JSON keys or duplicate normalized entries make the snapshot ambiguous. Defaults are Medium for Gemini Neon and GPT Astra and High for other models. A destination must also be observed and priced before the simulator offers it.
6. Run `cargo test --locked --release capability` to check the snapshot, aliases and scoring examples. Update the pinned snapshot expectations only after checking them against the source charts.
7. Rebuild the embedded snapshot with `./launch_background.sh --restart --setup`, reopen the simulator and verify the assessment and provenance. No database migration is required.

## Data sources

| Tool | Database provider | Writer inputs | Capture |
|:-----|:------------------|:--------------|:--------|
| Codex | `codex` | Codex rollout JSONL and thread metadata | Synchronous hooks and one-time backfill; reported usage |
| Claude Code | `claude-code` | `~/.claude/projects/**/*.jsonl`, including subagents | Asynchronous hooks and repeatable backfill; reported usage |
| AGY | `antigravity` | AGY CLI, App, and IDE history and T3 Code's managed conversation databases | Standalone hooks and backfills, plus automatic import of T3 Code's recorded usage |

The dashboard reads usage from `~/.local/share/ai-usage/usage.db` (or `AI_USAGE_DB_PATH`). The Sessions tab also reads local provider metadata to identify parent sessions. It never reads provider transcript contents at request time. Codex and Claude session IDs are prefixed with their provider in the database; AGY IDs remain raw for compatibility. A provider with no rows shows as empty. A missing or unreadable database produces a health banner. See [the shared database guide](SHARED_USAGE_DB.md) for schema, backup, restore, and migration.

Sessions shows one main row per conversation, with up to three linked native subagents or T3 delegates underneath. Select **…** to show the remaining sessions. Matching children come first during search, then the most recently active. The main row includes all usage in the group within the selected date and tool filters. Codex thread metadata can identify a parent before it publishes usage. Sessions with unresolved parents remain visible on their own.

Search accepts whitespace-separated words such as `A2A agent`. Every word must appear in the same session's title, model, tool, or ID, in any order and regardless of case. Words can match part of a field. A matching linked session brings up its main row, and the group's totals continue to reflect the selected filters.

Standalone AGY capture checks `antigravity-cli`, `antigravity`, `antigravity-ide`, and `antigravity-acp` under `~/.gemini` for conversation databases and transcripts. For a custom Gemini home, pass `--gemini-home` to the hook installer and writer. To backfill a single data directory, use `--agy-dir`. Reinstall the AGY hooks when upgrading to enable discovery across these directories. [Antigravity storage paths](https://antigravity.google/docs/hooks#common-input-fields)

### T3 Code

Codex and Claude Code `delegate_task` runs use the usual provider hooks. Antigravity runs, including delegates, are imported from `~/.t3/userdata/providers/antigravity/*/antigravity-acp/conversations/` when the dashboard starts and periodically while it runs. Checks run every 30 seconds during capture and slow down when history is unchanged or absent. If T3 Code uses a custom `T3CODE_HOME`, set it in the dashboard's environment too. The importer sees the conversation files on the host where it runs.

To import retained T3 Code Antigravity history without starting the dashboard, run `target/release/ai-usage-dashboard import-t3`. Use `--t3-state-dir` for a custom T3 state directory or `--db` for a custom usage database.

## Run tests

```bash
cargo test --locked --release
./scripts/build_native.sh
python3 -m pytest -q
```

The second suite uses Python with pytest and Node.js for desktop integration, launcher and maintenance tests. Install pytest in a development environment. The test helpers use the release binary or the path in `AI_USAGE_TEST_BINARY`.

Run `python3 scripts/benchmark_native.py` to measure a private SQLite copy. It exercises requests and a one-token correction on that copy. For a controlled comparison against a trusted pre-rewrite checkout, use an interpreter with that checkout's dependencies and the separate test binary below. The benchmark invokes the selected baseline's code.

```bash
cargo build --release --locked --features benchmark-clock --target-dir target/bench
python3 scripts/benchmark_native.py --baseline-dir /path/to/previous-release \
  --binary target/bench/release/ai-usage-dashboard --fixed-clock --pairs 3
```

## API

The server embeds the [OpenAPI schema](openapi.json) at `/openapi.json`. The `/docs` and `/redoc` pages use Swagger UI and ReDoc from the same CDN as the previous server. The JSON schema is available offline. Keep the embedded schema in sync with API changes.

| Endpoint | Description |
|:---------|:------------|
| `GET /api/usage` | Aggregated usage for all tools over the past 30 days by default, with analytics, pricing, and a `store` health block |
| `GET /api/usage?tool=all&time_range=all` | All-time usage for all tools |
| `GET /api/usage?tool=codex&time_range=30d` | Codex usage for the past 30 days |
| `GET /api/usage?tool=agy&time_range=month` | AGY usage for the current calendar month |
| `GET /api/usage?tool=all&time_range=today` | Usage since local midnight. This range is also available on `/api/usage/sessions` and `/api/routing-simulation` |
| `GET /api/usage?tool=claude-code&time_range=7d` | Claude Code usage for the past 7 days |
| `GET /api/usage?tool=all&time_range=custom&start=2026-10-01&end=2026-10-15` | Inclusive local-date range; `end` is optional |
| `GET /api/usage?view=summary` | Same analytics without session rows. Per-tool costs are returned as `tool_costs`. `view=full` (default) is cached separately. Use `include_window_bounds=false` to omit the exact analytics timestamps |
| `GET /api/usage/sessions` | One page of sessions searched across the store. Each whitespace-separated word in `q` must match part of the same session's title, model, tool, or ID, in any order and case-insensitively. `offset` ≥ 0 and `limit` 1-100 (default 100). Use `grouped=true` to count and page driver sessions with a `breakdown` of driver and subagent usage. Add `include_children=true` to also return a `children` array of individual linked sessions, including nested delegates, for each group. |
| `GET /api/usage?tool=all&time_range=month&view=bill` | Monthly bill with landing data. The matching details request shares its scan |
| `GET /api/routing-simulation` | Available models or a routing scenario. Pass `capability=true` to include an assessment |
| `GET /api/pricing` | Model rates and `__meta__` source/freshness |
| `GET /api/health` | Server health check |
