# AI usage and cost dashboard

A local dashboard that prices your Codex, Claude Code, and Antigravity usage at pay-as-you-go API rates. Hooks, history backfills, and a T3 Code importer write token counts into one SQLite file on your machine. The dashboard reads that file and prices it with LiteLLM's public rate list. It needs no provider API keys, and usage data never leaves the machine.

![The meter for one month: $355.46 on a Nixie-tube register, token and cost splits, a receipt of the top models, and burn rate, cache, and Haiku share readouts](docs/screenshots/hero.png)

## Where a session's money went

A driver session that hands work to subagents shows up as one row. Under it, the cost splits into the driver's own turns and one line per subagent provider. The most expensive session in the screenshot cost $41.51, and only $7.42 of that was the Opus driver. Claude subagents spent $25.04 and Codex subagents $9.05.

The split works across tools. When Claude Code delegates to Codex or Antigravity through T3 Code's `delegate_task`, those runs land under the Claude session that started them. The dashboard finds parents in four places: Claude's `subagents/agent-*.jsonl` files, the `thread_spawn_edges` table in Codex's `state_5.sqlite`, Antigravity's `parent_conversation_id`, and T3 Code's `statev2.sqlite`. Per-session averages count driver groups, so a session with twenty subagent runs counts once.

![Top sessions by cost, each broken into driver, Claude subagents, Codex subagents, and agy subagents](docs/screenshots/top-sessions.png)

## Compared with last period

Insights puts the current range next to the one before it. "This month" compares against the whole previous calendar month. Past 30 days, 7 days, 24 hours, and custom ranges compare against the window of the same length just before. All time has nothing to compare against.

"What moved spend" explains the difference model by model. It ranks up to six models by how much their cost changed and marks models that are new this period or went unused. Smaller changes fold into one row, and a rounding line appears when needed, so the rows add up to the net change shown. In the screenshot, spend fell from $1,168.93 to $355.46, and Opus alone accounts for $732 of the drop.

![Period comparison of cost, tokens, and calls, and the per-model change in spend against the previous calendar month](docs/screenshots/period-comparison.png)

## What caching is worth

The meter splits tokens and cost into cache reads, cache writes, fresh input, and output, on two bars stacked so you can compare them. This month, 95% of 1.26 billion tokens were cache reads. They made up most of the volume and about a third of the cost. The same usage without caching would have cost $2,590.07, so caching saved $2,234.61.

The readout next to it shows the blended rate per million tokens with and without caching, and a burn rate that projects 30 days from the range's daily average. Haiku share tracks Haiku's part of all Claude tokens against a 60 to 70% target band, with a toggle that leaves cache reads out.

## Speed and latency per model

The Models ledger lists each model's cache hit rate, output speed in tokens per second, median time to first token, and blended price per million tokens. Antigravity records time to first token directly. Codex reports it once per turn, and Claude Code's is estimated from request logs. Both carry a `≈`.

![Models ledger with tokens, cache hits, tokens per second, time to first token, and cost per million tokens](docs/screenshots/models.png)

## A calendar that turns into a city

The 30-day heatmap colours each day by cost, tokens, or calls, counts your current streak, and pins a day's breakdown when you click it. The cube button turns it into a 3D city you can rotate. Each tower is one day, its height is the token count, and its roof colour is the cost. Hovering a model in the ledger, or in the donut's Models view, highlights it in the daily chart and in whichever calendar view is showing.

![Daily spend and calls for the month next to the 30-day heatmap drawn as a 3D city, one tower per day](docs/screenshots/skyline.png)

## Where the numbers come from

Rates come from LiteLLM's price list, cached for 24 hours. If a refresh fails, the dashboard keeps the last good rates. A model without a known rate gets an `unpriced` tag instead of a guessed price, and totals that include it are marked partial. Standalone Antigravity sessions sometimes have no recorded token counts. For those, the writer estimates tokens from transcript text with `tiktoken`, or a regex count if it is not installed. Estimated rows carry an `est.` tag, and totals that combine estimated and reported counts show `mixed`. Chips in the top bar show when each tool last wrote a row and turn amber after 24 hours of silence.

## Quick start

Use Python 3.12 or newer and run these from the repository root.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt tiktoken
python scripts/install_codex_usage_hooks.py
```

After every Codex hook install, open `/hooks` in Codex and approve the new definitions, then start a fresh session or reopen Codex Desktop.

```bash
python scripts/install_claude_usage_hooks.py
python scripts/install_agy_usage_hooks.py
python scripts/codex_usage_writer.py --backfill
python scripts/claude_usage_writer.py --backfill
python scripts/agy_usage_writer.py --backfill
python scripts/doctor.py
python run.py --open
```

The dashboard runs at http://127.0.0.1:8765.

The [setup guide](docs/SETUP.md) covers database migration, Codex transcript retention, the background launcher, T3 Code import, environment variables, and the API. [How it works](HOW_IT_WORKS.md) explains the read path, estimates, and caches.
