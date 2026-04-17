# Claude Session Resume

Schedule a future Claude Code relaunch after a rate-limit reset or any other wait window.

This skill helps an agent:

- find recent Claude Code sessions from local Claude history
- resolve a session by exact ID, search text, or "latest"
- schedule a detached relaunch at an absolute or relative time
- reopen either an exact session with `claude --resume` or the latest session in a directory with `claude -c`

## What It Includes

- `SKILL.md`: skill instructions and usage guidance
- `agents/openai.yaml`: UI metadata
- `scripts/claude_session_resume.py`: helper script for listing and scheduling sessions

## Requirements

- Python 3
- Claude Code installed and available as `claude`
- local Claude data in `~/.claude`

## Install

For Codex:

```powershell
Copy-Item -Recurse . "$HOME\\.codex\\skills\\claude-session-resume"
```

For Claude Code:

```powershell
Copy-Item -Recurse . "$HOME\\.claude\\skills\\claude-session-resume"
```

## Usage

List recent sessions:

```powershell
python scripts/claude_session_resume.py list --limit 10
```

Find a matching session:

```powershell
python scripts/claude_session_resume.py list --limit 10 --match "rate-limit"
```

Schedule an exact resume:

```powershell
python scripts/claude_session_resume.py schedule --session-id e060c368-65ac-420b-a1ce-9ed640280bba --at "2026-04-18 04:01"
```

Schedule a relative wake-up:

```powershell
python scripts/claude_session_resume.py schedule --latest --in 90m
```

Schedule a directory-based continue:

```powershell
python scripts/claude_session_resume.py schedule --latest --in 30m --continue
```

Preview without launching:

```powershell
python scripts/claude_session_resume.py schedule --latest --in 30m --dry-run
```

## Notes

- `--resume` is safest when you need one exact session.
- `--continue` follows the latest Claude session in the resolved working directory at launch time.
- launcher activity is written to `last-launch.log`, which is ignored by git.
