#!/usr/bin/env python3
"""Run the Claude CLI for the GitLab reviewer with only one project's files in sight.

Set it as ``providers.claude_cli.cliPath``. The project is the one of the
``gitlab_review`` channel whose ``repoDir`` is the current folder. Inside the
sandbox (bubblewrap) the home directory holds just that project: its clone and
archive read-only, its Claude sessions, attachments and reports writable.

The MCP servers of ``~/.claude.json`` run outside, one set per run, and are
reached through sockets, so their tokens are never readable from inside. They
can write only to the project's attachments and get ``GITLAB_ONLY_PROJECT``.
The clone is fetched before the run: inside there are no git credentials.

``claude_sandbox.py --exec CMD...`` runs another command the same way, to check
what it can see. The network is shared with the host.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HOME = Path.home()
CONFIG = Path(os.environ.get("NANOBOT_HOME", HOME / ".nanobot-reviewer")) / "config.json"
ETC = (
    "alternatives", "ca-certificates", "gitconfig", "group", "hosts", "ld.so.cache", "localtime",
    "nsswitch.conf", "passwd", "resolv.conf", "ssl",
)
FETCH_TIMEOUT_S = 180
SOCKET_WAIT_S = 10


def bind(kind: str, path: Path, target: Path | None = None) -> list[str]:
    return [kind, str(path.resolve()), str(target or path)] if path.exists() else []


def main() -> int:
    cwd = Path.cwd()
    channel: dict[str, Any] = json.loads(CONFIG.read_text(encoding="utf-8"))["channels"]["gitlab_review"]
    project = next(
        (item for item in channel["projects"] if Path(item["repoDir"]).expanduser().resolve() == cwd.resolve()), None
    )
    if project is None:
        print(f"claude-sandbox: {cwd} is not the clone of a configured project", file=sys.stderr)
        return 2
    name = str(project["name"])
    sessions = HOME / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
    state = HOME / ".claude-sandbox" / name
    writable = [sessions]
    for key in ("attachmentsDir", "reportsDir"):
        if channel.get(key):
            writable.append(Path(channel[key]).expanduser() / name)
    for folder in (state, *writable):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)

    try:
        subprocess.run(
            ["git", "fetch", "--quiet", "--prune", "origin"],
            cwd=cwd, timeout=FETCH_TIMEOUT_S, check=True, stdin=subprocess.DEVNULL,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"claude-sandbox: fetch failed, working with the clone as it is: {type(exc).__name__}", file=sys.stderr)

    run = Path(tempfile.mkdtemp(prefix=f"claude-{name}-"))
    servers: list[subprocess.Popen[bytes]] = []
    try:
        mcp = start_servers(run, servers, str(project["path"]), writable[1:])
        args = ["bwrap", "--die-with-parent", "--unshare-pid", "--unshare-ipc", "--unshare-uts"]
        args += ["--ro-bind", "/usr", "/usr"]
        for link in ("bin", "lib", "lib64", "sbin"):
            args += ["--symlink", f"usr/{link}", f"/{link}"]
        for item in ETC:
            args += bind("--ro-bind", Path("/etc") / item)
        args += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(HOME)]
        args += bind("--ro-bind", HOME / ".npm-global")
        args += ["--bind", str(state), str(HOME / ".claude")]
        args += bind("--ro-bind", HOME / ".claude/settings.json")
        skill = project.get("skill") or "review-gitlab-mrs"
        args += bind("--ro-bind", HOME / f".claude/commands/{skill}.md")
        args += bind("--ro-bind", cwd)
        args += bind("--ro-bind", CONFIG.parent / "gitlab_review/archive" / name)
        for folder in writable:
            args += bind("--bind", folder)
        lessons = project.get("lessonsDir")
        if lessons and not Path(lessons).expanduser().is_relative_to(sessions):
            args += bind("--ro-bind", Path(lessons).expanduser())
        args += ["--ro-bind", str(run / "sockets"), "/run/mcp", "--chdir", str(cwd), "--setenv", "GIT_OPTIONAL_LOCKS", "0", "--"]
        if sys.argv[1:2] == ["--exec"]:
            command = sys.argv[2:]
        else:
            command = [
                str(HOME / ".npm-global/bin/claude"), *sys.argv[1:],
                "--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": mcp}),
            ]
        return subprocess.run([*args, *command], check=False).returncode
    finally:
        for server in servers:
            server.terminate()
        shutil.rmtree(run, ignore_errors=True)


def start_servers(
    run: Path, started: list[subprocess.Popen[bytes]], gitlab_project: str, writable: list[Path]
) -> dict[str, Any]:
    """Start a listener per MCP server; return how to reach them from inside."""
    sockets = run / "sockets"
    sockets.mkdir(mode=0o700)
    known: dict[str, Any] = json.loads((HOME / ".claude.json").read_text(encoding="utf-8")).get("mcpServers") or {}
    inside: dict[str, Any] = {}
    for name, server in known.items():
        if server.get("type", "stdio") != "stdio":
            continue
        args = ["bwrap", "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev", "--tmpfs", "/tmp"]
        for folder in writable:
            args += bind("--bind", folder)
        for key, value in {**(server.get("env") or {}), "GITLAB_ONLY_PROJECT": gitlab_project}.items():
            args += ["--setenv", key, str(value)]
        launcher, socket = run / f"{name}.sh", sockets / f"{name}.sock"
        launcher.write_text(
            f"#!/bin/sh\nexec {shlex.join([*args, '--', server['command'], *(server.get('args') or [])])}\n",
            encoding="utf-8",
        )
        launcher.chmod(0o700)
        started.append(subprocess.Popen(
            ["socat", f"UNIX-LISTEN:{socket},fork,mode=600", f"EXEC:{launcher}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ))
        inside[name] = {"type": "stdio", "command": "socat", "args": ["-", f"UNIX-CONNECT:/run/mcp/{name}.sock"]}
    deadline = time.monotonic() + SOCKET_WAIT_S
    while any(not (sockets / f"{name}.sock").exists() for name in inside) and time.monotonic() < deadline:
        time.sleep(0.05)
    return inside


if __name__ == "__main__":
    sys.exit(main())
