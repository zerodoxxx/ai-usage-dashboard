# How it works

## Read path

The dashboard reads only the shared SQLite database at `~/.local/share/ai-usage/usage.db`, overridden by `AI_USAGE_DB_PATH`. Hooks, backfills, and the T3 Code Antigravity importer write normalized snapshots. Requests never scan provider history.

```text
Codex rollout JSONL + metadata → codex_usage_writer.py ──┐
Claude session JSONL           → claude_usage_writer.py ─┤
AGY conversation DBs + logs    → agy_usage_writer.py ────┼→ usage.db
T3 Code AGY conversation DBs   → t3_agy_usage.py ────────┘
                                                            ↓
                                                  usage_store.py
                                                            ↓
                                                  store_source.py
                                                            ↓
                                                  aggregator.py
                                                            ↓
                                                  app.py → browser
```

`StoreUsageSource` adapters in `src/parsers/store_source.py` read sessions and events through `src/usage_store.py`. A serial load uses one read-only transaction per SQLite database. Provider markers, cached-entry checks, session totals, and event batches all see the same committed snapshot. Isolated pricing workers use separate connections. If a write invalidates their results, the aggregator retries in a fresh serial transaction. Store health and external session links are checked separately. The aggregator reads selected providers sequentially, merges sessions, resolves prices, filters events by time, and builds summaries, models, timelines, sessions, and analytics.

Provider keys are `codex`, `claude-code`, and `antigravity`. Codex and Claude database IDs are namespaced; AGY retains native IDs. Reads return native session IDs. The database stores counters and selected metadata, not transcript bodies. See [the shared database guide](docs/SHARED_USAGE_DB.md).

## Capture

### Codex

`scripts/codex_usage_writer.py` imports the Codex parser to read the transcript named by a hook payload and matching thread metadata. `SubagentStop` uses the agent's ID and transcript. The installer deploys frozen releases under `~/.codex/usage-publisher/`, updates an atomic `current` symlink, and points synchronous hooks (`Stop` and `SubagentStop` with a 25-second deadline; `Interrupt` and `SessionEnd` with 2.5 seconds) at the fixed `~/.codex/usage-publisher/launch.py` entrypoint, retaining the pinned Python unless `--python` is explicitly passed. `SessionEnd` gives Codex another chance to publish usage when a root session closes gracefully after a failed turn.

Because the hook command stays fixed across code updates, one-time trust covers future installed updates unless the hook definitions change. Review and approve the exact definitions through `/hooks` in Codex whenever definitions are added or changed (including first install and old-to-new migration), then start a fresh session or reopen Desktop to use them. A deadline expiry can leave capture incomplete; a later stop can capture the updated transcript. Hook failures are nonfatal and diagnostics go to stderr.

```bash
python scripts/codex_usage_writer.py --backfill
python scripts/codex_usage_writer.py --status
```

`--backfill` imports local history once and records capture enabled after a successful write. Use `--refresh-history` to replay retained rollouts after a parser update. Existing database rows are visible even before backfill.

### Claude Code

`scripts/claude_usage_writer.py` parses assistant usage records from `~/.claude/projects/**/*.jsonl`, including subagent transcripts. Models come from the assistant records. The parser retains base input, cache reads, cache writes split by lifetime, output, and optional reasoning tokens.

The installer adds asynchronous `Stop`, `SubagentStop`, and `SessionEnd` hooks to `~/.claude/settings.json`. Subagent stops capture the child separately; session end also sweeps subagent transcripts. The writer deduplicates copied responses across sessions and rejects older capture revisions that would overwrite newer snapshots.

```bash
python scripts/claude_usage_writer.py --backfill
python scripts/claude_usage_writer.py --status
```

Backfill can be repeated. Both Codex and Claude counts come from recorded usage; calculated dollar amounts remain cost estimates unless a reported charge is available.

### Antigravity (AGY)

`scripts/agy_usage_writer.py` reads the `antigravity-cli`, `antigravity`, `antigravity-ide`, and `antigravity-acp` data directories under the Gemini home. It takes titles from `conversation_summaries.db`. For each native conversation ID it chooses the highest-ranked source available across those directories, using call count and token total to choose between copies of the same source type.

