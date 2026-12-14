# Session Vault

[English](README.md) · [换机恢复](docs/recovery.md) · [隐私说明](SECURITY.md)

把不同电脑、不同编程助手留下的会话原文件存进加密快照。即使应用清空本地记录，你也可以搜索已归档的对话，定位原文件和行号，或直接用 restic 恢复。检索索引可以重建，备份过程无需调用模型。

## 第一次使用

准备 macOS 或 Linux、Python 3.11 及以上、支持 FTS5 和 trigram 的 SQLite，以及 restic 0.18.1 及以上。推荐 Python 3.14。先在项目目录运行以下命令。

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

`plan` 只统计文件数量和大小。`init` 创建加密仓库和恢复密钥。**请将 `~/.config/session-vault/recovery.key` 另存到可靠的独立位置。** 只有云盘副本而丢失密钥，无法解密。用同一个机器名重复采集即可保存增量，工具不会自动清理旧快照。

默认采集 Codex、Claude Code、Pi、OMP、DSH、Antigravity 和 Gemini 的部分标准目录。可以先用 `plan --attachments --databases --rescue` 查看额外范围，再为 `capture` 添加相应参数。

| 参数 | 额外内容 |
| --- | --- |
| `--attachments` | 支持的附件目录、粘贴缓存、工具结果和文件历史 |
| `--databases` | OpenCode、Kilo、Codex 和 Antigravity 的部分 SQLite 数据库 |
| `--rescue` | 上述数据库及 macOS 上已存在的 Uniflo 历史缓存 |

## 找回一段讨论

```sh
session-vault index
session-vault coverage
session-vault search '为什么要重试' --role user --limit 5
session-vault search '重试' --since 2026-01-01 --project sample --oldest
session-vault context "$REF" --radius 3
```

把命中的 `ref` 作为 `REF`，即可展开同一来源的前后三条消息。长消息可以用 `--radius 0 --offset 2000` 接着看。可以按 `--host`、`--app`、`--model` 和 `--session` 过滤。项目与模型取自日志中已有的元数据。日期默认按 UTC 解释，`--until` 不含指定时刻。

`transcript` 表示来自会话原文，`input-log` 表示输入历史，`cache-fragment` 表示缓存片段。`coverage` 能发现只有输入历史或缓存的会话编号。覆盖统计只计算成功解析的消息，不能证明会话已被删除或完整保留。工具调用和附件随原文件保存，文本检索只提取支持的用户输入与助手回复。

## 备份和恢复

可用 `pull` 从已配置的 SSH 主机拉取白名单内的目录。两端都需要 rsync。备份机保留本地明文镜像，恢复密钥留在备份机。

```sh
session-vault pull workstation --host desktop --root .codex/sessions
session-vault publish cloud:agent-archive --config "$HOME/.config/rclone/rclone.conf"
session-vault probe cloud:agent-archive --config "$HOME/.config/rclone/rclone.conf"
```

`cloud` 代表你自己配置的 rclone 远端。请使用空的私有目录和权限为 `0600` 的配置文件。发布时先核验数据和索引，最后上传快照记录。`probe` 每台机器抽取一个文件，从远端解密并与本地快照核对。完整步骤见[恢复指南](docs/recovery.md)。

把[调度示例](examples/schedule.json)放到个人配置目录，替换机器别名和路径。本机模式可去掉 `remote`、`rclone_config`、`peers`。使用 launchd 或 cron 每小时调用一次 `session-vault run --config "$HOME/.config/session-vault/schedule.json"`。数据库每天备份一次，每周全读本地仓库并抽查云端恢复。用 `session-vault status` 查看结果。磁盘余量检测只在各步骤开始时执行。

## 给模型使用

用 `python -m pip install '.[mcp]'` 安装可选依赖。将 `session-vault mcp` 作为本地 stdio 服务接入可信客户端，配置示例见[英文说明](README.md#connect-an-agent)。只读工具支持查询、展开上下文、统计覆盖范围。接入后客户端可以读取跨项目历史，返回的内容可能发送到模型服务商。

仓库在 `~/.local/state/session-vault/repo`，同级的 `search.sqlite` 和 `mirrors` 含明文。不要共享整个状态目录。换模型时可以重新建索引，换机器时请先确认[恢复密钥和云盘都能用](docs/recovery.md)。
