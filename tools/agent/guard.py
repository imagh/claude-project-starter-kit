"""A Claude Code PreToolUse hook that keeps sessions and agents within a usage budget (CLAUDE.md §8).

Every tool call re-sends the agent's whole context, so the habits that cost most are the ones that add
context or calls for nothing. It refuses these tool calls, and tells the agent what to do instead:

- **A whole read of a big text file** (over `max_whole_read_bytes`), by Read with no offset or limit, or
  by a `cat` whose output is neither piped nor redirected. Read the lines you need (find them with
  `grep -n`), or read `docs/learnings/DIGEST.md` instead of the learnings log. Files with an
  `exempt_suffixes` suffix (images, PDFs) are allowed.
- **A slow test command run directly** (any `runner_only` regex matching a command segment), in the
  foreground or the background: a background run is then watched by polling its log. Run it through
  `tools/agent/runner.py start`, which waits in one call and prints a short summary. A segment that
  invokes `runner.py` itself is allowed, though its arguments name the command.
- **Waiting with `sleep`** of `min_refused_sleep_seconds` or more in a foreground command. Use
  `runner.py wait`, or run the command with run_in_background.
- **Writing a check stamp by hand** (a `check-passed` path with a writing command): the pre-push hook
  skips the full suite for a stamped tree, so only `runner.py` may write one.

Configuration is `guard.json` beside this file (SETUP.md fills `runner_only` per project). Wiring:
`.claude/settings.json` runs `python3 -I "$CLAUDE_PROJECT_DIR/tools/agent/guard.py"` for Read and Bash.
The hook reads the tool call as JSON on stdin; exit code 2 blocks the call and shows stderr to the agent,
0 allows it. This is a usage guard, not a security control, so unreadable input or a broken config
**fails open**: a bug here must never block every tool call. Python 3.9+, standard library only.
"""
import json
import re
import shlex
import sys
from pathlib import Path
from typing import Optional

CONFIG_PATH = Path(__file__).resolve().parent / "guard.json"

DEFAULTS = {
    "max_whole_read_bytes": 48000,
    "exempt_suffixes": [".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf"],
    "runner_only": [],
    "min_refused_sleep_seconds": 5,
}

SEGMENT = re.compile(r"((?:[<>]&|&>|[^;&|\n])+)(&&|\|\||&|;|\||\n|$)")
"""One command segment (redirections such as `2>&1` included) and the operator that ends it."""

SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\n")
SLEEP = re.compile(r"(?:^|[\s;&|(])sleep\s+(\d+(?:\.\d+)?)([smhd]?)(?=$|[\s;&|)])")
SLEEP_UNIT_SECONDS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
STAMP_DIR_NAME = "check-passed"
STAMP_WRITER = re.compile(r"(?:^|[\s;&|(])(touch|cp|mv|tee|ln|mkdir|install|rsync|dd|echo|printf|python3?|perl)\b|>")
RUNNER_CALL = re.compile(r"(?:^|[\s/])runner\.py\s")

READ_MESSAGE = (
    "{name} is {kb} KB, too big to read whole (usage budget, CLAUDE.md §8). Find the lines you need with "
    "`grep -n`, then Read with offset/limit. For the learnings log, read docs/learnings/DIGEST.md instead."
)

RUNNER_MESSAGE = (
    "Run slow test commands through the runner, not directly (usage budget, CLAUDE.md §8): "
    "`python3 -I tools/agent/runner.py start <worktree> <tag> -- <command>` with the Bash timeout set to "
    "600000 (or `runner.py check <worktree> <tag>` for the full suite). It runs the command detached, "
    "waits up to 9 minutes in this one call and prints a short summary, so there is no log to watch. If it "
    "says still running, call `runner.py wait <tag>`. For a mutation, use `runner.py mutate`."
)

SLEEP_MESSAGE = (
    "Don't wait with sleep: every check after it re-sends your whole context. For a test run, call "
    "`python3 -I tools/agent/runner.py wait <tag>` (one call that blocks up to 9 minutes; Bash timeout "
    "600000). For anything else, run it with run_in_background and carry on: you are told when it ends."
)