1. **Conversation database.** Real per-call usage that agy records in `conversations/<conversationId>.db` (table `gen_metadata`, protobuf). Google does not document this schema; the field layout was reverse engineered and verified locally, and it may change between agy releases. Each call gives uncached input, cache-read tokens, output tokens (with the thinking subset), and the model that ran. Snapshots carry `estimated: false`, `token_source: "reported"`, and `token_origin: "agy-conversation-db"`. If more than 5% of a conversation database's non-empty rows fail to decode (a sign the undocumented schema changed), the database is treated as unrecognised and the session falls to the next tier instead of storing partial numbers as recorded. agy's databases are opened read-only and never modified; reading through a live write-ahead log may update agy's own shared-memory index, which holds no durable data.
2. **Transcript JSON.** Plain JSON keys `input_tokens` (uncached input only; cached reads are the separate `cache_read_tokens`), `cache_read_tokens`, and `output_tokens` on each `PLANNER_RESPONSE` line of `brain/<id>/.system_generated/logs/transcript.jsonl`. Each line holds that call's own counts, not running totals. They exist only for sessions started on or after 2026-10-03 and are used only when every such line has them (all or nothing). Reasoning tokens are unknown and stored as 0. Snapshots carry `estimated: false`, `token_source: "reported"`, and `token_origin: "agy-transcript-json"`.
3. **Estimate.** Used only when neither real source exists. The writer uses `tiktoken`'s `cl100k_base` encoding when available, otherwise a regex tokenizer with a character-count fallback. It accumulates context from user/system steps and creates an event for each `PLANNER_RESPONSE` or `MODEL` step; output includes content, serialized tool calls, and thinking. The first response estimates zero cached input and later responses treat a flat 45% of accumulated context as cached, so single-turn sessions get 0% cached. This is a writer assumption, not measured cache usage. Snapshots carry `estimated: true` and no `token_origin`.

No cache-write field has been observed in agy's recorded usage, so AGY cache writes are recorded as 0 and new snapshots use zero additive cache writes.

**Calls and models.** With a conversation database, each `gen_metadata` row with non-zero usage counts as one model call. Events keep the recorded model ID, and a session that used several models is labelled `mixed`. For the other two tiers the model comes from AGY's `settings.json`, with a fallback when absent. This reflects the setting at capture time. The estimator still counts every model-source transcript line as a call, so its call counts run high.

**Gemini pricing.** The dashboard follows direct Gemini aliases in the [LiteLLM catalog](https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json). For example, Antigravity records `gemini-4-helium`, which LiteLLM maps to `gemini-helium`. The same mapping works with older caches that contain only the target rates. A rate published for the exact ID takes precedence. For some routing variants such as `gemini-3.7-flash-tiered`, `src/litellm_pricing.py` assumes the base model's rate because Google does not publish a separate price. Unknown IDs stay unpriced.

Antigravity records time to first token and streaming duration for each model call in its conversation databases. The Speed column divides total output tokens, including thinking, by the summed duration of calls with usable timing. It samples calls with at least 32 output tokens and durations of 1 to 300 seconds. Calls with missing timing, errors, or retries still count toward usage. Restarting the dashboard refreshes retained T3 Code history. The standalone backfill below refreshes retained CLI, App, IDE, and ACP history.

**Store guard.** `agy-conversation-db` ranks above `agy-transcript-json`, which ranks above estimates. At the same rank, the store keeps the fuller recorded snapshot or the fuller estimate when different transcript paths represent the same ID. It compares call count first and token total second. Replays preserve the same totals.

**Recovery.** Because the guard never lets a recorded snapshot be replaced by a smaller one, a decoder bug or an agy rewrite that leaves a session overcounted cannot be fixed by re-running the backfill alone. Either restore the store from a `scripts/backup_usage_db.py` backup, or delete that session's rows and re-run `--backfill`. For the second option, take a backup first and close agy, the dashboard, and any running writer. The schema has no foreign keys and nothing cascades, so delete the `token_events` rows and the `sessions` row explicitly. AGY session ids are the raw conversation id. Using the `sqlite3` shell on `~/.local/share/ai-usage/usage.db` (or `AI_USAGE_DB_PATH`):

```sql
BEGIN IMMEDIATE;
DELETE FROM token_events WHERE provider = 'antigravity' AND session_id = '<conversationId>';
DELETE FROM sessions WHERE provider = 'antigravity' AND session_id = '<conversationId>';
COMMIT;
```

Then run `python scripts/agy_usage_writer.py --backfill` for standalone AGY or `python -m src.t3_agy_usage` for T3 Code. Standalone AGY can fall back to its next available tier after pruning. T3 Code import requires the retained conversation database.

