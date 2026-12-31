# SQL Server warehouse — ingestion slice

## Schemas and grain

| Object | Grain and key | Purpose |
|---|---|---|
| mlb_admin.Migration | One migration filename | Applied checksum; never edit applied migrations |
| raw.GameFeed | (game_pk, payload_sha256) | Exact archived source file reference and first observed time |
| raw.GameLoad | One successful load attempt | Append-only audit of counts and disposition |
| baseball.Game | game_pk | Most recent canonical completed game, actual source game type, scores |
| baseball.Play | (game_pk, at_bat_index) | One allPlays entry, not necessarily an official plate appearance |
| baseball.Pitch | (game_pk, at_bat_index, event_index) | One isPitch=true source event |
| baseball.GameValidation | game_pk | Counts, final result and home win label (NULL for tie) |

All keys are explicit. Source play and pitch indexes are not official baseball
statistics. Pitch-level pitcher/batter identities are **not** inferred when
a substitution can occur mid-appearance; Play records store the source matchup
and the raw file retains substitution events. A future adapter should use
official boxscore data and validate pitcher/batter attribution.

## Design choices

- Keep exact payload bytes in content-addressed local files, outside Git;
  SQL Server carries relative paths, SHA-256 and first-observation metadata.
  Move the raw directory as a unit and back it up with the database.
- A file replay's observation timestamp is when replayed, not when the historical
  source was originally available. The manifests are the retrieval audit.
- Date and timestamp are distinct; all SQL datetime2 timestamps are UTC by
  contract. Official date is the MLB-reported game date, useful for doubleheaders.
- Keep NULL for missing measurements; legitimate zero remains zero.
- Pitch coordinates and tracking definitions vary by era. x0/y0/z0 are the
  raw source coordinates, not necessarily true Statcast release positions.
- Pitch event counts are source post-event counts. Automatic balls/strikes or
  other non-pitch events remain in raw JSON. Do not treat these as pitches.
- Score integrity: linescore is required; boxscore team batting runs and terminal
  play score are compared where provided. This is within-feed reconciliation,
  not independent-source verification. Official pitching outs and player stats
  will come from a dedicated boxscore fact loader.
- Strict validation rejects incomplete/unsupported final feeds, duplicate keys,
  score conflicts and bad numeric types; failures must be explored, not silently
  excluded from historical coverage. A narrow exception preserves a terminal,
  non-scoring incomplete game advisory in an officially completed-early game
  only when the prior completed play, terminal advisory, both team boxscores,
  and final linescore agree. The advisory remains incomplete with its source
  event type, and is not a completed plate appearance or evidence of the
  official final-announcement time. Other incomplete plays are rejected.
- One game is loaded inside one transaction. Session application lock
  serializes writers to the game. Exact current hash => no child rewrites;
  a later live observation of changed bytes atomically replaces game and
  child facts. Local replay cannot silently supersede differing current facts.
- This is a current-state operational warehouse. Future prediction features
  require a separately designed point-in-time feature mart that respects
  knowledge availability and source corrections. No claims about historical
  prediction eligibility or data completeness yet.

## Migration workflow

Run `mlb-engine init-db` against a dedicated empty database. Do not edit applied
migrations: append an incrementing filename like `002_boxscore.sql`. The runner
serializes upgrades and checks migration hashes (normalized line endings).
Transactions roll back a failed migration. SQL batch separators must be
standalone GO lines; GO repeat counts, sqlcmd directives and variables are
not supported.

SQL Server integration is opt-in because the normal CI tests must be runnable
without a SQL Server instance or an MLB network connection.