STAMP_MESSAGE = (
    "Only tools/agent/runner.py writes check stamps (after a passing, unfiltered full suite on the exact "
    "tree). A hand-written stamp would let a push skip its tests."
)


def load_config(path: Path = CONFIG_PATH) -> dict:
    """`guard.json` over the defaults; the defaults alone if the file is missing or broken."""
    try:
        loaded = json.loads(path.read_text())
    except (OSError, ValueError):
        return dict(DEFAULTS)
    if not isinstance(loaded, dict):
        return dict(DEFAULTS)
    return dict(DEFAULTS, **loaded)


def decide(payload, config: dict) -> Optional[str]:
    """Why this tool call is refused, or None to allow it. Never raises on odd input."""
    if not isinstance(payload, dict) or not isinstance(payload.get("tool_input"), dict):
        return None
    tool_input = payload["tool_input"]
    if payload.get("tool_name") == "Read":
        return _whole_read_of_big_file(tool_input, config)
    if payload.get("tool_name") == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str):
            return None
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
        background = tool_input.get("run_in_background") is True
        return (
            _hand_written_stamp(command)
            or _direct_slow_command(command, config)
            or (None if background else _waiting_with_sleep(command, config))
            or _cat_of_big_file(command, cwd, config)
        )
    return None


def _whole_read_of_big_file(tool_input: dict, config: dict) -> Optional[str]:
    path = tool_input.get("file_path")
    if not isinstance(path, str) or "offset" in tool_input or "limit" in tool_input:
        return None
    return _too_big(Path(path), config)


def _too_big(file: Path, config: dict) -> Optional[str]:
    exempt = {suffix.lower() for suffix in config["exempt_suffixes"]}
    if file.suffix.lower() in exempt or not file.is_file():
        return None
    size = file.stat().st_size
    if size <= config["max_whole_read_bytes"]:
        return None
    return READ_MESSAGE.format(name=file.name, kb=size // 1000)


def _hand_written_stamp(command: str) -> Optional[str]:
    if STAMP_DIR_NAME in command and STAMP_WRITER.search(command):
        return STAMP_MESSAGE
    return None


def _direct_slow_command(command: str, config: dict) -> Optional[str]:
    patterns = config["runner_only"]
    if not patterns:
        return None
    for match in SEGMENT.finditer(command):
        segment = match.group(1)
        if RUNNER_CALL.search(segment):
            continue
        if any(re.search(pattern, segment) for pattern in patterns):
            return RUNNER_MESSAGE
    return None


def _waiting_with_sleep(command: str, config: dict) -> Optional[str]:
    for match in SLEEP.finditer(command):
        seconds = float(match.group(1)) * SLEEP_UNIT_SECONDS[match.group(2)]
        if seconds >= config["min_refused_sleep_seconds"]:
            return SLEEP_MESSAGE
    return None


def _cat_of_big_file(command: str, cwd: Optional[str], config: dict) -> Optional[str]:
    """A `cat` that prints a big file into the context. `cd` in the same command moves the base for
    relative paths; a pipe or a stdout redirection means the file is not printed whole."""
    base = Path(cwd) if cwd else Path.cwd()
    for segment in SEGMENT_SPLIT.split(command):
        try:
            words = shlex.split(segment)
        except ValueError:
            continue
        if len(words) == 2 and words[0] == "cd":
            base = base / Path(words[1]).expanduser()
            continue
        if not words or words[0] != "cat" or "|" in segment:
            continue
        if any(w.startswith(">") or w.startswith("1>") or w.startswith("<") for w in words[1:]):
            continue
        for word in words[1:]:
            if not word.startswith("-"):
                reason = _too_big(base / word, config)
                if reason:
                    return reason
    return None


def main(stdin=sys.stdin, stderr=sys.stderr, config: Optional[dict] = None) -> int:
    """Hook entry point: 2 (with the reason on stderr) blocks the call, 0 allows it."""
    try:
        payload = json.load(stdin)
    except ValueError:
        return 0
    reason = decide(payload, config if config is not None else load_config())
    if reason is None:
        return 0
    stderr.write(reason + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