The installer replaces the external `agy-token-tracker` entry in `~/.gemini/config/hooks.json` with `PostInvocation` and `Stop` commands pointing to a frozen, content-addressed local release of the writer. After code changes, re-run `scripts/install_agy_usage_hooks.py` to deploy a new release.

T3 Code keeps its Antigravity ACP conversations in separate per-account profiles. A background importer checks those profiles on startup and every 30 seconds while it sees changes. When history is unchanged or absent, it checks less often. It checks both each conversation database and its SQLite write-ahead log. The shared store saves the source fingerprint with each imported session so a restart can reuse the capture until the source or parser changes. It uses the same native conversation IDs and recorded-call provenance as the standalone writer, so imports can be repeated without duplicating tokens. Usage already stored in the dashboard survives pruning by the provider.

```bash
python scripts/agy_usage_writer.py --backfill
python scripts/agy_usage_writer.py --status
```

`--backfill` re-imports every conversation, conversation databases first and then transcript-only sessions, and is idempotent. To upgrade:

1. Take a backup with `python scripts/backup_usage_db.py`.
2. Install the new hook with `python scripts/install_agy_usage_hooks.py`.
3. Run `python scripts/agy_usage_writer.py --backfill`.
4. Run the backfill once more after any agy session that was open during the upgrade has ended. An open session can still invoke an older frozen writer, which may replace a timed snapshot with token counts alone.

## Refresh performance

Several caches reduce repeated work:

- `src/app.py` caches the latest serialized response for each tool, time range, database path, and timezone. Database and WAL signatures, pricing catalog revision and metadata, and the current minute determine whether it needs a refresh.
- `src/parsers/aggregator.py` caches priced sessions per database/WAL signature, selected sources, pricing revision, and timezone. Rolling views reuse their aggregates until a relevant event moves into or out of a window. Provider health counts are shared across views for the same store revision.
- The default monthly bill uses a private, disposable cache at `${XDG_CACHE_HOME:-$HOME/.cache}/ai-usage-dashboard/priced-month.cache`. For complete, timestamped calls with stable prices, the cache holds up to 512 KiB of aggregate data. It contains no session IDs, titles, event records or arbitrary metadata. Reuse requires the same database and WAL revision, schema, prices, timezone and local day. A backward clock change also invalidates the snapshot. The server calculates the projection again for the current time.
- Sessions requiring reconciliation use the existing priced-session format at the same path, limited to 48 MiB. It can reuse unchanged sessions after checking their markers and usage fingerprints. Both formats use private files and atomic replacement. Only a stable, published response can schedule its cache write. Missing or invalid cache data falls back to the usage database. Neither format changes the database schema.
- `src/pricing.py` memoizes model/provider resolution and time-dependent rate selection. Catalog changes invalidate the derived pricing caches.

On a single-process launch with prewarming enabled, the local month read overlaps server startup. The reader checks call counters against session totals and reuses the pricing calculator's rates for matching model, service tier and context size. Reported prices, residual usage, future calls, ambiguous times and time-dependent rates use the general aggregator. On Python 3.14 and later, up to three isolated interpreters can divide a large month by call count. They return the bill and receipt first and then prepare compact priced events for the detailed request. The detailed request checks the store and pricing revisions before accepting these events. Smaller months and older Python versions use a serial read. The general aggregator can still use up to four interpreters.

A priced snapshot holds one bounded window of session display rows for grouped paging and search, which rolling views can prepare during aggregation. Grouping reads current session identities and parent relationships on each request. A wider snapshot with the same revision can reuse the 30-day heatmap when the earlier snapshot covers its full window.

The first request for a view waits for aggregation if it has not been cached. When enabled, startup prewarms the default bill view for all tools and the current month. The default month view loads in three stages.

1. The first response settles the meter and displays the bill, cost split, tokens, cache savings, run rate, model receipt, allocation and daily sparklines. The receipt skips its initial printing delay.
2. The detailed summary, chart scripts and 30-day calendar start loading 500 ms later. Scrolling or selecting a tab starts them immediately. A filter change cancels the pending load. The detailed request uses `defer=comparison,session_groups`.
3. Opening Insights requests the comparison, average session figures, and top sessions.

