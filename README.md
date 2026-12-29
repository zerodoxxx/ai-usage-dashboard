# AI usage and cost dashboard

A local Rust and SQLite dashboard that prices your Codex, Claude Code, and Antigravity usage at pay-as-you-go API rates.

- Hooks, history backfills, and a T3 Code importer write token counts into one SQLite file on your machine.
- The dashboard reads that file and estimates costs from locally available pricing: a bundled catalog and a cached LiteLLM rate list. AGY capture uses this local data without fetching rates.
- It needs no provider API keys, and usage data never leaves the machine. The default capability assessment uses bundled chart data. An optional Artificial Analysis key enables task-based estimates when capability adjustments are turned off.

![One month on the meter, with $355.46 on a Nixie-tube register, token and cost splits, a receipt of the top models, and burn rate, cache, and Haiku share readouts](docs/screenshots/hero.png)

## Where a session's money went

In **Sessions**, the agent you talk to appears on the main row. Its totals include all linked work within the current filters. Up to three individual sub-sessions appear underneath, most recent first. Select **…** to see the rest.

Search for words such as `A2A agent` to find sessions whose title, model, tool, or ID contains every word, regardless of order or case. A matching linked session brings up its main row, whose totals still cover the group within the current filters.

- In **Insights**, the cost breakdown shows one line for the driver's own turns and one for each subagent provider.
- The top session in the screenshot cost $41.51. The Opus driver spent $7.42 of it, Claude subagents $25.04, and Codex subagents $9.05.
- The split works across tools. When Claude Code delegates to Codex or Antigravity through T3 Code's `delegate_task`, those runs appear under the Claude session that started them.
- The dashboard reads parent links from Claude's `subagents/agent-*.jsonl` files, the `thread_spawn_edges` table in Codex's `state_5.sqlite`, Antigravity's `parent_conversation_id`, and T3 Code's `statev2.sqlite`.
- Per-session averages count driver groups, so a session with twenty subagent runs counts once.

![Top sessions by cost, each broken into driver, Claude subagents, Codex subagents, and agy subagents](docs/screenshots/top-sessions.png)

## Compared with last period

Insights compares the selected range with the one before it.

- "This month" compares month-to-date with the same local day and time in the previous month, capped at that month's end.
- Past 30 days, 7 days, 24 hours, and custom ranges compare with the window of the same length just before.
- All time has no comparison.

"What moved spend" breaks the change down by model.

- It ranks up to six models by how much their cost changed.
- It marks models that are new this period or went unused.
- The change is built from each model's priced usage contributions in the selected windows. Unpriced usage is not guessed, so a comparison can be partial.
- Smaller changes fold into one row. A rounding line appears when needed, so the rows add up to the net change shown.
- In the screenshot, spend fell from $1,168.93 to $361.55, and Opus accounts for $729 of the drop.

![Older period comparison showing cost, tokens, and calls against the previous calendar month](docs/screenshots/period-comparison.png)

## What caching is worth

- The meter splits tokens and cost into cache reads, cache writes, fresh input, and output, on two stacked bars.
- This month, cache reads were 95% of 1.26 billion tokens and about a third of the cost.
- The same usage without caching would have cost $2,590.07, so caching saved $2,234.61.
- The blended rate shows the price per million tokens with and without caching.
- This month's projection uses the actual calendar length of the month. Other ranges show a normalized 30-day run rate from the selected range's average daily spend, including quiet days in bounded ranges.
- The allocation readout defaults to Haiku's share of Claude tokens against a 60 to 70% target. You can choose models and a target band; the setting stays in this browser. A toggle leaves cache reads out.

## Speed and latency per model

The Models ledger lists, for each model:

- cache hit rate
- output speed in tokens per second
- median time to first token
- blended price per million tokens

Antigravity records time to first token directly. Codex reports it once per turn, and the dashboard estimates Claude Code's from request logs. Both carry a `≈`.

![Models ledger with tokens, cache hits, tokens per second, time to first token, and cost per million tokens, next to the cost-by-tool donut and the daily cache hit rate](docs/screenshots/models.png)

## A calendar that turns into a city

