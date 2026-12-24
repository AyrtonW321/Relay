<div align="center">

<img src="docs/assets/banner.svg" alt="Relay" width="820">

# Keep working when one agent runs out

**Relay passes a task between Claude Code and Antigravity (`agy`) through [Orca](https://orca.dev), by hand or when a limit hits.**

[![CI](https://github.com/AyrtonW321/Relay/actions/workflows/ci.yml/badge.svg)](https://github.com/AyrtonW321/Relay/actions/workflows/ci.yml)
![Windows](https://img.shields.io/badge/platform-Windows-2dd4bf?style=flat-square)
![Python 3.12](https://img.shields.io/badge/python-3.12-2dd4bf?style=flat-square)

<table>
<tr>
<td align="center" width="25%"><h3>2 files</h3>per handoff: brief and reply</td>
<td align="center" width="25%"><h3>0</h3>Python packages to install</td>
<td align="center" width="25%"><h3>5%</h3>agy quota left before it hands over</td>
<td align="center" width="25%"><h3>Off</h3>by default, in every project</td>
</tr>
</table>

**[Install](#install) · [Commands](#commands) · [How it works](#how-it-works) · [Settings](#settings) · [Limits](#known-limits)**

</div>

---

<table>
<tr>
<th width="50%">Without it</th>
<th width="50%">With Relay</th>
</tr>
<tr>
<td valign="top">

Your limit hits halfway through a task. You open the other agent, explain the task again and paste in
what you can remember.

</td>
<td valign="top">

```text
> have agy review this
Started antigravity with 20261222-1712-review.md
```

</td>
</tr>
</table>

## Install

You need Windows, Python 3.12, git, [Orca](https://orca.dev), Claude Code and `agy`. In PowerShell:

```powershell
git clone https://github.com/AyrtonW321/Relay "$HOME\.agents\skills\relay"
```

```powershell
New-Item -ItemType Junction -Path "$HOME\.claude\skills\relay" -Target "$HOME\.agents\skills\relay"
```

```powershell
New-Item -ItemType Junction -Path "$HOME\.gemini\config\skills\relay" -Target "$HOME\.agents\skills\relay"
```

Keep that clone path, because the skill calls `relay.py` from there. Handing work over by hand now
works. Automatic switching also needs the hooks below.

<details>
<summary><strong>Hooks for automatic switching</strong></summary>

<br>

Back up both files first, and add these next to the hooks you already have. Replace `<you>` with your
user folder and `<python>` with the full path to `python.exe`, written with the slashes each file uses.

`~/.claude/settings.json`:

```json
{
  "hooks": {
    "StopFailure": [
      { "hooks": [{ "type": "command", "command": "<python>", "timeout": 90,
        "args": ["C:/Users/<you>/.agents/skills/relay/relay.py", "hook", "claude-limit"] }] }
    ],
    "UserPromptSubmit": [
      { "hooks": [{ "type": "command", "command": "<python>", "timeout": 15,
        "args": ["C:/Users/<you>/.agents/skills/relay/relay.py", "hook", "claude-prompt"] }] }
    ]
  }
}
```

`~/.gemini/config/hooks.json`:

```json
{
  "relay": {
    "PreInvocation": [
      { "type": "command", "timeout": 90,
        "command": "<python> C:\\Users\\<you>\\.agents\\skills\\relay\\relay.py hook agy" }
    ],
    "Stop": [
      { "type": "command", "timeout": 15,
        "command": "<python> C:\\Users\\<you>\\.agents\\skills\\relay\\relay.py hook agy" }
    ]
  }
}
```

</details>

## Commands

| Command                                 | What it does                                              |
| --------------------------------------- | --------------------------------------------------------- |
| `/relay <agent> [build\|review] <task>` | Writes a brief and starts that agent on it                |
| `/relay check`                          | Reads the reply and verifies it                           |
| `/relay handoff [what comes next]`      | Writes a handoff for a new chat of the same agent         |
| `/relay auto on`                        | Switches automatically at limits, in this project         |
| `/relay auto off`                       | Turns that off                                            |
| `/relay status`                         | Shows switch records, whether Claude is out and agy quota |

Plain sentences work too: "have agy review this", "what did agy do?", "take it back" and "check this
before I ship".

## How it works

```mermaid
flowchart LR
  A[Claude Code] -- brief.md --> B[Orca chat: agy]
  B -- brief.reply.md --> A
```

The same works from `agy` to Claude. Files live in `~/.relay/<project>/`, so every worktree of a
repository sees them.

In a project that is turned on:

- When a Claude turn fails on a limit, Relay opens an `agy` chat with a brief built from the transcript.
- When `agy` quota drops under the threshold, `agy` stops and Claude takes over.
- A task switches once, so the two agents can't bounce it back and forth.

The receiving agent is told not to commit or push.

When a chat gets too long, `/relay handoff` saves the goal, current state, failed attempts and next steps
to `~/.relay/<project>/handoffs/`, then gives you one line to paste into a new chat. Use it from Claude to
Claude or from `agy` to `agy`. The new chat gets that summary, not the full conversation.

## Settings

`~/.relay/config.json`:

| Key            | Default             | Meaning                                        |
| -------------- | ------------------- | ---------------------------------------------- |
| `projects`     | `[]`                | Folders with automatic switching on            |
| `claude_model` | `claude-sonnet-5-6` | Model for Claude chats that Relay starts       |
| `threshold`    | `0.05`              | Share of `agy` quota left before it hands over |

## Known limits

- Automatic switching has been tested with Claude chats inside Orca, using the "out of usage credits"
  error. The ordinary 5-hour limit and the Claude desktop app are untested.
- `claude -p` exits before the hook finishes, so it never switches.
- Starting a chat while Orca is closed is untested.
- You can name Codex as the receiver, but that path is untested.

## Development

```powershell
python -m unittest test_relay -v
```

<div align="center">

<sub>

[Issues](https://github.com/AyrtonW321/Relay/issues)

</sub>

</div>
