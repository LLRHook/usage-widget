# AI Usage Tray

<p align="center">
  <img src="assets/logo.png" alt="AI Usage Tray logo" width="180">
</p>

Windows tray icons for local Claude Code and Codex CLI usage.

The app runs four notification-area icons:

- Claude 5-hour window
- Claude weekly window
- Codex 5-hour window
- Codex weekly window

Each icon shows percentage left. Clicking any icon opens the native stats dashboard with today's totals, Claude and Codex API-value estimates, model split, top projects/tools, activity heatmap, and recent daily totals.

![Tray icons](docs/media/tray-icons.png)

![Dashboard](docs/media/dashboard.png)

![Tray demo](docs/media/tray-demo.gif)

## Plan a session offline

Open [pace.html](pace.html) in a browser. The file works by itself. It
never reads an account or saves entries. Enter the **used** percentage
for each window, the time until it resets and how many minutes you want
to work. The tray shows **left**, so 37.5% left means 62.5% used.

In the example, the five-hour window has 37.5 points left for 150 minutes.
An hour at an even pace would use 15 points. The weekly window has
40 points for 100 hours, or 0.40 points for that hour. Compare each
reading only to its own target. The scales differ. Use **Keep for
comparison**, change the session to 45 minutes and compare 11.25 and
0.30 points with the first plan. Printing includes the entered readings.

The dashboard uses the next hour, stopping sooner if the window resets.
Missing readings have no target. A target is a guide to spreading usage
over time. It cannot predict how much a particular task will consume.

## How to read the estimates

The Claude and Codex cards, model list, command-line summary and offline fixture report
use a common Standard text-rate estimate. The API-equivalent value cannot
tell you how much a subscription, credit pack or invoice cost. A rate-only
event does not reset the previous token counters.

