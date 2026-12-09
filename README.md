# usage_ledger for Hermes Agent

A [Hermes Agent](https://github.com/NousResearch/hermes-agent) plugin that writes one row per model call to a local SQLite file, so you can see where your tokens actually go.

Hermes already keeps running totals per session. Those can't tell you when the tokens were spent in a session that lives for days, which account in a credential pool served a call, or how much the background jobs cost (context compression, title generation, vision, the memory and skill review). This plugin records all of that at the source, for every kind of run: chats, cron jobs, helpers and one-shot runs. Auxiliary calls that stream their answer arrive without token counts, so they aren't recorded.

Each row holds the time, duration, profile, session, platform, model, provider, the pool account's label (for main calls; auxiliary calls leave it blank), input, output, cache read, cache write and reasoning tokens, the message count, the context length, the finish reason, the tools called and a short hash of the exact tool calls. Repeats of that hash in one session are a quick way to spot an agent stuck in a loop.

It is an observer. It never returns a value to Hermes, never raises, and gives up silently if the database is busy for more than two seconds, so a ledger fault can't affect a turn. It stores no prompts, replies or keys: the account column is the pool entry's label, never a credential. It needs no change to Hermes itself.

## Install

```bash
hermes plugins install tech-team-up/hermes-usage-ledger
hermes plugins enable usage_ledger
```

Restart the gateway (or start a new CLI session) so the plugin loads. The ledger appears at `$HERMES_HOME/state/usage-ledger.db` after the next model call. Set `HERMES_USAGE_LEDGER` to put it somewhere else.

Optional: set `HERMES_USAGE_TAG` in the environment of a job to label its rows (for example `HERMES_USAGE_TAG=nightly-report`), then group by `tag`.

## Reports

`usage_report.py` reads the ledger without changing it.

```bash
python3 usage_report.py                        # tokens per day, last 7 days
python3 usage_report.py --days 30 --by model   # or provider, account, platform, kind, aux_task, tag, profile
python3 usage_report.py --sessions 10          # the ten heaviest sessions
python3 usage_report.py --loops                # identical tool calls repeated 5+ times in one session
python3 usage_report.py --by account --json
```

`kind` is `main` for ordinary model calls, `background_review` for Hermes' memory and skill review, and `aux` for auxiliary calls, with the auxiliary job in `aux_task`.

Or query it yourself:

```bash
sqlite3 "$HERMES_HOME/state/usage-ledger.db" \
  "SELECT model, SUM(input+cache_read+cache_write) AS prompt, SUM(output) AS out FROM calls
   WHERE ts > strftime('%s','now','-1 day') GROUP BY model"
```

The file and its `-wal` and `-shm` companions are created with mode 0600. Each row takes about 400 bytes with its indexes, so an agent making 1,000 model calls a day adds roughly 150 MB a year. Delete old rows with `DELETE FROM calls WHERE ts < ...` and run `VACUUM` if you want to keep it small.

`input` counts only uncached prompt tokens. The full prompt is `input + cache_read + cache_write`.

## How the account is found

The hook payload doesn't say which pool credential served the call. The plugin looks at the calling agent object (found on the stack by the call's request ID) and asks the credential pool which entry holds the agent's current key, read-only. If it can't be found, the account is left blank and the row is still written.

That lookup needs the plugin to run inside Hermes, which is the default (`plugins.isolation: in_process`). If you run plugins in the separate plugin host (`plugins.isolation: host`), every other column is still recorded and the account column stays blank.

## Tests

```bash
python3 -m unittest -v
```

## Licence

MIT. See `LICENSE`.
