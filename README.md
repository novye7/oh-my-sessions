<img src="assets/logo.svg" alt="" width="64" height="64">

# oh-my-sessions

让编程 Agent 找回以前的对话。比如，你昨天在 Claude Code 里排查过一个导出问题，今天换到 Codex，只记得讨论过「缺了一页」。用这几个字就能搜到相关对话，再挑几轮接着读。

## 安装

需要 Python 3.7 或更高版本，只使用标准库。下面的命令适用于从 `~/.agents/skills/` 加载 Skill 的 Agent。

```sh
mkdir -p ~/.agents/skills
git clone https://github.com/novye7/oh-my-sessions.git ~/.agents/skills/oh-my-sessions
```

Claude Code 用户也可以直接克隆到 `~/.claude/skills/oh-my-sessions`。如果两边都想用，保留一份安装，再将它链接到另一个 Agent 的 Skill 目录即可。

## 找回一段对话

安装后，可以直接对 Agent 说：

> 在以前的 Claude Code 会话里搜一下「缺了一页」。先给我看命中的几句，我再选要接着读的那段。

也可以在终端运行同一套工具，先看会话 ID 前缀和命中片段：

```sh
cli="$HOME/.agents/skills/oh-my-sessions/scripts/grep-sessions.py"
python3 "$cli" grep "缺了一页" --tool claude --limit 3
```

复制选中的 ID，把下面的 `SESSION_ID` 换成它。先看提要，再只读第 3 到第 5 轮：

```sh
python3 "$cli" show SESSION_ID --outline
python3 "$cli" show SESSION_ID --range 3:5 --pure
```

只记得大概时间时，用 `list --limit 10` 浏览最近的会话。使用 Trellis 的项目也可以用 `task TASK_NAME` 从任务找回会话。

## 能读到什么

| 工具 | 本地记录 |
| --- | --- |
| Claude Code | `~/.claude/projects/` 中的会话 JSONL |
| Codex | `~/.codex/sessions/` 中未压缩的 JSONL。归档目录和 `.jsonl.zst` 暂未支持 |
| Command Code | `~/.commandcode/projects/` 中的会话 JSONL 和标题文件 |
| ZCode | `~/.zcode/cli/db/db.sqlite` 中的会话、消息和片段 |

脚本只读本地记录，将结果打印到终端，不发起网络请求。由 Agent 调用时，输出会进入当前对话，并可能随当前对话发给模型服务。标题、匹配片段和工作路径都可能含有私人信息；`--raw` 还会显示截短的工具输出。脚本不做凭据脱敏，分享前请检查实际输出。

[完整用法](SKILL.md) · [MIT 许可证](LICENSE)
