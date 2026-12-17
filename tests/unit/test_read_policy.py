"""Synthetic read policy contracts. All exec argv are inert data."""
from __future__ import annotations

import dataclasses
import fnmatch
import json
import logging
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from subfleet import cli, doctor, policy, read_policy as rp, refusals, status_json
from subfleet.adapters import isolation
from subfleet.adapters.base import AdapterError
from subfleet.adapters.codex import CodexAdapter
from subfleet.contracts import Credential, ExitInfo, JobSpec, Lane, LaneOwner, Sandbox
from subfleet.conversations.service import ConversationService
from subfleet.conversations.store import ConversationError
from subfleet.daemon import Daemon
from subfleet.launch_env import codex_shell_args
from subfleet.policy import DEFAULT_POLICY_PATH, PolicyError, load_policy
from subfleet.review_publish import codex_environment_overrides


@pytest.fixture
def state(tmp_path, monkeypatch):
    home = tmp_path / "mock-home"
    root = home / "state"
    root.mkdir(parents=True)
    source = home / "hidden-index" / "entries"
    source.parent.mkdir()
    denied = home / 'hidden-tree "quoted"'
    pattern = root / "worktrees" / "**" / "hidden-pkg" / "storage"
    source.write_text(f"# fixtures\nK1\t{denied} # direct\n\nK9\t{pattern}\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("UV_CACHE_DIR", str(home / "shared-cache"))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(home / "environment"))
    monkeypatch.delenv("SUBFLEET_CODEX_UNIFIED_EXEC", raising=False)
    monkeypatch.setattr(sys, "prefix", str(home / "python"))
    monkeypatch.setattr(isolation, "_homes", lambda *_: [(home, isolation._identity(home))])
    lane_home = home / "fake-lanes" / "codex-nonexistent"
    lane = Lane("codex-nonexistent", "codex", "codex:nonexistent",
                Credential("codex", str(lane_home), "home"), str(lane_home), LaneOwner.V2, False)
    config = {"deny_file": str(source)}
    return SimpleNamespace(home=home, root=root, source=source, config=config, lane=lane,
                           pattern=pattern, denied=denied, lane_home=lane_home)


def routing(s, config):
    data = json.loads(DEFAULT_POLICY_PATH.read_bytes())
    data["read_policy"] = config
    path = s.root / "routing.json"
    path.write_text(json.dumps(data))
    return policy.load_policy(path)


def test_policy_default_and_comments(state):
    s = state
    assert "read_policy" not in load_policy(DEFAULT_POLICY_PATH)
    assert routing(s, s.config)["read_policy"] == s.config
    policy = rp.load(s.config, s.root)
    assert policy.depth == 8
    assert policy.labels == ("K1", "K9")
    assert set(policy.paths) == {str(s.source.parent), str(s.denied), str(s.pattern)}
    assert "hidden-" not in repr(policy)
    assert rp.load(dict(s.config, glob_depth=12), s.root).depth == 12


@pytest.mark.parametrize("config", [None, [], {}, {"deny_file": "relative"},
                                   {"deny_file": "/bad\0name"}, {"deny_file": "/bad\nname"},
                                   {"glob_depth": 0}, {"glob_depth": True}, {"glob_depth": 13},
                                   {"glob_depth": 1.5}, {"bad": "hidden-tree"}])
def test_bad_config(state, config):
    if isinstance(config, dict) and config:
        config = {**state.config, **config}
    with pytest.raises(PolicyError, match="read_policy") as caught:
        routing(state, config)
    assert "hidden-" not in str(caught.value)


@pytest.mark.parametrize("kind", ["absent", "directory", "symlink", "fifo", "parent"])
def test_bad_source(state, kind):
    s = state
    path = s.source.with_name("hidden-file")
    if kind == "directory":
        path.mkdir()
    if kind == "symlink":
        path.symlink_to(s.source)
    if kind == "fifo":
        os.mkfifo(path)
    if kind == "parent":
        path = s.home / "hidden-file"
        path.write_text("")
    with pytest.raises(PolicyError, match="read_policy") as caught:
        routing(s, {"deny_file": str(path)})
    assert "hidden-" not in str(caught.value)


@pytest.mark.parametrize("entry", [
    "K1\t{home}/hidden-other", "K2\t{home}/hidden-direct/", "K2 hidden-bad",
    "K2\thidden-relative", "K2\t/", "K2\t{home}", "K2\t{home}/hidden-thing/../hidden-other",
    "K2\t{home}/hidden-x\0", "K2\t{home}/hidden-x\r", "K2\t{home}/hidden-x\tother",
    "K2\t{home}/hidden-x\u2028bad", "K2\t{home}/hidden-x\nhidden-other",
    "K2\t{root}/worktrees", "K2\t{root}/worktrees/nonexistent-job",
    "K2\t{root}/worktrees/*", "K2\t{root}/lanes/nonexistent-lane",
    "K2\t{home}/subfleet-v2-lanes/lane-venv-217", "K2\t{home}/environment",
    "K2\t{home}/.cache/uv", "K2\t{home}/shared-cache", "K2\t{home}/python",
    "K2\t{home}/**/shared-*", "K2\t{home}/**/uv", "K2\t{home}/**/worktrees",
    "K2\t{home}/hidden-alias", "K2\t{home}/hidden-index", "K2\t{home}/hidden-**x",
    "hidden-path\t{home}/hidden-other", "K2\t{home}/hidden-[",
    "K2\t{home}/subfleet-v2-lanes/lane-venv-*", "K2\t{home}/subfleet-v2-lanes/lane-venv-217/.venv",
    "K2\t{root}/worktrees/[xyz]", "K2\t{root}/worktrees/nonexistent-job/**",
])
def test_bad_entry(state, entry):
    s = state
    (s.home / "hidden-alias").symlink_to(s.home)
    s.source.write_text(f"K1\t{s.home}/hidden-direct\n# skip\n" +
                        entry.format(home=s.home, root=s.root) + "\n")
    with pytest.raises(PolicyError) as caught:
        routing(s, s.config)
    error = str(caught.value)
    assert "read_policy" in error and "hidden-" not in error and str(s.home) not in error
    if "\n" in entry:
        assert "line 4" in error
    elif entry.startswith("K"):
        assert f"{entry[:2]} line 3" in error
    else:
        assert "line 3" in error


@pytest.mark.parametrize("entry", ["{lane}", "{home}/fake-*", "{home}/**/codex-*", "{cwd}", "{cwd}/**"])
def test_launch_roots(state, entry):
    s = state
    cwd = s.home / "in-place"
    target = entry.format(lane=s.lane_home, home=s.home, cwd=cwd)
    s.source.write_text(f"K5\t{target}\n")
    with pytest.raises(rp.Invalid, match="K5 line 1"):
        rp.load(s.config, s.root, [cwd, s.lane_home])


def build(s, policy, *, writable=False, full=False, network=False, isolated=False, resume=False):
    adapter = CodexAdapter("codex-nonexistent")
    adapter.read_policy = policy
    adapter.isolation_inspector = lambda *a, **k: (
        {"requirements": None}, {"layers": [{"name": {"type": "user"}, "config": {}}]}, [])
    folder = s.root / "worktrees" / "nonexistent-job"
    folder.mkdir(parents=True, exist_ok=True)
    prompt = s.root / "fake-prompt"
    prompt.write_text("Synthetic fixture.")
    job = JobSpec("nonexistent", "resume" if resume else "dispatch", str(folder), str(prompt),
                  "review" if isolated else None, None, None, None,
                  Sandbox.WORKSPACE_WRITE if writable else Sandbox.READ_ONLY, None, None,
                  network=network, full_access=full, isolated_review=isolated, review_root=str(s.root))
    common = (job, "nonexistent/a1", s.root / "attempt", s.lane, {"CODEX_HOME": str(s.lane_home)})
    if resume:
        return adapter.resume_launch(*common, "nonexistent-thread", prompt, "hooks={}")
    return adapter.build_launch(*common, "nonexistent-model", "high", prompt, "hooks={}")


def config_of(argv):
    return tomllib.loads("\n".join(argv[i+1] for i, arg in enumerate(argv) if arg == "-c"))


@pytest.mark.parametrize("opts", [
    {}, {"network": True}, {"writable": True}, {"writable": True, "network": True},
    {"writable": True, "full": True}, {"isolated": True}, {"resume": True},
    {"resume": True, "writable": True, "network": True}, {"resume": True, "writable": True, "full": True},
])
def test_argv(state, opts):
    s = state
    policy = rp.load({**s.config, "glob_depth": 6}, s.root)
    plain = build(s, None, **opts)
    protected = build(s, policy, **opts)
    full, writable, isolated = (opts.get(k, False) for k in ("full", "writable", "isolated"))
    network = writable and opts.get("network", False) and not full
    expected = ["codex-nonexistent", "exec", "--json"]
    if not writable:
        expected += ["--skip-git-repo-check"]
    if isolated:
        expected += ["--ephemeral", "--ignore-user-config", "--ignore-rules", *isolation._flags()]
    if not opts.get("resume"):
        expected += ["-m", "nonexistent-model", "-c", "model_reasoning_effort=high"]
    before = tuple(expected)
    expected += ["--sandbox", "danger-full-access" if full else "workspace-write" if writable else "read-only"]
    expected += ["-c", 'approval_policy="never"']
    if network:
        expected += ["-c", "sandbox_workspace_write.network_access=true"]
    if network or full:
        expected += ["-c", "features.unified_exec=false"]
    if isolated:
        expected += codex_environment_overrides()
    else:
        expected += ["-c", "hooks={}", *codex_shell_args()]
    expected += ["--output-last-message", str(s.root / "attempt" / "last.md")]
    if opts.get("resume"):
        expected += ["resume", "nonexistent-thread", "-"]
    assert plain.argv == tuple(expected)
    assert "read_policy" not in plain.notes
    argv = protected.argv
    assert argv[:len(before)] == before
    assert "--sandbox" not in argv and "-P" not in argv
    assert not any(arg.startswith("sandbox_workspace_write.") for arg in argv)
    assert argv.count('default_permissions="subfleet-read"') == 1
    assert argv.index('default_permissions="subfleet-read"') < argv.index('approval_policy="never"')
    suffix = expected[len(before)+2:]
    if network:
        del suffix[2:4]
    assert argv[-len(suffix):] == tuple(suffix)
    # Decode just the permission table. Existing effort and hook overrides
    # may use the CLI's raw-string fallback instead of TOML.
    config = config_of(argv[len(before): -len(suffix)])
    profile = config["permissions"]["subfleet-read"]
    assert profile.get("extends") == (None if full else ":workspace" if writable else ":read-only")
    assert profile.get("network") == ({"enabled": True} if full or network else None)
    assert profile["filesystem"] == {**dict.fromkeys(policy.paths, "none"), "glob_scan_max_depth": 6,
                                      str(s.pattern / "**"): "none",
                                      **({":root": "write"} if full else {})}
    assert protected.notes["read_policy"] == {"labels": ["K1", "K9"], "count": 2}
    assert "hidden-" not in json.dumps(rp.launch_record(protected))
    assert "env_add" not in rp.launch_record(protected)


@pytest.mark.parametrize("suffixes", [("",), ("/**",), ("", "/**"), ("/**/**",)])
def test_globs_deny_directory_and_descendants_once(state, suffixes):
    plain, glob = str(state.denied), str(state.pattern)
    rules = rp.ReadPolicy((plain, *(glob + suffix for suffix in suffixes)), ())
    fs = config_of(rules.args(Sandbox.READ_ONLY))["permissions"][rp.PROFILE]["filesystem"]
    assert fs == {"glob_scan_max_depth": 8, plain: "none", glob: "none", glob + "/**": "none"}


class FakeSandbox:
    """Read-only simulation of the two sandbox outcomes. No command execution."""
    fault = None

    def __init__(self, state):
        self.state, self.calls = state, []

    def run(self, argv, *, env, cwd, timeout, stdin, capture_output):
        assert Path(env["CODEX_HOME"]).parent == cwd and cwd.parent == self.state.root
        assert set(env) == {"PATH", "HOME", "CODEX_HOME", "TMPDIR", "LC_ALL"}
        assert argv[1] == "sandbox" and argv[-3] == "--" and argv[-2] in ("/bin/cat", "/bin/ls")
        assert argv[argv.index("-C")+1] == str(cwd)
        assert argv[argv.index("-P")+1] == "subfleet-read"
        assert "hidden-" not in repr(argv)
        self.calls.append(argv)
        if self.fault == "error":
            raise subprocess.TimeoutExpired(str(self.state.source), timeout)
        profile = config_of(argv)["permissions"]["subfleet-read"]
        assert profile["extends"] == ":read-only"
        target = Path(argv[-1])
        for path, access in profile["filesystem"].items():
            if access == "none" and (fnmatch.fnmatchcase(str(target), path)
                                     or ("**" not in path and str(target.parent) == path)):
                if self.fault == "leak" or ("**" in path and self.fault == "glob"):
                    break
                if argv[-2] == "/bin/ls" and self.fault == ("glob-list" if "**" in path else "plain-list"):
                    break
                error = "Permission denied" if self.fault == "wrong-error" else "Operation not permitted"
                return subprocess.CompletedProcess(argv, 1, b"leak" if self.fault == "stdout" else b"",
                                                   f"cat: {target}: {error}".encode())
        output = b"marker\n" if target.is_dir() else target.read_bytes()
        return subprocess.CompletedProcess(argv, 0, b"" if self.fault == "control" else output, b"")


@pytest.fixture
def daemon(state, monkeypatch):
    s = state
    fake = FakeSandbox(s)
    monkeypatch.setattr(rp, "subprocess", SimpleNamespace(run=fake.run, DEVNULL=subprocess.DEVNULL))
    events = []
    d = object.__new__(Daemon)
    d.root = s.root
    d.log = logging.getLogger("synthetic")
    d.policy = {"read_policy": s.config}
    d.store = SimpleNamespace(list_lanes=lambda: [s.lane],
                              add_event=lambda kind, **fields: events.append({"kind": kind, **fields}))
    d._read_gate = rp.Gate(s.root, rp.load(s.config, s.root), d.store.add_event)
    binary = s.root / "nonexistent-codex"
    binary.write_bytes(b"fixture only")
    binary.chmod(0o700)
    clock = SimpleNamespace(now=1000)
    monkeypatch.setattr(rp, "time", SimpleNamespace(monotonic=lambda: clock.now))
    return SimpleNamespace(d=d, events=events, fake=fake, binary=binary, adapter=CodexAdapter(str(binary)),
                           clock=clock)


def prepare(daemon, state):
    daemon.d._prepare_read_policy(daemon.adapter, state.lane, "dispatch", str(state.root / "cwd"))


def test_probe_cache_and_edits(daemon, state):
    g, s = daemon, state
    assert g.d._read_gate.report["probe"] == "pending"
    # Created after startup and before a launch.
    late = s.root / "worktrees" / "nonexistent-job" / "hidden-pkg" / "storage"
    late.mkdir(parents=True)
    prepare(g, s)
    assert g.d._read_gate.report["probe"] == "passed"
    assert g.d._read_gate.report.keys() == {"probe", "count", "labels"}
    assert len(g.fake.calls) == 5 and len(g.events) == 1
    assert [call[-2] for call in g.fake.calls] == ["/bin/cat", "/bin/cat", "/bin/ls", "/bin/cat", "/bin/ls"]
    for index in (1, 3):
        assert Path(g.fake.calls[index][-1]).parent == Path(g.fake.calls[index + 1][-1])
    assert any(fnmatch.fnmatchcase(str(late), path) for path in g.adapter.read_policy.paths)
    assert not list(s.root.glob("read-canary-*"))
    prepare(g, s)
    assert len(g.fake.calls) == 5
    g.binary.write_bytes(b"updated fixture")
    prepare(g, s)
    assert len(g.fake.calls) == 10
    s.source.write_text(f"K3\t{s.denied}\n")
    prepare(g, s)
    assert len(g.fake.calls) == 13 and g.adapter.read_policy.labels == ("K3",)
    assert "glob_scan_max_depth" not in repr(g.fake.calls[-1])
    s.source.write_text("K4\thidden-relative")
    with pytest.raises(AdapterError, match="read-policy-unavailable"):
        prepare(g, s)
    assert "K4 line 1" in g.d._read_gate.report["detail"]
    assert "K4 line 1" in rp.describe(g.d._read_gate.report)
    s.source.write_text(f"K3\t{s.denied}\n")
    prepare(g, s)
    assert len(g.fake.calls) == 16


@pytest.mark.parametrize("fault", ["leak", "glob", "plain-list", "glob-list", "control",
                                    "wrong-error", "error", "stdout", "missing"])
def test_fail_closed(daemon, state, fault):
    g = daemon
    g.fake.fault = fault
    if fault == "missing":
        g.adapter.codex_bin += "-missing"
    for _ in range(2):
        with pytest.raises(AdapterError) as caught:
            prepare(g, state)
        assert caught.value.reason == "read-policy-unavailable"
        assert "read-policy-unavailable" in refusals.refusal_detail(caught.value)
        assert g.d._read_gate.report["probe"] == "failed"
        assert g.d._read_gate.report["next_try_at"].endswith("Z")
        assert g.adapter.read_policy is None
    assert len(g.events) == 1
    g.clock.now += 60
    g.adapter.codex_bin = str(g.binary)
    g.fake.fault = None
    prepare(g, state)
    assert g.d._read_gate.report["probe"] == "passed"
    assert "hidden-" not in json.dumps(g.events)


@pytest.mark.parametrize("provider,kind,reason", [
    ("codex", "turn", "read-policy-unsupported-turn"),
    ("claude", "turn", "read-policy-unsupported-provider"),
    ("claude", "dispatch", "read-policy-unsupported-provider"),
    ("claude", "resume", "read-policy-unsupported-provider"),
    ("claude", "probe", "read-policy-unsupported-provider"),
    ("claude", "enroll", "read-policy-unsupported-provider"),
])
def test_refused_before_launch(daemon, state, provider, kind, reason):
    g = daemon
    lane = dataclasses.replace(state.lane, provider=provider)
    with pytest.raises(AdapterError) as caught:
        g.d._prepare_read_policy(g.adapter, lane, kind, str(state.root))
    assert caught.value.reason == reason and reason in refusals.refusal_detail(caught.value)
    if kind == "turn":
        service = object.__new__(ConversationService)
        service.daemon = g.d
        with pytest.raises(ConversationError) as error:
            service._check_codex_policy(provider, {"permission": "read-only"})
        assert error.value.reason == reason
    assert not g.fake.calls
    g.d.policy = {}
    g.d._prepare_read_policy(g.adapter, lane, kind, str(state.root))


def test_probe_and_job_defer_without_refusal(daemon, state):
    g, d, s = daemon, daemon.d, state
    g.fake.fault = "leak"
    d._adapter = lambda *_: g.adapter
    d._probe_record = lambda *_: {"directory": str(s.root / "probe")}
    job = {"job_id": "nonexistent", "workdir": str(s.root / "cwd"), "kind": "dispatch",
           "cancel_requested_at": None, "prompt_path": str(s.root / "missing"), "sandbox": "read-only"}
    outcome = d._execute_probe(job, s.lane, {}, "nonexistent")
    assert outcome.evidence["reason"] == "read-policy-unavailable"
    d.policy["models"] = {"fake": {"id": "nonexistent"}}
    d._pending_launches = set()
    d._job = lambda *_: job
    d.store.get_lane = lambda *_: s.lane
    failures = []
    d._launch_failure = lambda _, detail, rc: failures.append((detail, rc))
    deferrals = []
    d._unlaunched = lambda a, detail, *, deferred: deferrals.append((detail, deferred.reason))
    (s.root / "jobs" / "nonexistent").mkdir(parents=True)
    d._launch({"job_id": "nonexistent", "attempt_id": "nonexistent/a1", "lane_id": "nonexistent",
               "seq": 1, "evidence_json": '{"model_short":"fake"}'})
    assert not failures
    assert deferrals == [("read-policy-unavailable", "read-policy-unavailable")]


def test_no_paths_in_reports_and_events(daemon, state, monkeypatch):
    g, s = daemon, state
    reports = []
    for fault, verdict in [("error", "fail"), ("glob", "fail"), (None, "pass")]:
        g.fake.fault = fault
        if fault:
            with pytest.raises(AdapterError):
                prepare(g, s)
        else:
            prepare(g, s)
        status = {"read_policy": g.d._read_gate.report}
        g.clock.now += 900
        monkeypatch.setattr(doctor, "Client", lambda *a, **k: SimpleNamespace(call=lambda *_: status))
        rows = doctor.check_read_policy(s.root)
        assert rows[0]["status"] == verdict
        if fault:
            retry = status["read_policy"]["next_try_at"]
            assert retry in doctor.render(rows) and retry in cli.format_status(status)
        assert status["read_policy"]["probe"] in doctor.render(rows)
        assert "K1,K9" in doctor.render(rows) and "K1,K9" in cli.format_status(status)
        menu = status_json.write_status(s.root, status)
        assert menu["read_policy"] == status["read_policy"]
        reports.extend([rows, doctor.render(rows), status, cli.format_status(status), menu,
                        (s.root / "status.json").read_text()])
    launch = build(s, g.adapter.read_policy)
    message = "usage limit reached " + repr(launch.argv)
    Path(launch.stderr_path).write_text(message)
    outcome = g.adapter.classify(s.root / "attempt", launch, ExitInfo(1, None, 0.1, None))
    assert outcome.closure is not None
    reports.extend([rp.launch_record(launch), launch.notes, dataclasses.asdict(outcome), g.events])
    assert len(g.events) == 3
    for report in reports:
        assert "hidden-" not in json.dumps(report, default=str)


@pytest.mark.real_codex_sandbox
@pytest.mark.skipif(sys.platform != "darwin" or os.environ.get("SUBFLEET_REAL_READ_CANARY") != "1",
                    reason="opt in on a Mac with Seatbelt via SUBFLEET_REAL_READ_CANARY=1")
def test_real_codex_sandbox(tmp_path):
    """Hub-only. No login, network, existing config, model, or exec invocation."""
    binary = shutil.which("codex")
    if binary is None:
        pytest.skip("codex sandbox unavailable")
    home = tmp_path / "probe-home"
    home.mkdir()
    env = {"HOME": str(home), "CODEX_HOME": str(home), "TMPDIR": str(tmp_path),
           "PATH": os.environ["PATH"], "LC_ALL": "C"}
    baseline = subprocess.run([binary, "sandbox", "-P", ":read-only", "-C", str(tmp_path),
                               "--", "/usr/bin/true"], capture_output=True, env=env,
                              cwd=tmp_path, timeout=15, stdin=subprocess.DEVNULL)
    if baseline.returncode and b"Operation not permitted" in baseline.stderr:
        pytest.skip("cannot apply Seatbelt in this sandbox")
    assert baseline.returncode == 0
    # The probe creates the actual matching folder only after constructing
    # the pattern profile. The control and both denied files use that profile.
    policy = rp.ReadPolicy((str(tmp_path / "**" / "sealed"),), ("K1",))
    assert rp.canary(binary, tmp_path, policy)


def test_inactive_and_unverified_adapter(state, daemon):
    d = daemon.d
    with pytest.raises(AdapterError, match="read-policy-unavailable"):
        d._prepare_read_policy(object(), state.lane, "dispatch", str(state.root))
    d._read_gate = None
    with pytest.raises(AdapterError, match="read-policy-unavailable"):
        prepare(daemon, state)
    assert not daemon.fake.calls


def test_claude_heal_disabled(state, monkeypatch):
    from subfleet import claude_cards
    from subfleet.timers import Timers

    timer = object.__new__(Timers)
    timer.root = state.root
    timer.policy = {"read_policy": state.config, "claude_cards": {"heal": True}}
    timer.cancel = SimpleNamespace(is_set=lambda: False)
    timer._card_sensor = lambda: None
    monkeypatch.setattr(claude_cards, "discover_logins", lambda *_: [])
    seen = []

    def refresh(*_, **kwargs):
        seen.append(kwargs["heal"])
        return {"accounts": [], "read_at": None}

    monkeypatch.setattr(claude_cards, "refresh", refresh)
    monkeypatch.setattr(claude_cards, "write_snapshot", lambda *_: None)
    timer.store = SimpleNamespace(add_event=lambda *a, **k: None)
    timer.claude_cards_cycle()
    assert seen == [False]


def test_daemon_status(daemon, state, monkeypatch):
    from subfleet import daemon as module
    d = daemon.d
    d._capacity_view = lambda *_: {"lanes": [], "jobs": [], "attempts": [], "closures": []}
    d._desktop_identity = lambda: None
    d._disk_status = d._descriptor_status = d._priority_callers_status = lambda: {}
    d._task_holds_now = lambda: {}
    d._admission_status = lambda view: {}
    d._machine_sampler = None
    d._lane_credential_references = lambda: frozenset()
    d.wait_hub = SimpleNamespace(status=lambda: {})
    d.store.query = lambda *args: []
    d.store.one = lambda *_: {"n": 0}
    d.store.read_pool = lambda: {}
    d.timers = SimpleNamespace(status=lambda: {}, alerts=SimpleNamespace(active=lambda: []),
                               cards_view=lambda: {})
    monkeypatch.setattr(module.render, "status", lambda *_: {})
    monkeypatch.setattr(module, "environment_report", lambda **kw: {})
    monkeypatch.setattr(module, "ramp_settings", lambda *_: {"enabled": False})
    pending = d.dispatch("daemon.status", {})
    assert pending["read_policy"]["probe"] == "pending"
    prepare(daemon, state)
    report = d.dispatch("daemon.status", {})
    assert report["read_policy"] == {"probe": "passed", "count": 2, "labels": ["K1", "K9"]}
    assert "hidden-" not in json.dumps([pending, report, daemon.events], default=str)
    d._read_gate = None
    d.policy = {}
    assert "read_policy" not in d.dispatch("daemon.status", {})


def test_backoff_caps_and_resets(daemon, state):
    g = daemon
    gate = g.d._read_gate
    g.fake.fault = "error"
    for count, delay in enumerate((60, 120, 240, 480, 900, 900), 1):
        with pytest.raises(AdapterError):
            prepare(g, state)
        g.clock.now += delay - 1
        assert not gate.ready(state.config, str(g.binary), [])
        with pytest.raises(AdapterError):
            prepare(g, state)
        assert len(g.fake.calls) == len(g.events) == count
        g.clock.now += 1
        assert gate.ready(state.config, str(g.binary), [])
    g.fake.fault = None
    prepare(g, state)
    assert not gate.blocked and "next_try_at" not in gate.report
    g.binary.write_bytes(b"nonexistent replacement")
    g.fake.fault = "error"
    with pytest.raises(AdapterError):
        prepare(g, state)
    g.clock.now += 60
    assert gate.ready(state.config, str(g.binary), [])


@pytest.mark.parametrize("change", ["binary", "file"])
def test_change_ends_backoff(daemon, state, change):
    g = daemon
    g.fake.fault = "error"
    with pytest.raises(AdapterError):
        prepare(g, state)
    if change == "binary":
        g.binary.write_bytes(b"replacement")
    else:
        state.source.write_text(state.source.read_text() + "# changed\n")
    assert g.d._read_gate.ready(state.config, str(g.binary), [])
    g.fake.fault = None
    prepare(g, state)
    assert len(g.fake.calls) == 6


@pytest.fixture
def fleet(state, daemon, monkeypatch):
    """Restartable in-process daemon, synthetic store, no provider or process inspection."""
    from subfleet import daemon as module
    from tests.fake.conftest import Harness

    harness = Harness(state.root)
    calls = []
    instances = []
    data = routing(state, state.config)
    data["reserve"]["models"] = []
    data["admission"]["prove_idle_s"] = None
    data.pop("requires", None)
    monkeypatch.setattr(module, "load_policy", lambda path: data)
    monkeypatch.setattr(module, "git_head", lambda *a, **kw: None)
    monkeypatch.setattr(module, "git_toplevel", lambda *a, **kw: None)
    monkeypatch.setattr(module.procs, "boot_id", lambda: "nonexistent-boot")
    monkeypatch.setattr(module.procs, "proc_start", lambda pid: "nonexistent-start")
    monkeypatch.setattr(module.procs, "same_process", lambda *a, **kw: False)
    monkeypatch.setattr(module.procs, "snapshot", lambda: module.procs.ProcessTable({}, "nonexistent-boot"))
    monkeypatch.setattr(module.procs, "containment", lambda *a, **kw: module.procs.Containment())
    monkeypatch.setattr(module.scheduler, "probe_required", lambda *_: False)
    monkeypatch.setattr(module, "get_adapter", lambda provider: CodexAdapter(str(daemon.binary)))
    monkeypatch.setattr(Daemon, "_validate_home", staticmethod(lambda lane: None))
    monkeypatch.setattr(Daemon, "_guard_override", staticmethod(lambda *a, **kw: "hooks={}"))
    monkeypatch.setattr(Daemon, "_machine_reading", lambda self: {})
    monkeypatch.setattr(Daemon, "_start_machine_sampler", lambda self: None)
    monkeypatch.setattr(Daemon, "_liveness", lambda *a: None)

    def record(self, command, *_):
        calls.append(command)
        return SimpleNamespace(pid=987654321, poll=lambda: None), None

    monkeypatch.setattr(Daemon, "_spawn_guardian", record)

    def restart():
        if instances:
            instances[-1].close()
        instances.append(Daemon(state.root))
        return instances[-1]

    try:
        yield SimpleNamespace(d=restart(), restart=restart, harness=harness, calls=calls,
                              clock=daemon.clock, fake=daemon.fake)
    finally:
        if instances:
            instances[-1].close()


def test_deferred_job_never_launches_without_the_deny_list(fleet, state):
    d = fleet.d
    job = d.dispatch("submit", fleet.harness.submit_args(max_attempts=1))["job_id"]
    fleet.fake.fault = "error"
    for seq, delay in ((1, 60), (2, 120)):
        d._admit()
        attempt = d.store.list_attempts(job)[-1]
        assert attempt["seq"] == seq and attempt["state"] == "reserved"
        d._process_attempt(attempt["attempt_id"])
        assert fleet.calls == []
        assert d.store.get_job(job)["state"] == "queued"
        assert d.store.get_attempt(attempt["attempt_id"])["started_at"] is None
        assert d.store.query("SELECT * FROM leases") == []
        fleet.clock.now += delay - 1
        d._admit()
        assert len(d.store.list_attempts(job)) == len(fleet.fake.calls) == seq
        fleet.clock.now += 1

    d._admit()
    reserved = d.store.list_attempts(job)[-1]
    assert reserved["seq"] == 3 and reserved["state"] == "reserved"
    d = fleet.restart()
    d._process_attempt(reserved["attempt_id"])
    assert fleet.calls == []
    assert d.store.get_job(job)["state"] == "queued"
    d._admit()
    d._process_attempt(d.store.list_attempts(job)[-1]["attempt_id"])
    assert fleet.calls == [] and len(fleet.fake.calls) == 3
    assert d.store.get_job(job)["state"] == "queued"
    fleet.clock.now += 60
    fleet.fake.fault = None
    d._admit()
    d._process_attempt(d.store.list_attempts(job)[-1]["attempt_id"])
    assert len(fleet.calls) == 1
    argv = fleet.calls[0]
    assert argv.count('default_permissions="subfleet-read"') == 1
    assert rp.load(state.config, state.root).filesystem() in argv
    assert "--sandbox" not in argv
    assert d._read_gate.report["probe"] == "passed"


def test_invalid_edit_waits_until_corrected(fleet, state):
    d = fleet.d
    job = d.dispatch("submit", fleet.harness.submit_args(max_attempts=1))["job_id"]
    d._admit()
    original = state.source.read_bytes()
    state.source.write_text("K4\thidden-relative")
    d._process_attempt(d.store.list_attempts(job)[0]["attempt_id"])
    assert "K4 line 1" in rp.describe(d._read_gate.report)
    d._admit()
    assert not fleet.calls and not fleet.fake.calls
    assert d.store.get_job(job)["state"] == "queued" and len(d.store.list_attempts(job)) == 1
    state.source.write_bytes(original)
    d._admit()
    d._process_attempt(d.store.list_attempts(job)[-1]["attempt_id"])
    assert len(fleet.calls) == 1


def test_failed_policy_probe_releases_lane(fleet, monkeypatch):
    from subfleet import scheduler
    monkeypatch.setattr(scheduler, "probe_required", lambda decision, job: bool(decision.chosen_lane))
    d = fleet.d
    fleet.fake.fault = "glob-list"
    job = d.dispatch("submit", fleet.harness.submit_args())["job_id"]
    d._admit()
    assert d._read_gate.report["probe"] == "failed"
    assert d.store.get_job(job)["state"] == "queued"
    assert not d.store.query("SELECT * FROM leases")
    assert not d.store.query("SELECT * FROM closures")
    assert d.store.get_lane("codex-1").enabled
    assert not d._probe_misses and not d._probe_backoffs
    assert not fleet.calls and not d.store.list_attempts(job)


def test_submit_and_admission_filter_routes(fleet, state):
    d = fleet.d
    d.store.put_lane(dataclasses.replace(state.lane, lane_id="claude-nonexistent", provider="claude",
                                          account_key="claude:nonexistent", home=None,
                                          credential=Credential("claude", "nonexistent", "env")))
    only = dict(pinned_model=None, task="authored-prose", tier="standard")
    with pytest.raises(AdapterError) as caught:
        d.dispatch("submit", fleet.harness.submit_args(**only))
    assert caught.value.reason == "read-policy-unsupported-provider"
    assert caught.value.fix == "use a Codex job"
    assert d.store.list_jobs() == []
    config = d.policy.pop("read_policy")
    queued = d.dispatch("submit", fleet.harness.submit_args(**only))["job_id"]
    d.policy["read_policy"] = config
    mixed = d.dispatch("submit", fleet.harness.submit_args(pinned_model=None, task="research"))["job_id"]
    d._admit()
    assert not d.store.list_attempts(queued)
    assert d.store.get_job(queued)["state"] == "failed"
    assert "read-policy-unsupported-provider" in str(d.store.query(
        "SELECT data_json FROM events WHERE job_id=? AND kind='job.route_refused'", (queued,)))
    assert d.store.list_attempts(mixed)[0]["lane_id"] == "codex-1"


@pytest.mark.parametrize("change", ["file", "binary", "table", "default", "notes"])
def test_launch_rechecks_actual_argv(fleet, state, daemon, monkeypatch, change):
    original = CodexAdapter.build_launch

    def changed(*args, **kw):
        launch = original(*args, **kw)
        if change == "file":
            state.source.write_text(state.source.read_text() + "# changed\n")
        elif change == "binary":
            daemon.binary.write_bytes(b"replaced")
        elif change == "notes":
            return dataclasses.replace(launch, notes={})
        else:
            key = rp.FILESYSTEM if change == "table" else "default_permissions="
            return dataclasses.replace(launch, argv=tuple(a for a in launch.argv if not a.startswith(key)))
        return launch

    monkeypatch.setattr(CodexAdapter, "build_launch", changed)
    d = fleet.d
    job = d.dispatch("submit", fleet.harness.submit_args(max_attempts=1))["job_id"]
    d._admit()
    d._process_attempt(d.store.list_attempts(job)[0]["attempt_id"])
    assert not fleet.calls
    assert d.store.get_job(job)["state"] == "queued"


def test_admission_does_not_wait_on_canary(fleet):
    d = fleet.d
    job = d.dispatch("submit", fleet.harness.submit_args())["job_id"]
    with d._read_gate._lock:
        d._admit()
    assert not d.store.list_attempts(job)
    assert not fleet.calls and not fleet.fake.calls


def test_gate_failure_during_routing_prevents_reservation(fleet, monkeypatch):
    d = fleet.d
    job = d.dispatch("submit", fleet.harness.submit_args())["job_id"]
    original = d._prepare_route

    def route(*args):
        result = original(*args)
        fleet.fake.fault = "error"
        with pytest.raises(AdapterError):
            d._prepare_read_policy(d._adapter("codex"), d.store.get_lane("codex-1"),
                                   "probe", str(fleet.harness.workdir))
        return result

    monkeypatch.setattr(d, "_prepare_route", route)
    d._admit()
    assert d.store.get_job(job)["state"] == "queued"
    assert not d.store.list_attempts(job) and not d.store.query("SELECT * FROM leases")


def test_probe_requires_profile_at_spawn(fleet, state, monkeypatch):
    from subfleet import scheduler
    from subfleet.contracts import Outcome, OutcomeClass

    d = fleet.d
    monkeypatch.setattr(scheduler, "probe_required", lambda decision, job: bool(decision.chosen_lane))
    monkeypatch.setattr(d, "_await_probe", lambda *a: (True, Outcome(OutcomeClass.OK, "synthetic")))
    job = d.dispatch("submit", fleet.harness.submit_args())["job_id"]
    d._admit()
    assert len(fleet.calls) == 1 and d.store.list_attempts(job)
    assert rp.load(state.config, state.root).filesystem() in fleet.calls[0]
    assert 'default_permissions="subfleet-read"' in fleet.calls[0]


def test_metadata_checks_use_current_profile(daemon, state, monkeypatch):
    from subfleet.guard import preflight

    prepare(daemon, state)
    adapter = daemon.adapter
    argv = adapter.metadata_args()
    assert 'default_permissions="subfleet-read"' in argv
    assert adapter.read_policy.filesystem() in argv
    seen = []

    def check(binary, **options):
        seen.append(options["metadata_args"]())
        return preflight.PreflightResult(True, 0, "hidden-message", override="hooks={}",
                                         stderr_tail="hidden-stderr", transcript=("hidden-line",))

    monkeypatch.setattr(preflight, "preflight", check)
    records = []
    Daemon._guard_override(adapter, state.lane, str(state.root), records.append)
    assert seen == [argv] and "hidden-" not in repr(records)
    state.source.write_text("K7\t" + str(state.denied))
    with pytest.raises(AdapterError, match="read-policy-unavailable"):
        adapter.metadata_args()


def test_metadata_process_argv(daemon, state, monkeypatch):
    import io
    from subfleet.guard import preflight

    prepare(daemon, state)
    calls = []
    args = daemon.adapter.metadata_args
    binary = str(daemon.binary)
    options = dict(home=state.home, workdir=state.root, env={}, metadata_args=args)
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as responses, os.fdopen(write_fd, "wb") as messages:
        messages.write(b'{"id":2,"result":{"requirements":null}}\n'
                       b'{"id":3,"result":{"layers":[{"name":{"type":"user"},"config":{}}]}}\n')
        messages.flush()

        def record(command, **kw):
            calls.append(command)
            return SimpleNamespace(stdin=io.BytesIO(), stdout=responses, returncode=0,
                                   communicate=lambda **kw: (b"", b""), pid=987654321)

        def inventory(command, **kw):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, "[]", "")

        monkeypatch.setattr(preflight, "_stop_probe", lambda p: None)
        monkeypatch.setattr(subprocess, "Popen", record)
        monkeypatch.setattr(subprocess, "run", inventory)
        preflight._version(binary, env={}, timeout_s=1, metadata_args=args)
        preflight._hooks_list(binary, override="hooks={}", timeout_s=1, **options)
        messages.write(b'{"id":2,"result":{"requirements":null}}\n'
                       b'{"id":3,"result":{"layers":[{"name":{"type":"user"},"config":{}}]}}\n')
        messages.flush()
        isolation.codex_args(binary, **options)
    assert len(calls) == 4
    for command in calls:
        assert daemon.adapter.read_policy.filesystem() in command
        assert 'default_permissions="subfleet-read"' in command


