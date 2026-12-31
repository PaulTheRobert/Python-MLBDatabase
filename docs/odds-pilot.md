# Historical moneyline source pilot (The Odds API)

The [historical endpoint](https://the-odds-api.com/historical-odds-data/)
returns archived snapshots, including bookmaker-specific quotes, at the
closest archive time no later than the requested time. Featured-market
history extends to June 2020 (five-minute snapshots since September 2022).
This is sampled observed market data, not guaranteed tick-level or executable
odds. Historical requests require a paid plan; one US-region h2h snapshot is
documented as 10 credits. See the current [API docs](https://the-odds-api.com/liveapi/guides/v4/)
and [terms](https://the-odds-api.com/terms-and-conditions.html).
Do not publish raw licensed snapshots or credentials in Git.

## Local sample

Set the provider key in your local PowerShell process. Never paste a real
key into a Git commit, chat message, logged URL, or shared terminal output.
The following command makes **one** paid historical request, with no automatic
retries, and will check that the output directory does not already exist
before calling the provider. The development-date sample is intentionally
not a held-out market backtest.

```powershell
$env:MLB_ODDS_API_KEY = Read-Host "The Odds API key"
.\.venv\Scripts\python.exe -m mlb_engine fetch-historical-odds --date 2024-07-01T16:00:00Z --output-dir data/odds/pilot-20240701
```

Use a new output directory for later requests. Quota headers are recorded
without the credential. The command requires no SQL Server connection.
It stores the exact response bytes and SHA-256; malformed snapshots are
archived with invalid status rather than used. The validated output
contains paired full-game h2h prices from a single bookmaker, provider
event ID, participant names, provider commencement and snapshot times,
and the bookmaker/optional market update times, plus rejection records.

Fixed pilot quality gates: snapshot at or before request, no older than
10 minutes, provider commencement strictly after both snapshot and
request, complete two-sided American prices, update timestamps no later
than snapshot and no older than 30 minutes. These conservative thresholds
are not fitted to performance. A book without eligible quotes is not
imputed. Coverage and market availability need assessment with real samples.

## Next acquisition tasks

1. Independently match provider events to MLB gamePk using explicit team ID
   aliases, home/away orientation and trustworthy start times; quarantine
   ambiguous doubleheaders, reschedules and unmatched games.
2. Verify every quote strictly precedes actual first pitch and the unified
   forecast cutoff. Provider commencement alone is not sufficient.
   Request slightly before the common forecast cutoff; never substitute
   a later closing quote for a missing earlier one.
3. Add resumable date/snapshot acquisition and SQL Server storage for raw
   snapshot metadata, source events, matches and paired quotes. Maintain
   distinct requested, returned, update and fetch timestamps.
4. Reconcile coverage on development dates before buying larger history.
   Keep closing observations distinct from forecast-time odds. Evaluate
   using no-vig same-book two-sided implied probabilities with documented
   pregame settlement/void rules; don't imply continuous executable prices.

This pilot intentionally has no event-to-MLB match yet; it does not feed
the evaluation model, calculate simulated returns, or claim market edge.
Historical provider coverage, source timestamp accuracy and licensed-use
constraints must be checked before relying on the data.
