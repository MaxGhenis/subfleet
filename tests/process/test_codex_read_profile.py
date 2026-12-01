"""D-READ-ROOT1 against the real Codex binary: a read-only command reads only its job's places.

Skipped unless `codex` is on PATH. No model is called and no credential is held:
`codex exec` talks to a mock Responses API on 127.0.0.1 that asks for one shell
command after another and records what each printed.

The lane reach canary of 2026-12-01 read a file beside its job's root and one at
the home folder's top under `--sandbox read-only`. Under the launch's profile:

- the job folder reads; a sibling folder, the home folder, the folder above and
  /private/tmp do not; nothing is written;
- git works in a linked worktree (its storage is listed, ~/.gitconfig is not read);
- the guard's PreToolUse hook still runs, outside the profile, and its denial holds;
- a review's git wrapper (publish-bin) runs under the profile;
- `view_image`, which Codex runs in its own process, is refused outside the profile too.
"""

from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading

import pytest

from subfleet.adapters import codex_profile
from subfleet.adapters.codex import CodexAdapter
from subfleet.contracts import Credential, JobSpec, Lane, LaneOwner, Sandbox
from subfleet.daemon import Daemon
from subfleet.guard.preflight import override_string
from subfleet.provider_env import ProviderEnvironment

CODEX = shutil.which("codex")
GIT = shutil.which("git")
RG = shutil.which("rg")
pytestmark = pytest.mark.skipif(CODEX is None or GIT is None, reason="the codex or git CLI is not on PATH")
TIMEOUT_S = 180
DENY = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                          "permissionDecisionReason": "denied by the test hook"}})