- [OpenAI's pricing table](https://developers.openai.com/api/docs/pricing)
  and the [GPT-6.2 Astra model page](https://developers.openai.com/api/docs/models/gpt-6.2-astra)
  supply the GPT-6 text rates checked on January 1, 2027. They cover GPT-6.3
  Astra, 6.2 Astra, 6.2 Sol, 6.1 Terra and 6 Luna. Older entries retain the
  existing bundled estimates.
- Each positive Codex counter interval is treated as one request. Above 272,000
  input tokens including cached input, the long rates apply to that whole
  interval. Some logs consolidate requests. The estimate ignores actual
  service tier, separate cache writes, tool calls, discounts and subscriptions.
- [Anthropic’s Standard pricing](https://platform.claude.com/docs/en/about-claude/pricing)
  and [cache durations](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)
  supply the Claude rates checked on January 1, 2027. The model version
  matters. For example, Sonnet 5.6 has different rates from Sonnet 4.6.
  Five-minute writes are assumed unless a duration split is present.
  Inconsistent splits have no price. Haiku 5.5 uses the long rates above
  100,000 input tokens, including cache writes and reads.
- **No rate** means the tokens have no matching price. **Partial**
  means only some have a price. CLI JSON preserves the known subtotal in
  `cost` and reports `unpriced_tokens` as well. The daily fixture report
  leaves its estimate empty when any record is unpriced.

For a fictional Astra example, run
`python daily_summary.py --date 2026-12-31 --fixture-dir examples/standard`.
The timestamp is noon Eastern. Select the matching local date in other time
zones. The example has 9,050 tokens and a Standard API estimate of USD 0.0444.

For a fictional Opus 5.6 request with both cache durations, run
`python daily_summary.py --date 2026-12-31 --fixture-dir examples/durations`.
The example counts 790 tokens. The Standard estimate is USD 0.00563.

## Try a daily summary offline

From the checkout, run this command with Python 3.11+ to try the [fictional fixtures](examples/daily). It needs only the standard library. It prints one JSON report and exits without starting the tray, checking accounts, using the network, or reading the widget's caches.

```powershell
py -3 -B .\daily_summary.py --date 2026-12-31 --fixture-dir .\examples\daily
```

The example counts **6,500 tokens** across one Claude message and one Codex session. The **estimated API value** is **$0.01195** using the widget's bundled rates. `actual_billed_usd` is always `null` because usage alone cannot establish a charge. If a model has no matching rate, `estimated_api_value_usd` is also `null`. Check `unpriced_usage_records` for the count. The report omits paths, identifiers, model names, prompts and raw events.

Both arguments are required. Use a dedicated local folder containing **only sanitized fixtures**. The command reads UTF-8 `.jsonl` files directly in that folder, skips subfolders and rejects links, profile log directories and paths containing `..`. A missing or empty directory returns exit code 2. A valid file with no activity on the selected date yields zero counts.

- Use ISO timestamps. Offsets convert to the computer's local calendar day. Timestamps without offsets use local wall time.
- Follow [the Claude example](examples/daily/claude.jsonl) for assistant messages. The first valid occurrence of each message ID wins across files in filename order. Input includes cache reads and writes.
- Follow [the Codex example](examples/daily/codex.jsonl) for one chronological session per file. Include the model context and any preceding counter snapshot, even from the previous day. The first snapshot counts from zero. Later snapshots count increases or restart from a reset value. Cached input and reasoning output already belong to their respective totals.
- Supply nonnegative integer input and output counts. `invalid_rows_in_files` counts malformed rows and invalid usage entries across the supplied files. Only valid usage contributes to the selected day.

## Install

Use Python 3.11+ on Windows.

```powershell
git clone https://github.com/LLRHook/usage-widget.git
cd usage-widget
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe .\tray.py --install-startup
```

The installer writes a current-user `Run` registry entry named `AI Usage Tray` and launches the tray immediately. It also removes legacy Startup-folder shortcuts from older builds.

## Run Manually

```powershell
.\.venv\Scripts\pythonw.exe .\tray.py
```

Right-click any tray icon for `Refresh now`, `Open dashboard`, or `Quit`.

## Uninstall

```powershell
.\.venv\Scripts\python.exe .\tray.py --uninstall-startup
```

To remove the old Windows widget package from previous builds, run:

```powershell
Get-AppxPackage -Name AIUsageWidget | Remove-AppxPackage
```

## Local summary cache

The tray, dashboard and CLI share `%TEMP%\ai-usage\summaries.sqlite3` on
Windows. Other platforms use `~/.cache/ai-usage/summaries.sqlite3`. The first
run reads the logs. Later polls save only summaries for changed files and
remove summaries for missing files. Idle polls write nothing. Cache loading
can take slightly longer than reading a single JSON document.

The dashboard reads one log line at a time. An unfinished line stays at the
read offset until a later append completes it. This version rebuilds the old
summary format once. Codex stores the latest reading for each window and one
peak per reset time. A weekly reading can arrive separately from a shorter
window. Only readings with the same reset time can raise each other's peak.
Without a reset time the latest reading stands on its own.

A limits-only event leaves cumulative usage intact. If a sample omits input
or output, the collector accepts it only if the supplied total shows the
missing count was zero. A malformed sample cannot reset the next delta.

The dashboard coalesces extra refresh requests into one follow-up. Only Tk's
main thread schedules and renders updates. A slow scan can have one recovery
scan without access to the writable summary database. Closing the dashboard
cancels its timers and discards any late result.

Summaries include local paths, timestamps, identifiers, usage counts, model
and tool names. They omit prompt and response bodies. Treat the file as private.
After quitting the app you can delete the summary database. The original logs
are the source of truth. New rates, time zones and log roots invalidate the
previous summaries. A busy database does not prevent an in-memory report.

For `widget.py`, use `--no-cache` to skip summary storage or `--cache-path`
to choose a file. Use a dedicated `.sqlite3` file for incremental writes.
Other extensions keep the legacy JSON behavior and rewrite the whole file
when a log changes. Existing JSON files are left in place when switching
to the new default. The separate rate-limit cache is unaffected.

## Data Sources

- Claude data is read from `%USERPROFILE%\.claude\projects`.
- Codex data is read from `%USERPROFILE%\.codex\sessions`.
- Claude plan percentages come from `probe_claude.py`, which uses Claude Code's local OAuth credentials and caches rate-limit headers in `%TEMP%\claude_ratelimits.json`.
- Codex percentages and API-value estimates come from local Codex `token_count` payloads. Cost estimates use OpenAI list prices for the detected model and treat cached input at the cached-input rate when available.

No telemetry is sent by this app except the optional Claude rate-limit probe to Anthropic when `probe_claude.py` refreshes its cache. Cost figures are local estimates for comparison, not billing statements.
