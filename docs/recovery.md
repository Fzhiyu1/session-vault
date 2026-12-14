# Recover an archive

You need the repository and its password file. For a cloud-only recovery you
also need an rclone remote with read access to the original folder. Keep copies
of those credentials separately. A provider login alone cannot decrypt the data.

## Restore a file locally

```sh
umask 077
session-vault snapshots
session-vault files "$SNAPSHOT" --contains 'rollout-'
session-vault restore "$SNAPSHOT" "$HOME/vault-restore" --include "$ARCHIVED_PATH"
```

Use an ID from `snapshots` and an exact absolute path from `files`. The
destination must be new and outside the vault. Omit `--include` to recover the
whole snapshot. Inspect the result in the new directory before moving anything
into an application's live data. A restored SQLite file is a consistent copy
from capture time. Keep newer live databases and WAL files separate.

## Recover from cloud storage

On a clean computer install restic and rclone. Reconnect to the same private
folder. If your OAuth access is application-specific, keep the original client
configuration available. Use a known snapshot ID from your last successful run.

```sh
umask 077
export RCLONE_CONFIG="$HOME/.config/rclone/rclone.conf"
export RESTIC_REPOSITORY="rclone:cloud:agent-archive"
export RESTIC_PASSWORD_FILE="$HOME/.config/session-vault/recovery.key"
restic --no-cache --no-lock snapshots
restic --no-cache --no-lock ls "$SNAPSHOT"
DEST="$(mktemp -d)"
restic --no-cache --no-lock restore "$SNAPSHOT" --target "$DEST" \
  --include "$ARCHIVED_PATH" --overwrite never --verify
```

Use `--no-lock` for these read-only operations against an additive replica.
Compare the restored content with an independently held checksum when possible.
Missing objects, unexpected repository IDs or checksum errors warrant investigation.
Keep the source untouched and check other copies before attempting repairs.

## Rebuild search on a new computer

Pause writers for a consistent inventory. Use an empty local directory and make
sure there is room for the repository, the index, a working copy and temporary
files. The commands below use a new state root and the default recovery key.

```sh
umask 077
NEW="$(mktemp -d)"
mkdir -p "$NEW/repo/locks"
rclone --config "$RCLONE_CONFIG" copy cloud:agent-archive "$NEW/repo" --immutable --checksum
rclone --config "$RCLONE_CONFIG" check cloud:agent-archive "$NEW/repo" --one-way
session-vault --state "$NEW" check --full
session-vault --state "$NEW" snapshots
session-vault --state "$NEW" index --rebuild
session-vault --state "$NEW" coverage
```

`NEW` is a scratch directory. Move a verified copy to permanent private storage
before relying on it. Empty directories can be absent from cloud storage. A
repository copy includes `config`, `keys`, `data`, `index` and `snapshots`.
The password file is separate. Never initialize a replacement key for an
existing repository.

## If a run fails

Check `session-vault status` for failed steps and the last successful publish.
A completed local capture can be published on the next run. A broken network
or peer does not invalidate other completed steps. The private
`last-restic-error.log` may contain paths. Keep it private. If interrupted while
copying SQLite files, inspect `database-copies` and move it aside after verifying
that no writer is active. Re-run the capture.

## 中文速查

先在新电脑上恢复独立保管的密钥和 rclone 授权，确认能看到原目录。上面第二组命令只读云盘，在新的临时目录里恢复指定文件。`SNAPSHOT` 取自快照列表，`ARCHIVED_PATH` 取自该快照的文件列表。需要恢复检索时，按第三组命令把仓库复制到本地并全量校验，再重建索引。临时目录随时可能被清理，验证后请把仓库移到长期保存的私有目录。