def test_gate_rejects_changes_during_canary(daemon, state, monkeypatch):
    def change(*args):
        state.source.write_text("K7\t" + str(state.denied))
        return True

    monkeypatch.setattr(rp, "canary", change)
    with pytest.raises(AdapterError, match="read-policy-unavailable"):
        prepare(daemon, state)
    assert daemon.d._read_gate.report["probe"] == "failed"
    assert daemon.adapter.read_policy is None


def test_invalid_edit_during_backoff_reports_error(daemon, state, monkeypatch):
    g = daemon
    g.fake.fault = "error"
    with pytest.raises(AdapterError):
        prepare(g, state)
    state.source.write_text("K7\thidden-relative")
    gate = g.d._read_gate
    assert not gate.ready(state.config, str(g.binary), [])
    assert gate.report["probe"] == "error" and "next_try_at" not in gate.report
    status = {"read_policy": gate.report}
    monkeypatch.setattr(doctor, "Client", lambda *a, **k: SimpleNamespace(call=lambda *_: status))
    for text in (cli.format_status(status), doctor.render(doctor.check_read_policy(state.root))):
        assert "K7 line 1" in text and "hidden-" not in text
    assert not gate.ready(state.config, str(g.binary), [])
    assert len(g.events) == 2


def test_prior_transient_retry_ignores_unlaunched_policy_attempt(fleet, monkeypatch):
    d = fleet.d
    job = {"job_id": "nonexistent", "kind": "dispatch"}
    first = {"lane_id": "codex-1", "outcome_class": "transient", "outcome_detail": "",
             "model_requested": "astra", "evidence_json": "{}"}
    attempts = [first, dict(first, outcome_class="unknown", outcome_detail="read-policy-unavailable")]
    monkeypatch.setattr(d.store, "list_attempts", lambda *_: attempts)
    assert d._retry_pin(job)[2]["pinned_model"] == "astra"
    monkeypatch.setattr(d, "_pin_roster", lambda: [
        {"lane_id": "claude-nonexistent", "owner": "v2", "provider": "claude", "enabled": True}])
    assert not d._retry_pair_routable({"lane_id": "claude-nonexistent"}, "opus")


def test_broken_probe_argv_is_a_deferral(fleet, monkeypatch):
    from subfleet import scheduler
    monkeypatch.setattr(scheduler, "probe_required", lambda decision, job: bool(decision.chosen_lane))
    original = CodexAdapter.build_launch

    def broken(*args, **kw):
        launch = original(*args, **kw)
        return dataclasses.replace(launch, argv=tuple(a for a in launch.argv if not a.startswith(rp.FILESYSTEM)))

    monkeypatch.setattr(CodexAdapter, "build_launch", broken)
    d = fleet.d
    monkeypatch.setattr(d, "_await_probe", lambda *a: (True, None))
    job = d.dispatch("submit", fleet.harness.submit_args())["job_id"]
    d._admit()
    assert not fleet.calls and not d._probe_misses
    assert d.store.get_job(job)["state"] == "queued"
    assert not d.store.query("SELECT * FROM leases")