- The 30-day heatmap colours each day by cost, tokens, or calls.
- It counts your current streak and pins a day's breakdown when you click it.
- The cube button redraws it as a 3D city you can rotate. Each tower is one day, its height is the token count, and its roof colour is the cost.
- Hovering a model in the ledger, or in the donut's Models view, highlights it in the daily chart and in whichever calendar view is showing.

![Daily spend and calls for the month next to the 30-day heatmap drawn as a 3D city, one tower per day](docs/screenshots/skyline.png)

## Where the numbers come from

- Pricing uses bundled rates and a locally cached LiteLLM price list, refreshed when online. AGY capture reads the bundled catalog and local cache without network access; there is no historical rate archive, so later dashboard aggregation may price stored usage with the rates currently available.
- A model without a known rate gets an `unpriced` tag instead of a guessed price, and the dashboard marks totals that include it as partial.
- The Model Simulator's default capability assessment uses bundled [Artificial Analysis](https://artificialanalysis.ai/) chart data and selectable effort assumptions without a key. With capability adjustments turned off, the cost-only simulator uses Medium effort for Gemini Neon and GPT Astra and High for other models, regardless of recorded effort. If either required benchmark is missing or ambiguous, it estimates using observed tokens and target model rates. Set up an optional key for cost-only estimates using the [setup guide](docs/SETUP.md#optional-model-simulator-setup).
- SQL summaries sum the costs stored with usage rows; those stored costs may differ from dashboard totals when aggregation reprices usage.
- Some standalone Antigravity sessions have no recorded token counts. For those, the writer estimates tokens from transcript text using a regex and character-count fallback.
- Estimated rows carry an `est.` tag. Totals that combine estimated and reported counts show `mixed`.
- Insights shows the estimated-token share and any tokens with unknown provenance. This is about token counts; whether costs are estimated or unavailable is tracked separately.
- Token provenance is recorded at session level, with finer event-level provenance where available.
- Chips in the top bar show when each tool last wrote a row. After 24 hours without a write, the chip says when usage was last recorded. That indicates inactivity, not a capture error. Missing or unreadable database errors appear separately.

## Quick start

Use a current stable Rust toolchain with Cargo and a C compiler for bundled SQLite. On macOS, install the Xcode command line tools if needed. Run these commands from the checkout.

```bash
./setup.sh
./launch_background.sh
```

Setup builds the Rust executable. Choose **1** for Codex, **2** for Claude Code, **3** for Antigravity (under `~/.gemini`), or combine them with commas. Enter `all` for all three or press Enter for none. Confirm hook installation once, then choose which histories to import. The simulator key is optional. Setup, capture and launch work without Python.

**Upgrading from Python?** Run `./setup.sh` from this checkout. Select the hooks you want to migrate. Setup keeps the existing version 1 SQLite history and capture state, backs up older databases before upgrading them, and offers to switch a running managed Python dashboard to Rust on the same port. Skip history imports if your usage is already recorded. Unselected hooks keep their current commands, so retain any Python environment they still use. See [upgrade and rollback](docs/SETUP.md#upgrade-and-rollback) for custom database paths and older Antigravity stores.

For a foreground session use `./launch.sh`. Both launchers build automatically when the executable is missing. Rebuild a running native dashboard after pulling changes with `./launch_background.sh --restart --setup`.

Codex runs the native executable directly at `~/.codex/usage-publisher/launch.py`. The historical filename is retained for a stable path. No Python interpreter is required. Review the four commands in `/hooks` on first install or when switching from Python or a versioned binary path. Future binary-only upgrades keep the commands unchanged. The [setup guide](docs/SETUP.md) explains how to preview hook changes and check capture.

The dashboard runs at http://127.0.0.1:8765.

- The [setup guide](docs/SETUP.md) covers database migration, Codex transcript retention, the background launcher, T3 Code import, environment variables, and the API.
- [How it works](HOW_IT_WORKS.md) explains the read path, estimates, and caches.
- The [capability adjustments guide](docs/capability-simulator.html) explains the assessment with synthetic examples. See the [score maintenance instructions](docs/SETUP.md#add-or-update-model-capability-scores) to add or update bundled chart data.
