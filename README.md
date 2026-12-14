# Session Vault

[中文使用指南](README.zh-CN.md) · [Recovery](docs/recovery.md) · [Privacy](SECURITY.md)

Keep the original files from your coding agents and search them after the apps
rotate their logs. Session Vault writes encrypted, deduplicated restic snapshots
on your machine. You can rebuild the search index from those snapshots or use
restic alone to recover a file years later.

Search results point to a snapshot, machine, session, file and line or record.
Input history and fragments rescued from a cache have separate labels. The CLI
and optional local MCP server use the same index. No model or API key is required.

## First backup

Use macOS or Linux with Python 3.11+, SQLite with FTS5 and the trigram tokenizer,
and restic 0.18.1 or later. Python 3.14 includes the Zstandard support used here.
Earlier Python versions install `zstandard` with the package.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
session-vault plan
session-vault init
session-vault capture --host laptop
session-vault check --full
session-vault snapshots
```

`plan` reports counts and bytes. `init` creates a repository under
`~/.local/state/session-vault/repo` and a password file at
`~/.config/session-vault/recovery.key`. **Keep a separate, protected copy of
that key before trusting any backup.** A disk failure can destroy both files.
Use `--state DIR --key FILE` before the command for a separate archive.

Keep the machine label stable. Run `capture` again to include new data. Previous
snapshots survive deletion of the source file. There is no automatic pruning.
Changes between captures can still be lost.

## Search and verify

```sh
session-vault index
session-vault coverage
session-vault search 'retry budget' --evidence transcript --limit 5
session-vault search '缓存' --since 2026-01-01 --project sample --oldest
session-vault context "$REF" --radius 3
```

Use a result's `ref` as `REF`. Page a long message with `--radius 0 --offset 2000`.
`--host`, `--app`, `--session`, `--model`, `--role`, `--since` and `--until`
filter results. Dates default to UTC and the upper bound is exclusive.
Project and model filters rely on metadata present in the source. One- and
two-character searches scan text. Longer phrases use SQLite FTS5.

`index` processes unseen snapshots. `index --rebuild` builds a fresh database
before replacing the contents of the old one. Allow extra disk space for the
new index, temporary files and SQLite transactions. `coverage` counts session
IDs with indexed messages. One message cannot establish a complete transcript.

| Source | Files preserved | Searchable evidence |
| --- | --- | --- |
| Codex | Active and archived rollouts, history, session list | User and assistant text, input history |
| Claude Code | Project logs, session lists, history | User and assistant text, input history |
| Pi, OMP, DSH | Session logs, DSH backups | Recognized text events |
| Antigravity, Gemini | Transcripts, conversation files, chat logs | Supported transcript events |
| OpenCode, Kilo | SQLite copies with `--databases` | Text parts |
| Uniflo | Supported macOS cache files with `--rescue` | Claude cache fragments, including v2 compressed blocks |

Use `plan --attachments --databases --rescue` to preview optional inputs.
`--attachments` also includes selected tool results, paste caches and file
history. `--databases` uses SQLite's online backup API. `--rescue` includes the
databases and an existing Uniflo cache. The source allowlist lives in
[sources.py](session_vault/sources.py). Tool calls and binary attachments remain
in the archived files. Text search omits tool output and reasoning blocks.

## More machines

For a trusted SSH alias with a verified host key, install rsync on both ends.
The local collector pulls a private plaintext mirror and backs it up locally.
Your recovery key stays on the collecting machine.

```sh
session-vault pull workstation --host desktop \
  --root .codex/sessions --root .codex/archived_sessions
session-vault index
```

Run `session-vault pull --help` for supported roots. The local mirror retains
files removed upstream. A peer name is bound to one SSH alias.

## Cloud copy

Create a dedicated rclone remote and an empty private prefix. Use your own
credentials and a backend that reports SHA-256 or MD5 checksums. Keep its
configuration file private. The example assumes the remote is named `cloud`.

```sh
chmod 600 "$HOME/.config/rclone/rclone.conf"
session-vault publish cloud:agent-archive --config "$HOME/.config/rclone/rclone.conf"
session-vault probe cloud:agent-archive --config "$HOME/.config/rclone/rclone.conf"
```

Publishing checks the repository identity, copies missing objects, verifies
checksums and publishes snapshot records last. It never asks rclone to delete
remote files. Use a single writer. Do not prune, rekey or modify the replica
in place. `probe` reads a sample per machine from the remote without the restic
cache and compares it to the local snapshot. Follow the
[recovery guide](docs/recovery.md) to practice a full restore.

## Unattended use

Adapt [the example config](examples/schedule.json) outside your checkout. A
local-only configuration can omit `remote`, `rclone_config` and `peers`.
Run the following once, then invoke it hourly from launchd, cron or a user timer
with absolute paths and access to the same SSH credentials.

```sh
session-vault run --config "$HOME/.config/session-vault/schedule.json"
session-vault status
```

Each run captures local logs, pulls configured peers, publishes and updates the
index. Database copies are due daily. Full local reads and remote samples are due
weekly. The process reports a nonzero exit status if a step fails. Other steps
can still succeed. `min_free_gib` checks space before a step starts. Monitor disk
growth, backups and scheduler exit codes independently.

## Connect an agent

Install `python -m pip install '.[mcp]'` and use the absolute path to the
installed executable in your trusted MCP client's configuration.

```json
{
  "mcpServers": {
    "session-vault": {
      "command": "/absolute/path/to/.venv/bin/session-vault",
      "args": ["mcp"]
    }
  }
}
```

The stdio server exposes `vault_search`, `vault_context` and `vault_coverage`.
It does not register itself with a client. A connected client can read sensitive
messages across projects and may forward results to an external model.

## Development

```sh
python -m pip install '.[mcp]' ruff
python -m unittest discover -s tests -v
ruff check session_vault tests
ruff format --check session_vault tests
```

Tests use synthetic logs and a local rclone backend. Integration tests require
restic and rclone. Use synthetic data in bug reports and contributions. MIT licensed.
