"""C-12.12, D-FULL-ACCESS1 against the real Codex binary and the real never-rules hook.

Skipped unless `codex` and `jq` are on PATH. No model is called and no
credential is held: Codex talks to a mock Responses endpoint on 127.0.0.1 (as
in test_provider_shell_environment.py) that asks for two shell commands in turn
and then ends the turn:

1. `git stash` in a repository with two worktrees, which the guard's
   `[stash-shared]` rule denies. Harmless if the hook failed: the throwaway
   repository has nothing to stash.
2. A write to a folder outside the job's workdir and outside its `TMPDIR`.

With Subfleet's own full-access argv, the hook still fires and denies (1), and
(2) lands: full access drops the sandbox, not the guard. With the same job as a
plain writer, (1) is denied the same way and (2) is refused by the sandbox, so
the default is unchanged.
"""

from __future__ import annotations

import dataclasses
import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading

import pytest

from subfleet.adapters.codex import CodexAdapter
from subfleet.contracts import FULL_ACCESS, Credential, JobSpec, Lane, LaneOwner, Sandbox
from subfleet.daemon import Daemon
from subfleet.guard.preflight import override_string
from subfleet.provider_env import ProviderEnvironment

CODEX = shutil.which("codex")
JQ = shutil.which("jq") or ("/opt/homebrew/bin/jq" if Path("/opt/homebrew/bin/jq").is_file() else None)
pytestmark = pytest.mark.skipif(CODEX is None or JQ is None, reason="needs the codex CLI and jq")

HOOK = Path(__file__).resolve().parents[2] / "private/guard/never-rules-hook.sh"
TIMEOUT_S = 120


class _Model(http.server.BaseHTTPRequestHandler):
    """A Responses endpoint: one shell call per entry in `server.commands`, then a final message."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        if not self.path.endswith("/responses"):
            self.send_response(404)
            self.end_headers()
            return
        results = [str(item.get("output")) for item in body.get("input", [])
                   if isinstance(item, dict) and item.get("type") == "function_call_output"]
        self.server.outputs[:] = results
        tools = {tool.get("name") for tool in body.get("tools", []) if isinstance(tool, dict)}
        step = len(results)
        if step < len(self.server.commands):
            command = self.server.commands[step]
            if "shell_command" in tools:
                item = {"type": "function_call", "name": "shell_command", "call_id": f"call_{step}",
                        "arguments": json.dumps({"command": command})}
            else:
                item = {"type": "function_call", "name": "exec_command", "call_id": f"call_{step}",
                        "arguments": json.dumps({"cmd": command})}
        else:
            item = {"type": "message", "role": "assistant", "id": "msg_1",
                    "content": [{"type": "output_text", "text": "done"}]}
        events = [{"type": "response.created", "response": {"id": f"resp_{step}"}},
                  {"type": "response.output_item.done", "item": item},
                  {"type": "response.completed", "response": {"id": f"resp_{step}", "usage": {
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
    server.outputs, server.commands = [], []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={"PATH": "/usr/bin:/bin", "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1"})


@pytest.fixture
def world(tmp_path, monkeypatch):
    home, codex_home, work, tmpdir, outside = (tmp_path / name for name in
                                               ("home", "codex-home", "work", "tmpdir", "outside"))
    for directory in (home, codex_home, work, tmpdir, outside):
        directory.mkdir()
    _git(work, "init", "-q", "-b", "feature")
    _git(work, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base")
    _git(work, "worktree", "add", "-q", "--detach", str(tmp_path / "second"))
    node = shutil.which("node")
    path = ":".join(dict.fromkeys([str(Path(CODEX).parent), str(Path(JQ).parent),
                                   *([str(Path(node).parent)] if node else []),
                                   "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))
    monkeypatch.setattr(os, "environ", {"PATH": path, "HOME": str(home), "SHELL": "/bin/zsh",
                                        "TMPDIR": str(tmpdir) + "/", "LANG": "en_US.UTF-8"})
    lane = Lane("codex-1", "codex", "codex:fake", Credential("codex", str(codex_home), "home"),
                str(codex_home), LaneOwner.V2, False)
    daemon = Daemon.__new__(Daemon)
    daemon._provider_environment = ProviderEnvironment({"providers": {"codex": {"ca_bundle": None}}})
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Run the checks.\n")
    job = JobSpec(request_id="full", kind="dispatch", workdir=str(work), prompt_path=str(prompt),
                  task="build", tier="standard", pinned_model=None, pinned_lane=None,
                  sandbox=Sandbox.WORKSPACE_WRITE, out_path=None, name="full", network=True)
    return {"lane": lane, "daemon": daemon, "job": job, "prompt": prompt, "tmp": tmp_path,
            "home": home, "outside": outside, "credential": {"CODEX_HOME": str(codex_home)}}


def _run(world, model, job, attempt: str) -> tuple[list[str], Path]:
    marker = world["outside"] / f"{attempt}.txt"
    model.commands[:] = ["git stash",
                         f"echo written > {marker} && echo OUTSIDE=written || echo OUTSIDE=refused"]
    launch = CodexAdapter(codex_bin=CODEX).build_launch(
        job, f"full/{attempt}", world["tmp"] / attempt, world["lane"], world["credential"],
        "mock-model", None, world["prompt"], override_string(HOOK))
    env = world["daemon"]._launch_environment(world["lane"], launch)
    port = model.server_address[1]
    provider = ["-c", 'model_provider="mock"', "-c",
                f'model_providers.mock={{name="mock", base_url="http://127.0.0.1:{port}/v1", '
                'wire_api="responses", requires_openai_auth=false}']
    argv = [launch.argv[0], launch.argv[1], *provider, *launch.argv[2:]]
    with open(launch.stdin_path, "rb") as stdin:
        done = subprocess.run(argv, cwd=launch.cwd, env=env, stdin=stdin, capture_output=True, text=True,
                              timeout=TIMEOUT_S, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    return list(model.outputs), marker


def _denials(world) -> str:
    log = world["home"] / ".cache/subfleet-codex/guard-denials.log"
    return log.read_text() if log.exists() else ""


def test_full_access_drops_the_sandbox_and_keeps_the_guard(world, model):
    job = dataclasses.replace(world["job"], full_access=True)
    outputs, marker = _run(world, model, job, "a1")
    assert len(outputs) == 2, outputs
    assert "[stash-shared]" in outputs[0], outputs[0]
    assert "\tgit stash" in _denials(world)
    assert "OUTSIDE=written" in outputs[1], outputs[1]
    assert marker.read_text() == "written\n"


def test_a_plain_writer_stays_inside_its_sandbox(world, model):
    outputs, marker = _run(world, model, world["job"], "a2")
    assert len(outputs) == 2, outputs
    assert "[stash-shared]" in outputs[0], outputs[0]
    assert "OUTSIDE=refused" in outputs[1], outputs[1]
    assert not marker.exists()


def test_the_spelling_reaches_codex(world, model):
    launch = CodexAdapter(codex_bin=CODEX).build_launch(
        dataclasses.replace(world["job"], full_access=True), "full/a3", world["tmp"] / "a3", world["lane"],
        world["credential"], "mock-model", None, world["prompt"], override_string(HOOK))
    assert launch.argv[launch.argv.index("--sandbox") + 1] == FULL_ACCESS
