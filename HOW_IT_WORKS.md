# How the dashboard works

The Rust executable serves the dashboard, handles provider hooks and imports history. These commands run independently and share one SQLite file. Capture continues when the dashboard is closed. The default file is `~/.local/share/ai-usage/usage.db`, overridden by `AI_USAGE_DB_PATH`.

## Read path

1. `launch.sh` starts the executable in the foreground. On macOS, `launch_background.sh` stages the executable and a launch script in the user's dashboard state directory. It checks the PID, working directory, listening socket and health endpoint before reusing an instance.
2. Axum on a single-threaded Tokio runtime serves the HTML and static assets embedded by `build.rs`. The browser requests the bill, its detailed summary, and deferred sections as needed. Filters, search and the simulator use the same local API.
3. `native/server.rs` validates requests and caches up to 16 serialized usage responses, with a combined limit of 64 MiB allocated on demand. Database and WAL file changes, price updates, timezone changes and clock minutes affect freshness. Conditional requests use a content-derived ETag. A poll that allows stale data may receive the previous view while a refresh waits for the worker. Each view can queue one refresh. The cache rejects stale views across changes to the database identity, local day, timezone or pricing revision. After a database or WAL change, the server checks that SQLite can still read the schema before serving a stale response. A failed check clears the cached views.
4. On a miss the server runs a single temporary analytics instance of the same executable. Anonymous pipes carry the requests and responses. This process reads the usage database with read-only SQLite flags, a small page cache and an explicit transaction. Provider health and external parent links are separate observations.
5. `native/views.rs` reads the current month for the first bill and defers the rolling calendar, timing statistics and hourly charts. The worker can pass the priced month to the next matching details request, which reads only earlier calendar days. A revision change discards that handoff. Other views use a single covering window for the selected period, comparison period and heatmap. The server tries up to three times if the revision changes during a read. When writes continue throughout all three attempts, the last consistent result can advance automatic polls. A fresh request still reads the store again.
6. The temporary process can reuse packed headers for the month and all-time views. Flat searches decode only the matching page. Grouped searches resolve parent links and include the totals for every member of a matching conversation. The worker exits after four idle seconds, returning the memory from the scans to the OS. A later request may scan the relevant period again.

On macOS and Linux the server can reuse up to 512 KiB of monthly aggregates at `${XDG_CACHE_HOME:-$HOME/.cache}/ai-usage-dashboard/priced-month.cache`. The private file excludes session IDs, titles, events and transcript metadata. Reuse requires matching calculation code, rates, database and WAL revisions, timezone and local date. The server rechecks store health and computes projections at the current time. Corrupt files, unsafe permissions, clock rollback and future calls later that day prevent reuse.

Large queries can temporarily use substantially more memory than the idle server. Startup prewarming is optional. No database service or resident analytics worker is required.

## Capture