The initial bill uses the opt-in `/api/usage?tool=all&time_range=month&view=bill` representation for all tools and the current month without custom dates. It returns `view`, `tool`, `time_range`, `timezone`, `store`, `summary` with `cost_split_usd`, and `analytics` with `monthly_projection_usd`, `projected_30d_usd`, and `projection_basis`. The additive `landing` object contains `models`, `model_index`, `timeline` and `timeline_by_model` with just the fields the first screen uses. The existing `full` and `summary` views remain available. The earlier deferred summary view still supports the hidden `/api/usage` `defer` options `heatmap`, `comparison`, and `session_groups`. These options are ignored for `all` and closed `custom` ranges. Each representation is cached separately. Setting `AI_USAGE_STAGED=0` restores a single summary response with the existing analytics fields. A later stage that widens source coverage can reuse a completed month aggregate after checking store and pricing revisions, timezone, and window membership. The all-time view is built on demand. Headless background launches skip prewarming by default.

To compare a checkout against a local Git revision, run `.venv/bin/python scripts/benchmark_startup.py --baseline origin/main --pairs 7`. The benchmark launches both servers against the same temporary SQLite backup, runs empty-cache, restart and in-place correction cases, and checks the responses for parity. It measures elapsed time from launching the process to receiving data over HTTP. It excludes browser rendering and leaves the operating system's file cache intact. Add `--cold-only` to run just the empty-cache comparison.

Stale serving is explicit and poll-only. When an automatic poll with `allow_stale=true` finds changed inputs, it can return the cached response while starting one background refresh for that view. Initial loads, manual refreshes, and filter changes wait for current data. A rebuild is published only if the store signature, including the WAL, and pricing provenance remain unchanged. Otherwise, it is discarded and retried. After three attempts, sustained writes may still produce a self-consistent snapshot for waiting requests. It is cached under the starting revision, so polls can serve it while the next fresh request rebuilds. On a background refresh error, the previous response remains available and polls leave that view alone for 60 seconds. Non-poll requests are unaffected. Missing or unreadable stores are reported directly. Minute-based invalidation advances moving windows without database writes. The dashboard omits exact window timestamps from its requested representation, so a clock change alone can return HTTP 304 when displayed data is unchanged. Responses carry `Cache-Control: no-store` so the browser always checks with the server.

The page loads Chart.js asynchronously. Delayed Chart.js or Google Fonts downloads do not gate the initial usage request or bill render. Charts draw when their library and visible data are ready. `run.py --open` opens the browser after the server answers its local health check. The background launcher uses faster initial health polling.

On a copied store with 133,405 events, the median all-tools, all-time response took 5.21 seconds on the first request after startup, 5.1 milliseconds when warm, and 3.8 milliseconds on the first request after a write. The refreshed response was available about 1.4 seconds later. Transcript parser caches in `src/parsers/file_cache.py` are used by writers and backfills.

## Capture health

`/api/usage` includes a `store` block with `path`, `database_exists`, `readable`, `error`, and provider summaries containing `last_write_at` and `sessions`. The frontend shows chips for providers with stored sessions. A last write older than 24 hours is shown as the time usage was last recorded, indicating inactivity. A missing timestamp is shown as unknown. Neither state is a capture error. Missing or unreadable database errors are reported separately. These timestamps measure writes to SQLite, not hook approval or tool activity.

A missing or unreadable database produces a banner with setup or doctor guidance. A provider with no rows otherwise shows as empty. `scripts/doctor.py` checks the database, hook configuration, deployed publishers, retention job, and backups; it cannot approve Codex hooks.

## Time windows

`GET /api/usage` defaults to `time_range=30d` when the parameter is omitted. Pass `time_range=all` for all-time usage.

The current-month comparison uses month-to-date and compares it with the previous month through the same local day and time. If the previous month is shorter, its comparison ends at that month's end. Other bounded ranges compare with the immediately preceding window of equal duration. The current-month projection uses the month's actual calendar length. Other ranges show a normalized 30-day run rate from the selected range's average daily spend, including quiet days for bounded ranges.