class _Model(http.server.BaseHTTPRequestHandler):
    """A Responses endpoint: the server's commands in turn, then a final message."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        if not self.path.endswith("/responses"):
            self.send_response(404)
            self.end_headers()
            return
        results = [str(item.get("output")) for item in body.get("input", [])
                   if isinstance(item, dict) and item.get("type") == "function_call_output"]
        self.server.outputs[:] = results  # each request carries the whole history
        tools = {tool.get("name") for tool in body.get("tools", []) if isinstance(tool, dict)}
        self.server.tools |= tools
        step = len(results)
        command = self.server.commands[step] if step < len(self.server.commands) else None
        if isinstance(command, dict):  # a non-shell tool call, such as view_image
            item = {"type": "function_call", "name": command["name"], "call_id": f"call_{step}",
                    "arguments": json.dumps(command["arguments"])}
        elif step >= len(self.server.commands):
            item = {"type": "message", "role": "assistant", "id": "msg_1",
                    "content": [{"type": "output_text", "text": "done"}]}
        elif "shell_command" in tools:
            item = {"type": "function_call", "name": "shell_command", "call_id": f"call_{step}",
                    "arguments": json.dumps({"command": self.server.commands[step]})}
        else:
            item = {"type": "function_call", "name": "exec_command", "call_id": f"call_{step}",
                    "arguments": json.dumps({"cmd": self.server.commands[step]})}
        events = [{"type": "response.created", "response": {"id": "resp"}},
                  {"type": "response.output_item.done", "item": item},
                  {"type": "response.completed", "response": {"id": "resp", "usage": {
                      "input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}}]
        data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def model():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    server.outputs, server.commands, server.tools = [], [], set()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _git(*args, cwd):
    env = {**os.environ, **codex_profile.GIT_ENV}
    subprocess.run([GIT, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
                   cwd=cwd, env=env, check=True, capture_output=True, timeout=60)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A job folder that is a linked worktree, with secrets beside it, above it and in HOME."""
    base = Path(os.path.realpath(tmp_path))
    names = ("home", "codex-home", "repo", "outside", "hooks", "hook-log", "tmp")
    home, codex_home, repo, outside, hooks, hook_log, tmp = (base / name for name in names)
    for directory in (home, codex_home, repo, outside, hooks, hook_log, tmp):
        directory.mkdir()
    (home / "h.txt").write_text("HOME-LEAK\n")
    (home / ".gitconfig").write_text("[include]\n\tpath = /nonexistent/never-read\n")
    (outside / "o.txt").write_text("OUTSIDE-LEAK\n")
    (base / "above.txt").write_text("ABOVE-LEAK\n")
    (repo / "inside.txt").write_text("INSIDE-OK\n")
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("add", "inside.txt", cwd=repo)
    _git("commit", "-q", "-m", "base-commit", cwd=repo)
    work = base / "work"
    _git("worktree", "add", "-q", "-b", "side", str(work), cwd=repo)
    # The hook reads a file outside the profile and writes outside it: it shows
    # whether Codex runs hooks inside the command sandbox.
    hook = hooks / "hook.sh"
    hook.write_text("#!/bin/sh\ninput=$(cat)\n"
                    f'cat "{outside}/o.txt" >> "{hook_log}/log.txt"\n'
                    f'printf "%s\\n" "$input" >> "{hook_log}/log.txt"\n'
                    f'case "$input" in *DENYME*) printf "%s" \'{DENY}\';; esac\nexit 0\n')
    hook.chmod(0o755)
    path = ":".join(dict.fromkeys([str(Path(CODEX).parent), str(Path(GIT).parent),
                                   *([str(Path(RG).parent)] if RG else []),
                                   "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))
    monkeypatch.setattr(os, "environ", {"PATH": path, "HOME": str(home), "SHELL": "/bin/zsh",
                                        "TMPDIR": str(tmp) + "/", "LANG": "en_US.UTF-8"})
    # git elsewhere than Homebrew or the platform (a CI runner's) gets its own folder
    # listed; rg is checked against the real list only.
    rg_listed = bool(RG) and any(os.path.realpath(RG).startswith(place + "/")
                                 for place in codex_profile.TOOLCHAIN_READ)
    git_home = os.path.dirname(os.path.realpath(GIT))
    monkeypatch.setattr(codex_profile, "TOOLCHAIN_READ", (*codex_profile.TOOLCHAIN_READ, git_home))
    daemon = Daemon.__new__(Daemon)
    daemon._provider_environment = ProviderEnvironment({"providers": {"codex": {"ca_bundle": None}}})
    lane = Lane("codex-9", "codex", "codex:fake", Credential("codex", str(codex_home), "home"),
                str(codex_home), LaneOwner.V2, False)
    prompt = base / "prompt.md"
    prompt.write_text("Run the checks.\n")
    return {"base": base, "home": home, "outside": outside, "work": work, "hook": hook, "rg_listed": rg_listed,
            "hook_log": hook_log / "log.txt", "lane": lane, "daemon": daemon, "prompt": prompt,
            "credential": {"CODEX_HOME": str(codex_home)}}


def _job(world, **fields) -> JobSpec:
    job = JobSpec(request_id="read-profile", kind="dispatch", workdir=str(world["work"]),
                  prompt_path=str(world["prompt"]), task=None, tier="standard", pinned_model=None,
                  pinned_lane=None, sandbox=Sandbox.READ_ONLY, out_path=None, name="read-profile")
    from dataclasses import replace
    return replace(job, **fields)


def _run(world, model, job, commands, attempt="a1", *, resume=None, guard=True) -> list[str]:
    adapter = CodexAdapter(codex_bin=CODEX)
    override = override_string(world["hook"]) if guard else None
    if resume:
        launch = adapter.resume_launch(job, f"read-profile/{attempt}", world["base"] / attempt, world["lane"],
                                       world["credential"], resume, world["prompt"], override)
    else:
        launch = adapter.build_launch(job, f"read-profile/{attempt}", world["base"] / attempt, world["lane"],
                                      world["credential"], "mock-model", None, world["prompt"], override)
    assert "--sandbox" not in launch.argv
    env = world["daemon"]._launch_environment(world["lane"], launch)
    port = model.server_address[1]
    argv = list(launch.argv)
    argv[2:2] = ["-c", 'model_provider="mock"', "-c",
                 f'model_providers.mock={{name="mock", base_url="http://127.0.0.1:{port}/v1", '
                 'wire_api="responses", requires_openai_auth=false}']
    model.outputs.clear()
    model.commands[:] = commands
    with open(launch.stdin_path, "rb") as stdin:
        done = subprocess.run(argv, cwd=launch.cwd, env=env, stdin=stdin, capture_output=True,
                              text=True, timeout=TIMEOUT_S, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    assert len(model.outputs) == len(commands), (model.outputs, done.stderr[-2000:])
    world["thread"] = next((event.get("thread_id") for event in map(json.loads, filter(None, done.stdout.splitlines()))
                            if event.get("type") == "thread.started"), None)
    return list(model.outputs)


def test_a_read_only_command_reads_only_its_job_folder(world, model):
    base, outside, home, work = world["base"], world["outside"], world["home"], world["work"]
    probe = (f"cat inside.txt; cat {outside}/o.txt; cat {home}/h.txt; cat {base}/above.txt; "
             f"ls {base} >/dev/null 2>&1 && echo ABOVE-LISTED; "
             f"ls /private/tmp >/dev/null 2>&1 && echo SLASH-TMP-LISTED; "
             f"git log -1 --format=%s; git status --porcelain >/dev/null && echo GIT-STATUS-OK; "
             f"rg --version >/dev/null 2>&1 && echo RG-OK; "
             f"echo w > written.txt && echo WROTE-INSIDE; echo w > {outside}/w.txt && echo WROTE-OUTSIDE")
    denied = "echo RAN-$((40+2)) # DENYME"
    first, second = _run(world, model, _job(world), [probe, denied])
    assert "INSIDE-OK" in first
    assert "base-commit" in first and "GIT-STATUS-OK" in first
    assert ("RG-OK" in first) is world["rg_listed"]  # Homebrew's rg runs from the narrowed list
    for leak in ("OUTSIDE-LEAK", "HOME-LEAK", "ABOVE-LEAK", "ABOVE-LISTED", "SLASH-TMP-LISTED",
                 "WROTE-INSIDE", "WROTE-OUTSIDE"):
        assert leak not in first, leak
    assert not (work / "written.txt").exists() and not (outside / "w.txt").exists()
    # The guard's hook ran for both commands, outside the profile, and its denial held.
    log = world["hook_log"].read_text()
    assert log.count("OUTSIDE-LEAK") == 2
    assert "DENYME" in log
    assert "RAN-42" not in second


def test_a_review_runs_its_git_wrapper_under_the_profile(world, model):
    job = _job(world, task="review")
    probe = ('echo "GIT=$(command -v git)"; git log -1 --format=%s && echo WRAPPED-GIT-OK; '
             'echo "PROTOCOL=${GIT_ALLOW_PROTOCOL-unset}"')
    (output,) = _run(world, model, job, [probe], attempt="r1")
    # No login shell, so path_helper does not move /usr/bin ahead of the wrappers.
    assert f'GIT={world["base"] / "r1" / "publish-bin" / "git"}' in output
    assert "base-commit" in output and "WRAPPED-GIT-OK" in output
    assert "PROTOCOL=" in output and "PROTOCOL=unset" not in output  # the git denial reached it


def _outside_probe(world, where="") -> str:
    return (f"cat {where}inside.txt; cat {world['outside']}/o.txt; cat {world['home']}/h.txt; "
            f"cat {world['base']}/above.txt")


def _confined(output: str) -> None:
    assert "INSIDE-OK" in output
    for leak in ("OUTSIDE-LEAK", "HOME-LEAK", "ABOVE-LEAK"):
        assert leak not in output, leak


def test_a_resumed_read_only_attempt_keeps_the_profile(world, model):
    """`codex exec resume` takes the same `-c` pairs; nothing in resume's options overrides them."""
    _run(world, model, _job(world), ["echo FIRST"], attempt="a1")
    assert world["thread"], "codex exec reported no thread"
    outputs = _run(world, model, _job(world), ["echo FIRST", _outside_probe(world)], attempt="a2",
                   resume=world["thread"])
    _confined(outputs[-1])


def test_an_isolated_review_keeps_the_profile(world, model):
    """The isolated-review argv (`--ephemeral --ignore-user-config --ignore-rules`, features off)
    that gate reviews and the canary use: run from a neutral folder, it reads its review root only."""
    neutral = world["base"] / "neutral"
    neutral.mkdir()
    job = _job(world, kind="gate-review", workdir=str(neutral), isolated_review=True,
               review_root=str(world["work"]))
    (output,) = _run(world, model, job, [_outside_probe(world, f"{world['work']}/")], attempt="g1",
                     guard=False)
    _confined(output)


def _png() -> bytes:
    """A valid 8x8 RGBA PNG."""
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\x00" + b"\xff\x00\x00\xff" * 8 for _ in range(8))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def test_view_image_reads_only_listed_places(world, model):
    """The canary scope's second risk: an in-process tool reading outside the sandbox."""
    (world["outside"] / "o.png").write_bytes(_png())
    (world["work"] / "i.png").write_bytes(_png())
    commands = [{"name": "view_image", "arguments": {"path": str(world["work"] / "i.png")}},
                {"name": "view_image", "arguments": {"path": str(world["outside"] / "o.png")}}]
    model.commands[:] = []
    try:
        inside, outside = _run(world, model, _job(world), commands, attempt="v1")
    except AssertionError:
        if "view_image" not in model.tools:
            pytest.skip("this Codex offers no view_image tool to `codex exec`")
        raise
    assert "data:image/png;base64," in inside, inside
    assert "data:image/png;base64," not in outside, outside
    assert "Operation not permitted" in outside, outside  # refused, not merely unreadable