`install-hooks` copies a frozen executable into a content-addressed release for each selected provider. Its command identifies the provider and database. Existing installed hooks keep working independently of a server upgrade. See [setup and updates](docs/SETUP.md#capture-and-history) for installation, approval and rollback.

Codex keeps the fixed `usage-publisher/launch.py` filename from the Python installer. The installer stages a verified native copy next to the active file, then switches it with an atomic rename. Already-running hooks finish on the previous executable. If publishing new settings fails, the installer restores the prior launcher. A binary-only update leaves the four hook definitions byte-for-byte unchanged. Claude and Antigravity still run their versioned executables directly.

`native/writer.rs` uses an immediate transaction to replace a session snapshot and its events together. Capture revisions protect newer snapshots from older parses, and stable event IDs support deduplication. A failed write rolls back the transaction. The capture metadata allowlist excludes transcript bodies. The [shared database guide](docs/SHARED_USAGE_DB.md) describes schema, backup and recovery.

Codex and Claude accept epoch seconds and milliseconds as numbers or numeric strings. ISO timestamps with an explicit offset preserve that instant. When an offset is missing, the hook uses the dashboard timezone (`AI_USAGE_TIMEZONE`, then `TZ`, then the system timezone) and converts the result to UTC for storage.

### Codex

`codex-hook` reads the named rollout and local thread metadata. It handles modern per-response usage and older token-count records. It uses the agent transcript for `SubagentStop`. A later hook can retry incomplete input or a missed deadline. If Codex reports only a total or a total above the sum of its components, the hook preserves the unexplained portion without assigning it to input or output. The routing simulator includes those tokens in the applicable routed, untouched or excluded total. Pricing by component cannot estimate a charge for that portion.

A total-only status can indicate context-window capacity. When a separate cumulative breakdown accounts for missing usage, the hook keeps the exact responses and records the difference without adding a call. It assigns no price to any remaining unexplained count.

A recorded turn start fixes its service tier once the initial setting is known. A subsequent thread setting applies to the next turn, even when usage arrives late. A response-specific tier takes precedence. An explicit unrecognized tier stays unpriced.

### Claude Code

`claude-hook` reads the designated JSONL transcript. Model, tool, token counts, cache writes by lifetime, response identity and timing come from the captured records. The parser uses the most recent nonempty usage object for each response. If the message has no counters, it checks the enclosing record. An empty update leaves the earlier observation intact. The writer reconciles copied response IDs across resumed sessions. At session end it also checks local subagent history.

### Antigravity (AGY)

`agy-hook` prefers per-call usage from the conversation database, followed by recorded JSON counts. Where neither exists, the standalone writer estimates from text using a regex and character counts. That fallback can differ from the optional tokenizer used by older publishers. Recorded usage retains precedence over a lower-quality replay.

When an older store has both a raw conversation ID and the same ID prefixed with `antigravity:`, the reader combines their calls before applying the date filter. This leaves the stored rows intact.

The dashboard also imports T3 Code's Antigravity conversation databases. It checks file revisions and saved fingerprints, batches changed sessions, and backs off to five minutes when idle. Set `AI_USAGE_T3_SYNC=0` to disable this writer. The separate `import-t3` command explicitly replays retained history. Neither path needs a network request for pricing.

## Refresh performance

The [verification commands](docs/SETUP.md#run-tests) exercise the release binary. The benchmark copies a SQLite snapshot, isolates the servers' home directories and uses the local pricing cache. It checks a one-token correction on that copy. For repeatable financial comparisons, use its fixed clock and an explicit historical baseline. Provider lineage lookups, browser rendering and long-running background usage need separate measurements.

## Capture health

`/api/usage` includes a `store` block with `path`, `database_exists`, `readable`, `error`, and provider summaries containing `last_write_at` and `sessions`. The frontend shows chips for providers with stored sessions. A last write older than 24 hours is shown as the time usage was last recorded, indicating inactivity. A missing timestamp is shown as unknown. Neither state is a capture error. Missing or unreadable database errors are reported separately. These timestamps measure writes to SQLite, not hook approval or tool activity.

A missing or unreadable database produces a banner with setup or doctor guidance. A provider with no rows otherwise shows as empty. `scripts/doctor.py` checks the database, hook configuration, deployed publishers, retention job, and backups; it cannot approve Codex hooks.

## Time windows

`GET /api/usage` defaults to `time_range=30d` when the parameter is omitted. Pass `time_range=all` for all-time usage.

The current-month comparison uses month-to-date and compares it with the previous month through the same local day and time. If the previous month is shorter, its comparison ends at that month's end. Other bounded ranges compare with the immediately preceding window of equal duration. The current-month projection uses the month's actual calendar length. Other ranges show a normalized 30-day run rate from the selected range's average daily spend, including quiet days for bounded ranges.

Writers replace full session snapshots rather than adding cumulative totals as calls. Event timestamps let the aggregator count calls inside `month`, `30d`, `7d`, `24h`, and custom windows even when the conversation started earlier. AGY events contain per-call usage (recorded by agy, or the writer's per-response estimates for sessions with no recorded counts); they are not apportioned from one session total by character weights. Records without events fall back to session timestamps.

If a reported session total exceeds the retained reported calls, the all-time receipt and charts include the balance at the session timestamp, without adding a call or pricing those tokens again. Date filters use the retained call amounts. A missing call timestamp falls back to the available session time.

Model and calendar totals use the same stream of priced calls. A session with a reported charge and no call detail contributes its own counts and charge at the session timestamp. Model totals use each event's model. Sessions using multiple models can show `mixed`. User-only AGY transcripts produce no model-response events or tokens. Preset rolling ranges use instants; calendar-month and custom boundaries use the local timezone, including daylight saving. Set `AI_USAGE_TIMEZONE` to override it.

**Time to first token.** The TTFT column shows the median in the selected range, with the sample count below it. Positive timings up to 300 seconds count, including calls below the Speed thresholds.

- **Antigravity** uses recorded timing per call (field 11 of `gen_metadata`). Calls with generation errors or retries are excluded, as for Speed.
- **Codex** uses `time_to_first_token_ms` from a successful turn's completion record and assigns it to the first model request. It measures from turn start and can include hooks or compaction, so the table shows ≈. The turn's own Stop hook runs before Codex records the timing. A later capture or a history refresh can pick it up as long as the rollout is still available.
- **Claude Code** estimates TTFT (≈) by matching the first streamed thinking or tool block to its `api-request` record via `requestRef`. It gets the block start by subtracting `thinkingDurationMs` or `toolInputStreamMs` from the block's completion timestamp. This estimate includes local request-build time and requires an unambiguous match with no intervening API error.

Existing sessions gain TTFT when a writer replays retained logs that contain timing. Use `target/release/ai-usage-dashboard import-t3` to explicitly replay retained T3 Antigravity history. For standalone Antigravity and Claude Code, run their `--backfill` commands. For Codex, run `target/release/ai-usage-dashboard codex-hook --refresh-history`.

## Costs

`native/pricing.rs` expresses USD rates per million tokens for uncached input, cached input, output, and optional cache writes. It can refresh from LiteLLM's public price list with a 24-hour TTL, retaining a last-known-good local snapshot and bundled fallback rates. AGY capture activates the bundled rates and local cache without network access. Unknown models remain unpriced rather than receiving an assumed rate. Local records do not identify every billing tier, so estimated costs use standard short-context rates where applicable. There is no historical rate archive.

Period spend changes are summed from model-level priced contributions in the selected windows. Usage without a known rate remains unpriced rather than receiving a guessed cost, so model comparisons and session costs can be partial. Session averages count driver groups, with linked subagent activity in the same group counted as one session.

A pricing refresh reapplies the models observed during this server run. When a session and all its available calls report charges, the all-time total uses the reported session charge. Missing calls add no estimated charge in that case. For sessions that mix reported and estimated calls, the dashboard reprices the estimated portion.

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

The cache hit rate is `cache read / (uncached input + cache read + cache write)`, as a percentage. When a record has zero cache writes, this reduces to cache read / (uncached input + cache read). Claude previously showed about 100% because cache writes were left out of the denominator; with them included, the overall figure for the author's data is about 96%. The SQL views `provider_daily_summary` and `provider_model_summary` (and the legacy AGY-only `daily_summary` and `model_summary`) use the same definition, counting `cache_write_tokens` only for rows whose `cache_write_mode` is `additive`. Writers create missing views and update recognized historical definitions in the write transaction. Custom definitions and `PRAGMA user_version` stay unchanged.

Legacy AGY `embedded_in_input` cache-write counts are diagnostic and are zeroed on read to avoid counting them twice. New AGY snapshots have zero additive writes because no cache-write field has been observed in agy's recorded usage. Token provenance (`estimated`/`token_source`) is separate from cost provenance (`cost_source`/`pricing_status`); token provenance is stored at session level, with finer provenance on events where available.

AGY capture prices using the bundled catalog and local pricing cache. If a rate is missing locally, that usage is stored unpriced; capture does not fetch the LiteLLM index. During dashboard aggregation, usage may be repriced from its raw model id using the pricing data currently available. SQL summary views (`provider_daily_summary`, `provider_model_summary`, and the legacy AGY views) sum stored costs, so SQL totals can differ from dashboard totals after repricing. Because rates are not archived historically, dashboard totals may change as the local rate data changes.

The internal routing simulator calculates a counterfactual cost for routing selected source-model usage to a destination model. Source models are limited to those observed in the current tool and time selection, and destinations are limited to observed models with known prices. It can scope the scenario to all usage, driver usage, or subagent usage and leaves unselected usage unchanged. Usage it cannot compare, including cases with unknown prices or lineage, is listed as excluded and can make the result partial.

When unique entries for both models exist in the same [Artificial Analysis Intelligence Index](https://artificialanalysis.ai/) snapshot, the simulator calculates the selected source workload's API-equivalent cost and multiplies it by the destination cost per task divided by the source cost per task. Each model uses Medium reasoning effort for Gemini Neon and GPT Astra and High for all other models, regardless of recorded session effort. The calculation does not round intermediate values. Any displayed task count represents benchmark-equivalent tasks, not a count of the user's completed tasks. Benchmark results reflect their own workload and do not guarantee equivalent quality or task completion.

The capability assessment compares Intelligence Index, FrontierCode and Terminal-Bench scores for the selected model generations and assumed efforts. The dashboard enables it by default and offers a checkbox to turn it off. It uses the repository's chart data for scores and task costs without an Artificial Analysis API call or API response parsing. Its API-equivalent routed baseline and destination estimate are separate from the existing simulator totals. The signed cost change is destination cost minus baseline. Credited savings apply a capability credit only to positive routed savings. Untouched and excluded usage is outside that amount. Assessment coverage identifies exclusions affecting the routed cohort, while the legacy overall result can remain partial because of unrelated unpriced untouched usage. Missing or incompatible evidence leaves the assessment unassessed instead of assigning a savings credit. See the [capability adjustments guide](docs/capability-simulator.html) for synthetic examples and the [setup guide](docs/SETUP.md#capability-assessment-data) for the chart data.

The selected efforts are assumptions for the entire source cohort, even when recorded effort varies. Defaults are Medium for Gemini Neon and GPT Astra and High for other models. Changing source effort changes the benchmark cost ratio against the same routed baseline. The FrontierCode weight controls the weighted coding gap, while either coding benchmark can still trigger a warning or cap at zero weight. The lower of the intelligence and coding credits determines credited savings. A comparable status describes these benchmark scores and does not prove that models are interchangeable, predict a bill, or measure task success.

`GET /api/routing-simulation` accepts `capability=true` to add an `assessment` to a scenario response. Optional `source_effort` and `destination_effort` values are `low`, `medium`, `high`, `xhigh`, `max`, or `non-reasoning`. `frontiercode_weight` is an integer from 0 to 100 and defaults to 60. The assessment includes its baseline, estimated cost, signed change, credited savings, status, reason, inputs, coverage, and provenance. A scoped options request with `capability=true` supplies available and default efforts per model and a capability availability reason. Existing fields retain their previous meaning.

For the cost-only simulator, an optional user-supplied key enables benchmark data as described in the [setup guide](docs/SETUP.md#optional-model-simulator-setup). The server fetches the paginated catalog and sends no usage data. It keeps a private seven-day cache at `${XDG_CACHE_HOME:-$HOME/.cache}/ai-usage-dashboard/aa-task-costs.json`, serving stale data while a refresh runs in the background. The server retains refresh and retry state when the analytics worker exits. With no key or usable snapshot, or when the required benchmark is missing or ambiguous for either model, the simulator falls back to repricing the observed token counts and cache mix at the destination rates. It does not substitute another effort benchmark. An identical source and destination retains the baseline cost.

## Frontend

`dashboard.js` requests `/api/usage` on load, filter changes, and auto-refresh. Auto-refresh defaults to 10 minutes and pauses while the page is inactive. The response contains usage, analytics, pricing with freshness metadata, and store health. Odometers, charts, tables, and capture chips use the same selected window. Session search is server-side: `/api/usage/sessions` filters the whole store by `q` and returns one page at a time (`offset`, `limit` up to 100, plus `total`). New requests cancel in-flight requests through an `AbortController`.

Insights reports estimated-token share and unknown-token coverage separately from cost provenance. Token coverage describes the origin of token counts; cost provenance describes whether costs are reported, estimated from catalog rates, or unavailable. The model-allocation readout defaults to Haiku at a 60 to 70% target band. Its tracked models and band can be configured and are saved in browser-local storage. Cache reads can be included or left out of the share calculation.

See [setup](docs/SETUP.md) for entry points, and [retention](docs/CODEX_RETENTION.md) for optional transcript deletion.
