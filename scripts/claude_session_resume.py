#!/usr/bin/env python3
"""Find and relaunch Claude Code sessions after a wait window."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path


SCRIPT_PATH = Path(__file__).resolve()
SKILL_ROOT = SCRIPT_PATH.parent.parent
DEFAULT_CLAUDE_HOME = Path.home() / ".claude"
LOG_PATH = SKILL_ROOT / "last-launch.log"
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


@dataclass
class SessionRecord:
    session_id: str
    cwd: str | None = None
    last_prompt: str | None = None
    last_timestamp_ms: int = 0
    prompt_count: int = 0
    active: bool = False
    pid: int | None = None
    started_at_ms: int | None = None
    known: bool = True


def eprint(message: str) -> None:
    print(message, file=sys.stderr)


def log_line(message: str) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(f"[{timestamp}] {message}\n")


def get_local_timezone():
    return datetime.now().astimezone().tzinfo


def claude_home_from_args(cli_value: str | None) -> Path:
    if cli_value:
        return Path(cli_value).expanduser()
    env_value = os.environ.get("CLAUDE_HOME")
    if env_value:
        return Path(env_value).expanduser()
    return DEFAULT_CLAUDE_HOME


def load_history_sessions(claude_home: Path) -> dict[str, SessionRecord]:
    sessions: dict[str, SessionRecord] = {}
    history_path = claude_home / "history.jsonl"
    if not history_path.exists():
        return sessions

    with history_path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue

            session_id = payload.get("sessionId")
            if not session_id:
                continue

            record = sessions.setdefault(session_id, SessionRecord(session_id=session_id))
            record.prompt_count += 1

            project = payload.get("project")
            if project and not record.cwd:
                record.cwd = project

            timestamp_ms = payload.get("timestamp")
            if isinstance(timestamp_ms, int) and timestamp_ms >= record.last_timestamp_ms:
                record.last_timestamp_ms = timestamp_ms
                if project:
                    record.cwd = project
                display = payload.get("display")
                if isinstance(display, str) and display.strip():
                    record.last_prompt = display.strip()

    return sessions


def load_active_sessions(claude_home: Path, sessions: dict[str, SessionRecord]) -> None:
    sessions_dir = claude_home / "sessions"
    if not sessions_dir.exists():
        return

    for session_file in sessions_dir.glob("*.json"):
        try:
            payload = json.loads(session_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue

        session_id = payload.get("sessionId")
        if not session_id:
            continue

        record = sessions.setdefault(session_id, SessionRecord(session_id=session_id))
        record.active = True

        cwd = payload.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            record.cwd = cwd

        pid = payload.get("pid")
        if isinstance(pid, int):
            record.pid = pid

        started_at_ms = payload.get("startedAt")
        if isinstance(started_at_ms, int):
            record.started_at_ms = started_at_ms


def load_sessions(claude_home: Path) -> dict[str, SessionRecord]:
    sessions = load_history_sessions(claude_home)
    load_active_sessions(claude_home, sessions)
    return sessions


def format_timestamp_ms(timestamp_ms: int | None) -> str:
    if not timestamp_ms:
        return "-"
    dt = datetime.fromtimestamp(timestamp_ms / 1000, tz=get_local_timezone())
    return dt.strftime("%Y-%m-%d %H:%M")


def truncate(text: str | None, width: int) -> str:
    if not text:
        return "-"
    text = re.sub(r"\s+", " ", text.strip())
    if len(text) <= width:
        return text
    if width <= 3:
        return text[:width]
    return text[: width - 3] + "..."


def session_search_haystack(record: SessionRecord) -> str:
    parts = [record.session_id, record.cwd or "", record.last_prompt or ""]
    return " ".join(parts).lower()


def sort_sessions(records: list[SessionRecord]) -> list[SessionRecord]:
    return sorted(
        records,
        key=lambda record: (
            record.last_timestamp_ms,
            record.started_at_ms or 0,
            record.session_id,
        ),
        reverse=True,
    )


def filter_sessions(records: list[SessionRecord], match: str | None) -> list[SessionRecord]:
    if not match:
        return records
    needle = match.lower()
    return [record for record in records if needle in session_search_haystack(record)]


def parse_duration(duration_text: str) -> timedelta:
    matches = re.findall(r"(\d+)\s*([smhd])", duration_text.lower())
    if not matches:
        raise ValueError(
            "relative waits must use units like 30m, 2h, 1h30m, or 1d"
        )

    normalized = "".join(f"{value}{unit}" for value, unit in matches)
    compact_input = re.sub(r"\s+", "", duration_text.lower())
    if normalized != compact_input:
        raise ValueError(
            "relative waits must only contain unit chunks like 30m or 1h30m"
        )

    total_seconds = 0
    unit_seconds = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    for value, unit in matches:
        total_seconds += int(value) * unit_seconds[unit]
    return timedelta(seconds=total_seconds)


def parse_absolute_time(raw_value: str) -> datetime:
    local_tz = get_local_timezone()
    text = raw_value.strip()

    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        parsed = None

    if parsed is not None:
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=local_tz)
        return parsed.astimezone(local_tz)

    now = datetime.now(tz=local_tz)
    for fmt in ("%H:%M", "%I:%M%p", "%I:%M %p"):
        try:
            parsed_time = datetime.strptime(text, fmt).time()
        except ValueError:
            continue
        candidate = now.replace(
            hour=parsed_time.hour,
            minute=parsed_time.minute,
            second=0,
            microsecond=0,
        )
        if candidate < now:
            candidate += timedelta(days=1)
        return candidate

    raise ValueError(
        'absolute times must look like "2026-04-18 23:30", "2026-04-18T23:30", or "23:30"'
    )


def determine_due_time(args: argparse.Namespace) -> datetime:
    if args.at and args.wait_in:
        raise ValueError("choose either --at or --in, not both")
    if not args.at and not args.wait_in:
        raise ValueError("one of --at or --in is required")

    now = datetime.now(tz=get_local_timezone())
    if args.wait_in:
        return now + parse_duration(args.wait_in)
    return parse_absolute_time(args.at)


def resolve_session(
    sessions: dict[str, SessionRecord], args: argparse.Namespace
) -> SessionRecord:
    selectors = [
        bool(getattr(args, "session_id", None)),
        bool(getattr(args, "match", None)),
        bool(getattr(args, "latest", False)),
    ]
    if sum(selectors) != 1:
        raise ValueError("choose exactly one of --session-id, --match, or --latest")

    if args.session_id:
        session_id = args.session_id.strip()
        if not UUID_RE.match(session_id):
            raise ValueError("session IDs must be UUIDs")
        if session_id in sessions:
            return sessions[session_id]
        return SessionRecord(session_id=session_id, cwd=args.cwd, known=False)

    records = sort_sessions(list(sessions.values()))
    if args.latest:
        if not records:
            raise ValueError("no Claude sessions were found in local history")
        return records[0]

    matches = filter_sessions(records, args.match)
    if not matches:
        raise ValueError(f'no sessions matched "{args.match}"')
    if len(matches) > 1:
        details = "\n".join(
            f"- {record.session_id} | {record.cwd or '-'} | {truncate(record.last_prompt, 70)}"
            for record in matches[:10]
        )
        raise ValueError(
            f'more than one session matched "{args.match}". Narrow it down first:\n{details}'
        )
    return matches[0]


def pick_cwd(record: SessionRecord, args: argparse.Namespace) -> Path:
    raw_cwd = args.cwd or record.cwd or os.getcwd()
    cwd = Path(raw_cwd).expanduser()
    if not cwd.exists():
        raise ValueError(f"working directory does not exist: {cwd}")
    return cwd


def powershell_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def launch_claude_terminal(
    session_id: str,
    cwd: Path,
    claude_command: str,
    fork: bool,
    continue_mode: bool,
) -> None:
    if continue_mode:
        args = [f"& {powershell_quote(claude_command)} -c"]
    else:
        args = [f"& {powershell_quote(claude_command)} --resume {powershell_quote(session_id)}"]
    if fork and not continue_mode:
        args.append("--fork-session")
    command = f"Set-Location -LiteralPath {powershell_quote(str(cwd))}; {' '.join(args)}"

    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        subprocess.Popen(
            ["powershell.exe", "-NoExit", "-Command", command],
            cwd=str(cwd),
            creationflags=creationflags,
        )
        return

    if continue_mode:
        shell_command = f"cd {shlex_quote(str(cwd))} && exec {shlex_quote(claude_command)} -c"
    else:
        shell_command = f"cd {shlex_quote(str(cwd))} && exec {shlex_quote(claude_command)} --resume {shlex_quote(session_id)}"
    if fork and not continue_mode:
        shell_command += " --fork-session"

    if sys.platform == "darwin" and shutil.which("osascript"):
        applescript = (
            'tell application "Terminal" to do script '
            + json.dumps(shell_command)
        )
        subprocess.Popen(["osascript", "-e", applescript])
        return

    for terminal in ("x-terminal-emulator", "gnome-terminal", "konsole"):
        if shutil.which(terminal):
            if terminal == "gnome-terminal":
                subprocess.Popen([terminal, "--", "bash", "-lc", shell_command], cwd=str(cwd))
            else:
                subprocess.Popen([terminal, "-e", "bash", "-lc", shell_command], cwd=str(cwd))
            return

    raise RuntimeError("could not find a terminal application to relaunch Claude")


def shlex_quote(value: str) -> str:
    if not value:
        return "''"
    if re.fullmatch(r"[A-Za-z0-9_./:-]+", value):
        return value
    return "'" + value.replace("'", "'\"'\"'") + "'"


def spawn_worker(command: list[str]) -> subprocess.Popen:
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        detached_process = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        new_process_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        kwargs["creationflags"] = detached_process | new_process_group
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(command, **kwargs)


def build_worker_command(
    args: argparse.Namespace,
    record: SessionRecord,
    due_time: datetime,
    cwd: Path,
    claude_command: str,
) -> list[str]:
    command = [
        sys.executable,
        str(SCRIPT_PATH),
        "worker",
        "--session-id",
        record.session_id,
        "--cwd",
        str(cwd),
        "--due-epoch",
        str(due_time.timestamp()),
        "--claude-command",
        claude_command,
    ]
    if args.fork:
        command.append("--fork")
    if args.continue_mode:
        command.append("--continue-mode")
    return command


def cmd_list(args: argparse.Namespace) -> int:
    sessions = load_sessions(claude_home_from_args(args.claude_home))
    records = filter_sessions(sort_sessions(list(sessions.values())), args.match)

    if not records:
        eprint("No Claude sessions matched the current filter.")
        return 1

    print(
        f"{'LAST SEEN':16} {'SESSION ID':36} {'STATE':6} {'PROJECT':40} LAST PROMPT"
    )
    for record in records[: args.limit]:
        status = "active" if record.active else "saved"
        print(
            f"{format_timestamp_ms(record.last_timestamp_ms):16} "
            f"{record.session_id} "
            f"{status:6} "
            f"{truncate(record.cwd, 40):40} "
            f"{truncate(record.last_prompt, 60)}"
        )
    return 0


def cmd_schedule(args: argparse.Namespace) -> int:
    claude_home = claude_home_from_args(args.claude_home)
    sessions = load_sessions(claude_home)
    due_time = determine_due_time(args)
    record = resolve_session(sessions, args)
    cwd = pick_cwd(record, args)
    if args.continue_mode and args.fork:
        raise ValueError("--continue cannot be combined with --fork")
    claude_command = args.claude_command or shutil.which("claude")
    if not claude_command:
        raise ValueError("could not find the Claude executable; pass --claude-command")

    worker_command = build_worker_command(args, record, due_time, cwd, claude_command)
    due_text = due_time.astimezone(get_local_timezone()).strftime("%Y-%m-%d %H:%M:%S %Z")

    print(f"Session ID: {record.session_id}")
    print(f"Known locally: {'yes' if record.known else 'no'}")
    print(f"Working dir: {cwd}")
    print(f"Wake-up time: {due_text}")
    if args.continue_mode:
        print("Mode: continue the most recent Claude session in this working directory")
        print("Note: this follows whatever session is latest in that cwd at launch time.")
    elif args.fork:
        print("Mode: fork session on resume")
    else:
        print("Mode: resume original session")
    print(f"Log file: {LOG_PATH}")

    if args.dry_run:
        print("Dry run: no worker launched.")
        return 0

    worker = spawn_worker(worker_command)
    print(f"Scheduled worker PID: {worker.pid}")
    log_line(
        f"scheduled session {record.session_id} for {due_text} in {cwd} (fork={args.fork})"
    )
    return 0


def cmd_worker(args: argparse.Namespace) -> int:
    due_epoch = float(args.due_epoch)
    now_epoch = time.time()
    delay = max(0.0, due_epoch - now_epoch)
    if delay > 0:
        log_line(
            f"worker waiting {delay:.1f}s for session {args.session_id} before relaunch"
        )
        time.sleep(delay)

    cwd = Path(args.cwd).expanduser()
    try:
        launch_claude_terminal(
            session_id=args.session_id,
            cwd=cwd,
            claude_command=args.claude_command,
            fork=args.fork,
            continue_mode=args.continue_mode,
        )
    except Exception as exc:  # pragma: no cover - best effort for detached process
        log_line(f"failed to relaunch session {args.session_id}: {exc}")
        raise

    log_line(f"relaunched session {args.session_id} from {cwd}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Find and relaunch Claude Code sessions after a wait window."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser("list", help="list recent Claude Code sessions")
    list_parser.add_argument("--claude-home", help="override the Claude config directory")
    list_parser.add_argument("--limit", type=int, default=10, help="number of sessions to show")
    list_parser.add_argument("--match", help="filter by session ID, cwd, or last prompt text")
    list_parser.set_defaults(func=cmd_list)

    schedule_parser = subparsers.add_parser(
        "schedule",
        help="spawn a background worker that resumes a Claude session at a later time",
    )
    schedule_parser.add_argument("--claude-home", help="override the Claude config directory")
    schedule_parser.add_argument("--session-id", help="exact Claude session UUID to reopen")
    schedule_parser.add_argument("--match", help="resolve one session by prompt text or cwd")
    schedule_parser.add_argument(
        "--latest",
        action="store_true",
        help="use the most recently active Claude session",
    )
    schedule_parser.add_argument("--cwd", help="working directory to use when launching Claude")
    schedule_parser.add_argument("--at", help='absolute local time, such as "2026-04-18 23:30"')
    schedule_parser.add_argument(
        "--in",
        dest="wait_in",
        help='relative wait such as "30m", "2h", or "1h30m"',
    )
    schedule_parser.add_argument(
        "--fork",
        action="store_true",
        help="fork the session instead of reopening the original thread",
    )
    schedule_parser.add_argument(
        "--continue",
        dest="continue_mode",
        action="store_true",
        help="run claude -c in the resolved working directory instead of --resume <session-id>",
    )
    schedule_parser.add_argument(
        "--claude-command",
        help="path or command name for the Claude executable",
    )
    schedule_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="resolve the target and print the plan without scheduling anything",
    )
    schedule_parser.set_defaults(func=cmd_schedule)

    worker_parser = subparsers.add_parser(
        "worker", help=argparse.SUPPRESS
    )
    worker_parser.add_argument("--session-id", required=True)
    worker_parser.add_argument("--cwd", required=True)
    worker_parser.add_argument("--due-epoch", required=True)
    worker_parser.add_argument("--claude-command", required=True)
    worker_parser.add_argument("--fork", action="store_true")
    worker_parser.add_argument("--continue-mode", action="store_true")
    worker_parser.set_defaults(func=cmd_worker)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except ValueError as exc:
        eprint(f"Error: {exc}")
        return 2
    except RuntimeError as exc:
        eprint(f"Error: {exc}")
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
