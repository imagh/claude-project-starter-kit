"""Run test commands for agents in as few tool calls as possible (CLAUDE.md §8).

Every tool call re-sends an agent's whole context, so starting a test run, watching its log and reading
its reports used to cost several calls per run, and a slow full suite cost dozens of polls. This runner
makes each of those one call, and prints only what the agent needs.

Commands (paths absolute or relative to the current directory):

- ``start <worktree> <tag> [--wait SECONDS] -- <command...>``: run the command detached in the worktree
  (it outlives the tool call), then ``wait`` for it. Give the Bash call a 600000 ms timeout.
- ``check <worktree> <tag> [extra args...]``: ``start`` for the full suite (``full_check`` in
  ``runner.json``, plus the extra args).
- ``wait <tag> [--seconds SECONDS]``: block until the run is done (default 540 s, under the Bash tool's
  10-minute cap), print its summary and exit with its code; 124 if it is still running.
- ``mutate <worktree> <tag> --file F --find TEXT --replace TEXT [--wait SECONDS] -- <command...>``:
  replace TEXT, which must occur exactly once in F, run the command detached, and always restore F. With
  JUnit results it prints KILLED (exit 0) with the failing assertion, SURVIVED (1), or NO TESTS RAN (3: a
  mutant that does not build is not evidence). Without them it prints SURVIVED (1) or FAILED (5) with the
  output's tail for the agent to judge. Exit 4 if F could not be restored byte for byte.
- ``run [--stamp] <worktree> <tag> -- <command...>``: the blocking core of the above (``check`` passes
  ``--stamp``). If ``hang_marker`` appears in
  the output, it kills the run and reruns it, up to ``attempts`` times.
- ``prepush``: the pre-push hook's full suite. It is skipped when the full suite already passed here on the
  pushed tree (a stamp in ``$AGENT_LOG_DIR/check-passed/<tree hash>``). An empty ``full_check`` fails.

The summary is the JUnit counts and each failing test with its first message line, read from the
``junit_globs`` files written during the run; without them, the exit code and the output's last lines.
A stamp is written only after an exit-0 ``check`` whose extra args are all in ``stampable_args``, for a
working tree (tracked and untracked, ignores respected) that did not change during the run. The hash
covers uncommitted files, so a check run before the commit split stamps the tree the commits end on.

Configuration: ``runner.json`` beside this file (``$AGENT_RUNNER_CONFIG`` overrides the path; SETUP.md
fills it). Logs go to ``$AGENT_LOG_DIR`` (default ``/tmp/agent-runs``). Python 3.9+ standard library.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import List, Optional, Tuple

DEFAULTS = {"full_check": [], "stampable_args": [], "junit_globs": [], "hang_marker": "", "attempts": 3}
DEFAULT_WAIT_SECONDS = 540.0
"""Under the Bash tool's 600-second cap, so one call never times out before it reports."""

MAX_FAILURES_LISTED = 15
MAX_MESSAGE_CHARS = 220
TAIL_LINES = 15
STILL_RUNNING = 124
_DETACHED = []
"""Detached workers started by this process, kept referenced so they are not reported as leaked."""


def config() -> dict:
    """`runner.json` (or `$AGENT_RUNNER_CONFIG`) over the defaults."""
    path = Path(os.environ.get("AGENT_RUNNER_CONFIG") or Path(__file__).resolve().parent / "runner.json")
    try:
        loaded = json.loads(path.read_text())
    except (OSError, ValueError):
        loaded = {}
    return dict(DEFAULTS, **loaded) if isinstance(loaded, dict) else dict(DEFAULTS)


