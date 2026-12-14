# Protect your archive

The restic repository holds encrypted file data and snapshot metadata. The
storage provider can observe object sizes, timing, repository structure and
access patterns. Additive uploads do not make the account tamper-proof. A
compromised account can delete the replica. Keep an independent trusted copy.

**Plaintext exists locally.** Source logs, SSH mirrors, the optional search
database, temporary restores, database copies, terminal output, local status and
error logs can contain private material. Use an encrypted disk, a private account
and a state directory with mode `0700`. Do not cloud-sync your entire state
directory. `publish` copies only the restic repository objects.

Allowlisted paths reduce accidental collection. They cannot scrub a secret
embedded in a conversation, tool result or attachment. Only collect sources you
are permitted to keep. Check the source list before enabling optional inputs.
Snapshots intentionally retain old content, including content removed upstream.
Use separate vaults when access, retention or ownership differs.

Treat the collector, SSH peers, tool binaries and configuration files as trusted.
Protect the password file and rclone config with mode `0600`. Back up the
password separately. A copy on the same disk is insufficient. Avoid running
maintenance commands on a repository during capture, indexing or publishing.

The optional MCP server only offers queries over the local text index. It
provides no project-level access control. Anyone with access to the endpoint
can read that index. Archived content may include malicious instructions.
Treat returned text as data and limit the clients allowed to read it.

Report bugs with synthetic reproductions. Never attach real transcripts,
snapshots, local paths, recovery keys or provider credentials to an issue.