Writers replace full session snapshots rather than adding cumulative totals as calls. Event timestamps let the aggregator count calls inside `month`, `30d`, `7d`, `24h`, and custom windows even when the conversation started earlier. AGY events contain per-call usage (recorded by agy, or the writer's per-response estimates for sessions with no recorded counts); they are not apportioned from one session total by character weights. Records without events fall back to session timestamps.

Model and calendar totals use the same stream of priced calls. A session with a reported charge and no call detail contributes its own counts and charge at the session timestamp. Model totals use each event's model. Sessions using multiple models can show `mixed`. User-only AGY transcripts produce no model-response events or tokens. Preset rolling ranges use instants; calendar-month and custom boundaries use the local timezone, including daylight saving. Set `AI_USAGE_TIMEZONE` to override it.

**Time to first token.** The TTFT column shows the median in the selected range, with the sample count below it. Positive timings up to 300 seconds count, including calls below the Speed thresholds.

- **Antigravity** uses recorded timing per call (field 11 of `gen_metadata`). Calls with generation errors or retries are excluded, as for Speed.
- **Codex** uses `time_to_first_token_ms` from a successful turn's completion record and assigns it to the first model request. It measures from turn start and can include hooks or compaction, so the table shows ≈. The turn's own Stop hook runs before Codex records the timing. A later capture or a history refresh can pick it up as long as the rollout is still available.
- **Claude Code** estimates TTFT (≈) by matching the first streamed thinking or tool block to its `api-request` record via `requestRef`. It gets the block start by subtracting `thinkingDurationMs` or `toolInputStreamMs` from the block's completion timestamp. This estimate includes local request-build time and requires an unambiguous match with no intervening API error.

Existing sessions gain TTFT when a writer replays retained logs that contain timing. The dashboard replays retained T3-managed Antigravity history when the capture parser version changes. For standalone Antigravity and Claude Code, run their `--backfill` commands. For Codex, run `python scripts/codex_usage_writer.py --refresh-history`.

## Costs

`src/pricing.py` expresses USD rates per million tokens for uncached input, cached input, output, and optional cache writes. It can refresh from LiteLLM's public price list with a 24-hour TTL, retaining a last-known-good local snapshot and bundled fallback rates. AGY capture activates the bundled rates and local cache without network access. Unknown models remain unpriced rather than receiving an assumed rate. Local records do not identify every billing tier, so estimated costs use standard short-context rates where applicable. There is no historical rate archive.

Period spend changes are summed from model-level priced contributions in the selected windows. Usage without a known rate remains unpriced rather than receiving a guessed cost, so model comparisons and session costs can be partial. Session averages count driver groups, with linked subagent activity in the same group counted as one session.

Each call uses its own rates, including any service tier and long-context adjustment. The dashboard keeps fractions of a microdollar through pricing and date filtering. For example, 1,000 one-token calls at $0.10 per million contribute $0.0001 even when spread across separate sessions.

The dashboard and simulator round final totals to six decimal places, with ties going to the nearest even microdollar. Comparisons and projections use the unrounded totals. A displayed change can therefore differ by one microdollar from subtracting the two displayed amounts.

```text
cost with caching = (uncached input × input rate
                   + cached input × cache-read rate
                   + output × output rate
                   + cache writes × applicable write rate) / 1,000,000

cost without caching = ((uncached input + cached input + cache writes) × input rate
                      + output × output rate) / 1,000,000

net savings = cost without caching − cost with caching
```

Reasoning tokens are a subset of output. Claude 5-minute and 1-hour cache writes are retained separately and priced at 1.25× and 2× input rates; writes can make net savings negative. Cache writes without a specific write rate use the regular input rate.

The cache hit rate is `cache read / (uncached input + cache read + cache write)`, as a percentage. Providers without cache writes (Codex, AGY) reduce to cache read / (uncached input + cache read). Claude previously showed about 100% because cache writes were left out of the denominator; with them included, the overall figure for the author's data is about 96%. The SQL views `provider_daily_summary` and `provider_model_summary` (and the legacy AGY-only `daily_summary` and `model_summary`) use the same definition, counting `cache_write_tokens` only for rows whose `cache_write_mode` is `additive`. Writers refresh the view definitions when they have drifted, without a `PRAGMA user_version` change.

Legacy AGY `embedded_in_input` cache-write counts are diagnostic and are zeroed on read to avoid counting them twice. New AGY snapshots have zero additive writes because no cache-write field has been observed in agy's recorded usage. Token provenance (`estimated`/`token_source`) is separate from cost provenance (`cost_source`/`pricing_status`); token provenance is stored at session level, with finer provenance on events where available.

AGY capture prices using the bundled catalog and local pricing cache. If a rate is missing locally, that usage is stored unpriced; capture does not fetch the LiteLLM index. During dashboard aggregation, usage may be repriced from its raw model id using the pricing data currently available. SQL summary views (`provider_daily_summary`, `provider_model_summary`, and the legacy AGY views) sum stored costs, so SQL totals can differ from dashboard totals after repricing. Because rates are not archived historically, dashboard totals may change as the local rate data changes.

The internal routing simulator calculates a counterfactual cost for routing selected source-model usage to a destination model. Source models are limited to those observed in the current tool and time selection, and destinations are limited to observed models with known prices. It can scope the scenario to all usage, driver usage, or subagent usage and leaves unselected usage unchanged. Usage it cannot compare, including cases with unknown prices or lineage, is listed as excluded and can make the result partial.

When unique entries for both models exist in the same [Artificial Analysis Intelligence Index](https://artificialanalysis.ai/) snapshot, the simulator calculates the selected source workload's API-equivalent cost and multiplies it by the destination cost per task divided by the source cost per task. Each model uses Medium reasoning effort for Gemini Neon and GPT Astra and High for all other models, regardless of recorded session effort. The calculation does not round intermediate values. Any displayed task count represents benchmark-equivalent tasks, not a count of the user's completed tasks. Benchmark results reflect their own workload and do not guarantee equivalent quality or task completion.

The capability assessment compares Intelligence Index, FrontierCode and Terminal-Bench scores for the selected model generations and assumed efforts. The dashboard enables it by default and offers a checkbox to turn it off. It uses the repository's chart data for scores and task costs without an Artificial Analysis API call or API response parsing. Its API-equivalent routed baseline and destination estimate are separate from the existing simulator totals. The signed cost change is destination cost minus baseline. Credited savings apply a capability credit only to positive routed savings. Untouched and excluded usage is outside that amount. Assessment coverage identifies exclusions affecting the routed cohort, while the legacy overall result can remain partial because of unrelated unpriced untouched usage. Missing or incompatible evidence leaves the assessment unassessed instead of assigning a savings credit. See the [capability adjustments guide](docs/capability-simulator.html) for synthetic examples and the [setup guide](docs/SETUP.md#capability-assessment-data) for the chart data.

The selected efforts are assumptions for the entire source cohort, even when recorded effort varies. Defaults are Medium for Gemini Neon and GPT Astra and High for other models. Changing source effort changes the benchmark cost ratio against the same routed baseline. The FrontierCode weight controls the weighted coding gap, while either coding benchmark can still trigger a warning or cap at zero weight. The lower of the intelligence and coding credits determines credited savings. A comparable status describes these benchmark scores and does not prove that models are interchangeable, predict a bill, or measure task success.

`GET /api/routing-simulation` accepts `capability=true` to add an `assessment` to a scenario response. Optional `source_effort` and `destination_effort` values are `low`, `medium`, `high`, `xhigh`, `max`, or `non-reasoning`. `frontiercode_weight` is an integer from 0 to 100 and defaults to 60. The assessment includes its baseline, estimated cost, signed change, credited savings, status, reason, inputs, coverage, and provenance. A scoped options request with `capability=true` supplies available and default efforts per model and a capability availability reason. Existing fields retain their previous meaning.

For the cost-only simulator, an optional user-supplied key enables benchmark data as described in the [setup guide](docs/SETUP.md#optional-model-simulator-setup). The server fetches the paginated catalog and sends no usage data. It keeps a private seven-day cache at `${XDG_CACHE_HOME:-$HOME/.cache}/ai-usage-dashboard/aa-task-costs.json`, serving stale data while a refresh runs in the background. With no key or usable snapshot, or when the required benchmark is missing or ambiguous for either model, the simulator falls back to repricing the observed token counts and cache mix at the destination rates. It does not substitute another effort benchmark. An identical source and destination retains the baseline cost.

## Frontend

`dashboard.js` requests `/api/usage` on load, filter changes, and auto-refresh. Auto-refresh defaults to 10 minutes and pauses while the page is inactive. The response contains usage, analytics, pricing with freshness metadata, and store health. Odometers, charts, tables, and capture chips use the same selected window. Session search is server-side: `/api/usage/sessions` filters the whole store by `q` and returns one page at a time (`offset`, `limit` up to 100, plus `total`). New requests cancel in-flight requests through an `AbortController`.

Insights reports estimated-token share and unknown-token coverage separately from cost provenance. Token coverage describes the origin of token counts; cost provenance describes whether costs are reported, estimated from catalog rates, or unavailable. The model-allocation readout defaults to Haiku at a 60 to 70% target band. Its tracked models and band can be configured and are saved in browser-local storage. Cache reads can be included or left out of the share calculation.

See [setup and the file tree](README.md) for entry points, and [retention](docs/CODEX_RETENTION.md) for optional transcript deletion.