def log_dir() -> Path:
    path = Path(os.environ.get("AGENT_LOG_DIR", "/tmp/agent-runs"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _seconds(name: str, default: str) -> float:
    return float(os.environ.get(name, default))


# ---------------------------------------------------------------------------------------------- run

def run_command(worktree: Path, tag: str, command: List[str], stamp_tree: bool = False) -> Tuple[int, str]:
    """Run the command with the hang retry. Returns the exit code and the summary (also printed)."""
    settings = config()
    started = time.time()
    tree_before = working_tree_hash(worktree) if stamp_tree else None
    code, logs = 1, []
    for attempt in range(1, int(settings["attempts"]) + 1):
        log = log_dir() / "{}-{}.log".format(tag, attempt)
        logs.append(log)
        print("=== {} attempt {} start {}".format(tag, attempt, time.strftime("%H:%M:%S")), flush=True)
        hung, code = _one_attempt(worktree, command, log, settings["hang_marker"])
        if not hung:
            print("=== {} attempt {} exit={} {}".format(tag, attempt, code, time.strftime("%H:%M:%S")), flush=True)
            break
        print("=== {} attempt {} HANG {}".format(tag, attempt, time.strftime("%H:%M:%S")), flush=True)
        time.sleep(_seconds("AGENT_HANG_PAUSE_SECONDS", "10"))
    else:
        print("=== {} gave up after {} hangs".format(tag, settings["attempts"]), flush=True)
        code = 1
    summary = summarise(worktree, started, settings["junit_globs"], code, logs[-1])
    print(summary, flush=True)
    if tree_before is not None and code == 0 and working_tree_hash(worktree) == tree_before:
        _stamp_dir().mkdir(parents=True, exist_ok=True)
        (_stamp_dir() / tree_before).write_text("tag={} at={}\n".format(tag, time.strftime("%Y-%m-%d %H:%M:%S")))
    return code, summary + "\nlogs: " + " ".join(str(p) for p in logs)


def _one_attempt(worktree: Path, command: List[str], log: Path, marker: str) -> Tuple[bool, int]:
    """Run once; at the hang marker, stop only this process. Returns (hung, exit code)."""
    with open(log, "wb") as out:
        process = subprocess.Popen(command, cwd=str(worktree), stdout=out, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL)
    needle, offset = marker.encode(), 0
    while True:
        finished = process.poll() is not None
        if needle:
            with open(log, "rb") as reader:
                reader.seek(max(0, offset - len(needle)))
                chunk = reader.read()
                offset = reader.tell()
            if needle in chunk:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                return True, 1
        if finished:
            return False, process.returncode
        time.sleep(_seconds("AGENT_POLL_SECONDS", "5"))


def summarise(worktree: Path, since: float, globs: List[str], code: int, log: Path) -> str:
    """JUnit counts and failures from result files written since `since`; else the exit code and tail."""
    if not globs:
        return "exit {}; last lines of the output:\n{}".format(code, _tail(log))
    files = sorted({p for pattern in globs for p in worktree.glob(pattern) if p.stat().st_mtime >= since})
    if not files:
        return ("no test results newer than this run (nothing ran, or the results were cached); last lines "
                "of the output:\n" + _tail(log))
    tests = failures = errors = skipped = 0
    failed = []
    for path in files:
        try:
            root = ElementTree.parse(str(path)).getroot()
        except ElementTree.ParseError:
            failed.append("UNREADABLE " + str(path))
            continue
        suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
        for suite in suites:
            tests += int(suite.get("tests", 0))
            failures += int(suite.get("failures", 0))
            errors += int(suite.get("errors", 0))
            skipped += int(suite.get("skipped", 0))
            for case in suite.iter("testcase"):
                problem = case.find("failure")
                if problem is None:
                    problem = case.find("error")
                if problem is not None:
                    lines = (problem.get("message") or problem.text or "").strip().splitlines()
                    first = lines[0][:MAX_MESSAGE_CHARS] if lines else ""
                    failed.append("FAILED {} > {}: {}".format(case.get("classname"), case.get("name"), first))
    out = ["tests {}, failed {}, errors {}, skipped {} (from {} result files)".format(
        tests, failures, errors, skipped, len(files))] + failed[:MAX_FAILURES_LISTED]
    if len(failed) > MAX_FAILURES_LISTED:
        out.append("... and {} more failures".format(len(failed) - MAX_FAILURES_LISTED))
    return "\n".join(out)


def _tail(log: Path) -> str:
    lines = [line for line in log.read_text(errors="replace").splitlines() if line.strip()]
    return "\n".join(lines[-TAIL_LINES:])


# ---------------------------------------------------------------------------------------------- stamp

def working_tree_hash(worktree: Path) -> Optional[str]:
    """The git tree of the working tree as it is (uncommitted and untracked files included, ignored ones
    not), built in a temporary index so the real index is untouched. Inherited GIT_DIR/GIT_WORK_TREE (a
    git hook in a linked worktree exports GIT_DIR) are dropped, so git looks only at `worktree`."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
        env["GIT_INDEX_FILE"] = str(Path(tmp) / "index")
        try:
            for git_args in (["read-tree", "HEAD"], ["add", "-A"]):
                subprocess.run(["git", "-C", str(worktree)] + git_args, env=env, check=True, capture_output=True)
            result = subprocess.run(["git", "-C", str(worktree), "write-tree"], env=env, check=True,
                                    capture_output=True, text=True)
        except (subprocess.CalledProcessError, OSError):
            return None
    return result.stdout.strip() or None


def _stamp_dir() -> Path:
    return log_dir() / "check-passed"


def prepush() -> int:
    """The pre-push full suite, skipped when this exact tree already passed it here."""
    full = config()["full_check"]
    if not full:
        print("tools/agent/runner.json has no full_check: set it to the full test command (SETUP.md)")
        return 1
    ref = os.environ.get("PRE_COMMIT_TO_REF") or "HEAD"
    tree = subprocess.run(["git", "rev-parse", ref + "^{tree}"], capture_output=True, text=True).stdout.strip()
    stamp = _stamp_dir() / tree if tree else None
    if stamp is not None and stamp.is_file():
        print("full suite already passed for tree {} ({}); skipped".format(tree[:12], stamp.read_text().strip()))
        return 0
    return subprocess.call(full)


# ---------------------------------------------------------------------------------------------- jobs

def _done_file(tag: str) -> Path:
    return log_dir() / "{}.done".format(tag)


def _out_file(tag: str) -> Path:
    return log_dir() / "{}.out".format(tag)


def _write_done(tag: str, code: int, text: str) -> None:
    partial = log_dir() / "{}.done.part".format(tag)
    partial.write_text("exit={}\n{}\n".format(code, text))
    partial.replace(_done_file(tag))


def _start_detached(tag: str, worker_args: List[str]) -> None:
    for stale in (_done_file(tag), _out_file(tag)):
        if stale.exists():
            stale.unlink()
    with open(_out_file(tag), "wb") as out:
        _DETACHED.append(subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve())] + worker_args,
                                          stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                          start_new_session=True, close_fds=True))
    print("started {} (output: {})".format(tag, _out_file(tag)), flush=True)


def wait(tag: str, seconds: float) -> int:
    """Block until the job tagged `tag` is done, print its result, and return its exit code."""
    done, out = _done_file(tag), _out_file(tag)
    if not done.exists() and not out.exists():
        print("no run tagged {} in {}".format(tag, log_dir()))
        return 2
    deadline = time.time() + seconds
    while not done.exists():
        if time.time() >= deadline:
            last = [line for line in out.read_text(errors="replace").splitlines() if line.startswith("=== ")]
            print("{} still running ({}). Call `python3 -I tools/agent/runner.py wait {}` again.".format(
                tag, last[-1] if last else "no attempt started yet", tag))
            return STILL_RUNNING
        time.sleep(min(2.0, max(0.05, deadline - time.time())))
    text = done.read_text()
    print(text, end="")
    first = text.splitlines()[0] if text else ""
    return int(first[5:]) if first.startswith("exit=") and first[5:].lstrip("-").isdigit() else 1


# ---------------------------------------------------------------------------------------------- mutate

def _mutation_target(worktree: Path, file: str, find: str) -> Tuple[Optional[Path], str]:
    target = (worktree / file).resolve()
    if worktree.resolve() not in target.parents:
        return None, "--file must be inside the worktree"
    if not target.is_file():
        return None, "no such file: {}".format(file)
    count = target.read_text(encoding="utf-8").count(find)
    if count != 1:
        return None, "--find occurs {} times in {}; make --find unique (add surrounding text)".format(count, file)
    return target, ""


def mutate_worker(spec_path: Path) -> int:
    """The detached half of `mutate`: apply, run, always restore, and report the verdict."""
    spec = json.loads(spec_path.read_text())
    worktree, tag, target = Path(spec["worktree"]), spec["tag"], Path(spec["file"])
    original = target.read_bytes()
    try:
        target.write_bytes(original.decode("utf-8").replace(spec["find"], spec["replace"], 1).encode("utf-8"))
        code, summary = run_command(worktree, tag, spec["command"])
    finally:
        target.write_bytes(original)
    junit = bool(config()["junit_globs"])
    if target.read_bytes() != original:
        verdict, result = "RESTORE FAILED: {} differs from before the mutation".format(target), 4
    elif code == 0:
        verdict, result = ("SURVIVED", 1) if not summary.startswith("no test results") else ("NO TESTS RAN", 3)
    elif not junit:
        verdict, result = "FAILED (exit {}): killed if the tail shows a failing test, not evidence if it shows " \
                          "a build error".format(code), 5
    elif any(line.startswith("FAILED ") for line in summary.splitlines()):
        verdict, result = "KILLED", 0
    else:
        verdict, result = "NO TESTS RAN (build failure or nothing ran): not evidence", 3
    text = "{} {}: '{}' -> '{}' in {}\n{}".format(verdict, tag, spec["find"], spec["replace"], target.name, summary)
    print(text, flush=True)
    _write_done(tag, result, text)
    return result


# ---------------------------------------------------------------------------------------------- cli

def _take_option(args: List[str], name: str, default=None):
    if name in args:
        index = args.index(name)
        if index + 1 >= len(args):
            raise ValueError("{} needs a value".format(name))
        value = args[index + 1]
        del args[index:index + 2]
        return value
    return default


def _split_command(rest: List[str]) -> Tuple[List[str], List[str]]:
    if "--" not in rest:
        raise ValueError("put the command after --")
    index = rest.index("--")
    return rest[:index], rest[index + 1:]


def main(argv: List[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    name, rest = argv[0], list(argv[1:])
    try:
        if name == "run" and len(rest) >= 2:
            head, command = _split_command(rest)
            stamp = "--stamp" in head
            head = [h for h in head if h != "--stamp"]
            if len(head) != 2 or not command:
                raise ValueError("run <worktree> <tag> -- <command...>")
            code, summary = run_command(Path(head[0]), head[1], command, stamp_tree=stamp)
            _write_done(head[1], code, summary)
            return code
        if name == "start" and len(rest) >= 2:
            head, command = _split_command(rest)
            seconds = float(_take_option(head, "--wait", DEFAULT_WAIT_SECONDS))
            if len(head) != 2 or not command:
                raise ValueError("start <worktree> <tag> [--wait S] -- <command...>")
            _start_detached(head[1], ["run", str(Path(head[0]).resolve()), head[1], "--"] + command)
            return wait(head[1], seconds)
        if name == "check" and len(rest) >= 2:
            seconds = float(_take_option(rest, "--wait", DEFAULT_WAIT_SECONDS))
            settings = config()
            if not settings["full_check"]:
                raise ValueError("tools/agent/runner.json has no full_check (SETUP.md)")
            extra, tag = rest[2:], rest[1]
            stamp = ["--stamp"] if all(a in settings["stampable_args"] for a in extra) else []
            _start_detached(tag, ["run"] + stamp + [str(Path(rest[0]).resolve()), tag, "--"]
                            + settings["full_check"] + extra)
            return wait(tag, seconds)
        if name == "wait" and rest:
            seconds = float(_take_option(rest, "--seconds", DEFAULT_WAIT_SECONDS))
            return wait(rest[0], seconds)
        if name == "mutate" and len(rest) >= 2:
            head, command = _split_command(rest)
            worktree, tag, options = Path(head[0]).resolve(), head[1], head[2:]
            file, find = _take_option(options, "--file"), _take_option(options, "--find")
            replace = _take_option(options, "--replace")
            seconds = float(_take_option(options, "--wait", DEFAULT_WAIT_SECONDS))
            if None in (file, find, replace) or not command:
                raise ValueError("mutate needs --file, --find, --replace and a command after --")
            target, problem = _mutation_target(worktree, file, find)
            if target is None:
                raise ValueError(problem)
            spec = log_dir() / "{}.mutation.json".format(tag)
            spec.write_text(json.dumps({"worktree": str(worktree), "tag": tag, "file": str(target),
                                        "find": find, "replace": replace, "command": command}))
            _start_detached(tag, ["_mutate", str(spec)])
            return wait(tag, seconds)
        if name == "_mutate" and len(rest) == 1:
            return mutate_worker(Path(rest[0]))
        if name == "prepush":
            return prepush()
    except ValueError as problem:
        print(problem)
        return 2
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
