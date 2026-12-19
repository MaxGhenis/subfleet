"""Fast, isolated unit tests for the thin native-subagent Subfleet (`subfleet.thin`)."""

from __future__ import annotations

import ast
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from subfleet import launch_env
from subfleet.policy import DEFAULT_POLICY_PATH, load_policy
from subfleet.thin.artifacts import (
    WorkspaceSession,
    capture_git_patch,
    list_saved_runs,
    prune_old_runs,
    write_run_artifacts,
)
from subfleet.thin.cli import main as sf_main
from subfleet.thin.env import ThinCodexHome, build_thin_env
from subfleet.thin.models import (
    ModelSpec,
    ThinLane,
    ThinRunRequest,
    ThinRunResult,
    resolve_default_sandbox,
    resolve_model_spec,
)
from subfleet.thin.router import ThinStateStore, load_lanes, rank_lanes
from subfleet.thin.runner import (
    build_agy_command,
    build_claude_command,
    build_codex_command,
    classify_failure,
    execute_thin_run,
    plan_thin_run,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _init_git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Thin Test")
    (path / "README.md").write_text("hello thin subfleet\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-q", "-m", "initial")
    return _git(path, "rev-parse", "HEAD").stdout.strip()


def _make_codex_lane_home(base: Path, name: str, *, access_token: str = "tok-v1", last_refresh: str = "2026-12-19T01:00:00Z") -> Path:
    home = base / name
    home.mkdir(parents=True, exist_ok=True)
    auth = {
        "last_refresh": last_refresh,
        "tokens": {"access_token": access_token, "refresh_token": "ref-1"},
    }
    auth_path = home / "auth.json"
    auth_path.write_text(json.dumps(auth), encoding="utf-8")
    os.chmod(auth_path, 0o600)
    (home / "config.toml").write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")
    return home


# ---------------------------------------------------------------------------
# 1. Model alias & routing resolution
# ---------------------------------------------------------------------------


def test_model_alias_resolution_across_all_three_providers():
    policy = load_policy(DEFAULT_POLICY_PATH)

    astra = resolve_model_spec(policy, model="astra")
    assert astra.provider == "codex"
    assert astra.model_id == "gpt-6-astra"
    assert astra.effort == "ultra"

    opus = resolve_model_spec(policy, model="opus")
    assert opus.provider == "claude"
    assert opus.model_id == "claude-opus-5-5"

    neon = resolve_model_spec(policy, model="neon")
    assert neon.provider == "agy"
    assert neon.model_id == "gemini-4-neon-high"
    assert neon.effort == "high"

    neon_x = resolve_model_spec(policy, model="neon-xhigh")
    assert neon_x.provider == "agy"
    assert neon_x.model_id == "gemini-4-neon-xhigh"
    assert neon_x.effort == "xhigh"

    # Hydrogen redirects to Helium per 2026-12-19 policy.
    hyd = resolve_model_spec(policy, model="hydrogen")
    assert hyd.provider == "agy"
    assert hyd.model_id == "gemini-helium-high"

    # Direct provider IDs pass through cleanly.
    direct = resolve_model_spec(policy, model="gpt-6.3-astra", effort="high")
    assert direct.provider == "codex"
    assert direct.model_id == "gpt-6.3-astra"
    assert direct.effort == "high"

    with pytest.raises(ValueError, match="unknown model"):
        resolve_model_spec(policy, model="not-a-real-model")


def test_task_tier_and_sandbox_defaults():
    policy = load_policy(DEFAULT_POLICY_PATH)
    spec = resolve_model_spec(policy, task="build", tier="hard")
    assert spec.provider == "codex"
    assert spec.alias == "astra"

    # Cross-family review: Claude caller routes to Codex reviewer.
    review = resolve_model_spec(policy, task="review", tier="hard", caller_family="claude")
    assert review.provider == "codex"

    assert resolve_default_sandbox() == "read-only"
    assert resolve_default_sandbox(task="review") == "read-only"
    assert resolve_default_sandbox(task="build") == "workspace-write"
    assert resolve_default_sandbox(write=True) == "workspace-write"
    assert resolve_default_sandbox(sandbox="danger-full-access") == "danger-full-access"


# ---------------------------------------------------------------------------
# 2. Shared cache reuse, credential scrubbing, and zero-bloat ThinCodexHome
# ---------------------------------------------------------------------------


def test_thin_env_reuses_shared_caches_and_scrubs_foreign_credentials():
    ambient = {
        "HOME": "/Users/tester",
        "PATH": "/usr/bin:/bin",
        "UV_CACHE_DIR": "/shared/uv-cache",
        "XDG_CACHE_HOME": "/shared/xdg-cache",
        "PIP_CACHE_DIR": "/shared/pip-cache",
        "VIRTUAL_ENV": "/repo/.venv",
        "CARGO_HOME": "/shared/cargo",
        "OPENAI_API_KEY": "sk-ambient-openai",
        "ANTHROPIC_API_KEY": "sk-ambient-anthropic",
        "CLAUDE_CODE_OAUTH_TOKEN": "ambient-claude-oauth",
        "GEMINI_API_KEY": "ambient-gemini-key",
        "CODEX_HOME": "/ambient/codex-home",
    }

    codex_env = build_thin_env(
        "codex",
        {"CODEX_HOME": "/tmp/sf-codex-1", "ANTHROPIC_API_KEY": "must-be-blocked"},
        base_env=ambient,
        ca_bundle="/etc/ssl/cert.pem",
    )
    assert codex_env["UV_CACHE_DIR"] == "/shared/uv-cache"
    assert codex_env["XDG_CACHE_HOME"] == "/shared/xdg-cache"
    assert codex_env["PIP_CACHE_DIR"] == "/shared/pip-cache"
    assert codex_env["VIRTUAL_ENV"] == "/repo/.venv"
    assert codex_env["CARGO_HOME"] == "/shared/cargo"
    assert codex_env["CODEX_HOME"] == "/tmp/sf-codex-1"
    assert codex_env["SSL_CERT_FILE"] == "/etc/ssl/cert.pem"
    for forbidden in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "GEMINI_API_KEY"):
        assert forbidden not in codex_env

    claude_env = build_thin_env(
        "claude",
        {"CLAUDE_CODE_OAUTH_TOKEN": "lane-oauth-tok", "OPENAI_API_KEY": "must-be-blocked"},
        base_env=ambient,
    )
    assert claude_env["CLAUDE_CODE_OAUTH_TOKEN"] == "lane-oauth-tok"
    assert claude_env["UV_CACHE_DIR"] == "/shared/uv-cache"
    assert "OPENAI_API_KEY" not in claude_env
    assert "ANTHROPIC_API_KEY" not in claude_env
    assert "CODEX_HOME" not in claude_env


def test_thin_codex_home_prevents_sqlite_bloat_and_syncs_refreshed_auth(tmp_path: Path):
    lane_home = _make_codex_lane_home(tmp_path, "codex-1", access_token="tok-v1", last_refresh="2026-12-19T01:00:00Z")

    # Case 1: Codex writes giant state files into ephemeral home, does NOT refresh auth.
    with ThinCodexHome(lane_home) as eph:
        assert eph != lane_home
        assert (eph / "auth.json").is_file()
        assert stat.S_IMODE((eph / "auth.json").stat().st_mode) == 0o600
        assert (eph / "config.toml").is_file()
        assert not (eph / "config.toml").is_symlink()
        # Mutating ephemeral config.toml must NEVER alter the persistent lane config.toml.
        (eph / "config.toml").write_text('model = "mutated"\n', encoding="utf-8")
        # Simulate multi-MB Codex state/history bloat written during a run.
        (eph / "thread_history_1.sqlite").write_bytes(b"X" * 256_000)
        (eph / "state_5.sqlite").write_bytes(b"Y" * 64_000)
        (eph / "sessions").mkdir()
        (eph / "sessions" / "rollout-1.jsonl").write_text("{}\n", encoding="utf-8")
        eph_path = eph

    assert not eph_path.exists()
    # Source lane home must have ZERO bloat files added and config.toml untouched!
    assert not (lane_home / "thread_history_1.sqlite").exists()
    assert not (lane_home / "state_5.sqlite").exists()
    assert not (lane_home / "sessions").exists()
    assert (lane_home / "config.toml").read_text(encoding="utf-8") == 'model = "gpt-6.3-astra"\n'
    assert json.loads((lane_home / "auth.json").read_text())["tokens"]["access_token"] == "tok-v1"

    # Case 2: Codex refreshes OAuth token with newer last_refresh -> atomically synced back.
    ctx = ThinCodexHome(lane_home)
    with ctx as eph:
        refreshed = {
            "last_refresh": "2026-12-19T06:00:00Z",
            "tokens": {"access_token": "tok-v2", "refresh_token": "ref-2"},
        }
        (eph / "auth.json").write_text(json.dumps(refreshed), encoding="utf-8")
    assert ctx.auth_synced is True
    synced = json.loads((lane_home / "auth.json").read_text())
    assert synced["tokens"]["access_token"] == "tok-v2"
    assert synced["last_refresh"] == "2026-12-19T06:00:00Z"

    # Case 3: Older/stale last_refresh must NEVER regress source auth.json.
    ctx_old = ThinCodexHome(lane_home)
    with ctx_old as eph:
        older = {
            "last_refresh": "2026-12-19T02:00:00Z",
            "tokens": {"access_token": "tok-stale", "refresh_token": "ref-old"},
        }
        (eph / "auth.json").write_text(json.dumps(older), encoding="utf-8")
    assert ctx_old.auth_synced is False
    assert json.loads((lane_home / "auth.json").read_text())["tokens"]["access_token"] == "tok-v2"


# ---------------------------------------------------------------------------
# 3. In-place default vs opt-in auto-cleaned --worktree & <100 KB artifacts
# ---------------------------------------------------------------------------


def test_workspace_session_in_place_reuses_workdir_and_venv(tmp_path: Path):
    repo = tmp_path / "repo"
    head = _init_git_repo(repo)
    venv_marker = repo / ".venv" / "marker.txt"
    venv_marker.parent.mkdir()
    venv_marker.write_text("existing-venv\n", encoding="utf-8")

    ws = WorkspaceSession(repo, worktree=False)
    with ws as info:
        assert info.worktree_used is False
        assert info.exec_dir == repo.resolve()
        assert info.head_before == head
        assert (info.exec_dir / ".venv" / "marker.txt").read_text() == "existing-venv\n"
    assert ws.worktree_cleaned is False

    wt_list = _git(repo, "worktree", "list", "--porcelain").stdout
    assert wt_list.count("worktree ") == 1


def test_workspace_session_opt_in_worktree_captures_patch_and_auto_cleans(tmp_path: Path):
    repo = tmp_path / "repo"
    head = _init_git_repo(repo)

    ws = WorkspaceSession(repo, worktree=True, keep_worktree=False)
    with ws as info:
        assert info.worktree_used is True
        assert info.exec_dir != repo.resolve()
        assert info.head_before == head
        wt_root = info.worktree_root
        assert wt_root is not None and wt_root.is_dir()

        # Modify tracked file AND add a brand-new untracked file inside the worktree.
        (info.exec_dir / "README.md").write_text("updated in worktree\n", encoding="utf-8")
        (info.exec_dir / "new_file.py").write_text("print('hi')\n", encoding="utf-8")
        patch_text, patch_bytes, truncated = capture_git_patch(
            info.exec_dir, base_ref=head, include_untracked=True
        )
        assert not truncated
        assert patch_bytes > 0
        assert "updated in worktree" in patch_text
        assert "new_file.py" in patch_text

    # Worktree is automatically removed on exit and main repo stays untouched!
    assert ws.worktree_cleaned is True
    assert wt_root is not None and not wt_root.exists()
    assert (repo / "README.md").read_text() == "hello thin subfleet\n"
    assert not (repo / "new_file.py").exists()
    wt_list = _git(repo, "worktree", "list", "--porcelain").stdout
    assert wt_list.count("worktree ") == 1


def test_artifacts_are_bounded_and_pruned(tmp_path: Path):
    repo = tmp_path / "repo"
    head = _init_git_repo(repo)
    # Create a >150 KB diff and verify capture_git_patch truncates cleanly under 64 KB with --stat banner.
    (repo / "README.md").write_text("line of data 1234567890\n" * 8000, encoding="utf-8")
    patch_text, total_bytes, truncated = capture_git_patch(repo, base_ref=head, max_bytes=32 * 1024)
    assert truncated is True
    assert total_bytes > 100_000
    assert len(patch_text.encode("utf-8")) <= 32 * 1024
    assert "Patch truncated" in patch_text
    assert "README.md" in patch_text

    runs_dir = tmp_path / "runs"
    out_md = tmp_path / "deliverable.md"
    for i in range(5):
        res = ThinRunResult(
            run_id=f"sf-20261219-00000{i}-aa{i}",
            status="ok",
            exit_code=0,
            provider="codex",
            model_alias="astra",
            model_id="gpt-6.3-astra",
            effort="ultra",
            lane_id="codex-1",
            account_key="codex:a@example.com",
            workdir=str(repo),
            sandbox="workspace-write",
            worktree_used=False,
            worktree_cleaned=False,
            head_before=head,
            head_after=head,
            duration_s=1.2,
            result_text=f"done {i}",
            patch_bytes=total_bytes,
            patch_truncated=truncated,
        )
        run_dir = write_run_artifacts(runs_dir, res, patch_text=patch_text, out_path=out_md, max_saved_runs=3)
        # Ensure individual run receipt bundle is strictly <100 KB.
        bundle_bytes = sum(p.stat().st_size for p in run_dir.iterdir() if p.is_file())
        assert bundle_bytes < 100 * 1024

    assert out_md.read_text() == "done 4\n"
    saved = list_saved_runs(runs_dir, limit=10)
    assert len(saved) == 3
    assert prune_old_runs(runs_dir, max_keep=2) == 1


# ---------------------------------------------------------------------------
# 4. Multi-account ranking, failover, and all 3 provider command builders
# ---------------------------------------------------------------------------


def test_lane_ranking_prefers_headroom_and_excludes_desktop_and_cooldowns(tmp_path: Path):
    store = ThinStateStore(tmp_path / "cache")
    now = 1_800_000_000.0
    store.record_headroom("codex-1", 0.30, now=now)
    store.record_headroom("codex-2", 0.90, now=now)
    store.record_headroom("codex-3", 0.95, now=now)
    store.record_cooldown("codex-3", "quota", 1800, now=now)

    lanes = [
        ThinLane("codex-1", "codex", "codex:a@example.com", "/tmp/c1", "home", home="/tmp/c1", enabled=True, desktop=False),
        ThinLane("codex-2", "codex", "codex:b@example.com", "/tmp/c2", "home", home="/tmp/c2", enabled=True, desktop=False),
        ThinLane("codex-3", "codex", "codex:c@example.com", "/tmp/c3", "home", home="/tmp/c3", enabled=True, desktop=False),
        ThinLane("codex-4", "codex", "codex:d@example.com", "/tmp/c4", "home", home="/tmp/c4", enabled=True, desktop=True),
        ThinLane("codex-5", "codex", "codex:e@example.com", "/tmp/c5", "home", home="/tmp/c5", enabled=False, desktop=False),
    ]
    model = ModelSpec(alias="astra", provider="codex", model_id="gpt-6.3-astra", effort="ultra")

    ranked = rank_lanes(lanes, model, state_store=store, now=now)
    assert [r.lane.lane_id for r in ranked] == ["codex-2", "codex-1"]

    # Desktop lane appears last only when explicitly allowed.
    ranked_with_desktop = rank_lanes(lanes, model, state_store=store, allow_desktop=True, now=now)
    assert [r.lane.lane_id for r in ranked_with_desktop] == ["codex-2", "codex-1", "codex-4"]

    # Exclusion skips codex-2.
    ranked_ex = rank_lanes(lanes, model, state_store=store, exclusions=("b@example.com",), now=now)
    assert [r.lane.lane_id for r in ranked_ex] == ["codex-1"]


def test_offline_scoped_closures_only_affect_matching_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from subfleet.thin import router as thin_router
    import subfleet.offline as offline_mod

    sf_home = tmp_path / "sf-home"
    sf_home.mkdir()
    fake_db = sf_home / "subfleet.db"
    fake_db.write_bytes(b"")

    class _FakeOffline:
        def __init__(self, root: Path | str) -> None:
            self.root = Path(root)

        @property
        def store_path(self) -> Path:
            return fake_db

        def status(self) -> dict[str, Any]:
            return {
                "readings": [
                    {
                        "lane_id": "claude-1",
                        "scope": "account",
                        "utilization": 0.25,
                        "observed_at": "2026-12-19T12:00:00Z",
                    }
                ],
                "closures": [
                    {
                        "lane_id": "claude-1",
                        "scope": "claude-fable-5-2",
                        "reason": "provider-limit",
                        "until_at": "2099-01-01T00:00:00Z",
                    },
                    {
                        "lane_id": "claude-2",
                        "scope": "account",
                        "reason": "operator-hold",
                        "until_at": "2099-01-01T00:00:00Z",
                    },
                ],
            }

    monkeypatch.setattr(offline_mod, "Offline", _FakeOffline)
    hr_opus, cl_opus = thin_router.read_offline_quota(sf_home, model_id="claude-opus-5-5", now=1_797_681_700.0)
    assert hr_opus["claude-1"] == 0.75
    assert "claude-1" not in cl_opus
    assert cl_opus["claude-2"][1] == "operator-hold"

    _, cl_fable = thin_router.read_offline_quota(sf_home, model_id="claude-fable-5-2", now=1_797_681_700.0)
    assert cl_fable["claude-1"][1] == "provider-limit"
    assert cl_fable["claude-2"][1] == "operator-hold"


def test_codex_failover_across_accounts_on_quota_limit(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    lanes_root = tmp_path / "lanes"
    h1 = _make_codex_lane_home(lanes_root, "codex-1")
    h2 = _make_codex_lane_home(lanes_root, "codex-2")

    lanes = [
        ThinLane("codex-1", "codex", "codex:first@example.com", str(h1), "home", home=str(h1)),
        ThinLane("codex-2", "codex", "codex:second@example.com", str(h2), "home", home=str(h2)),
    ]
    seen_homes: list[str] = []

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert "--ephemeral" in cmd
        assert 'history.persistence="none"' in cmd
        assert 'approval_policy="never"' in cmd
        env = kwargs["env"]
        seen_homes.append(env["CODEX_HOME"])
        # Ensure ephemeral home is NOT the persistent lane directory!
        assert env["CODEX_HOME"] not in (str(h1), str(h2))
        if len(seen_homes) == 1:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error: You hit your usage limit (HTTP/1.1 429)")
        out_idx = cmd.index("-o") + 1
        Path(cmd[out_idx]).write_text("Approved after failover!\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"type":"turn.completed"}\n', stderr="")

    cache_dir = tmp_path / "cache"
    req = ThinRunRequest(
        prompt="Review this repo",
        workdir=repo,
        model=ModelSpec("astra", "codex", "gpt-6.3-astra", "ultra"),
        sandbox="read-only",
    )
    res = execute_thin_run(
        req,
        subfleet_home=tmp_path / "sf-home",
        cache_dir=cache_dir,
        lanes=lanes,
        policy=load_policy(DEFAULT_POLICY_PATH),
        proc_runner=fake_runner,
    )

    assert res.status == "ok"
    assert res.exit_code == 0
    assert res.lane_id == "codex-2"
    assert res.result_text == "Approved after failover!"
    assert len(res.attempts) == 2
    assert res.attempts[0].lane_id == "codex-1"
    assert res.attempts[0].outcome == "quota"
    assert res.attempts[1].lane_id == "codex-2"
    assert res.attempts[1].outcome == "ok"

    # codex-1 must now be on cooldown in thin state!
    state = ThinStateStore(cache_dir).load()
    assert "codex-1" in state["cooldowns"]
    assert state["cooldowns"]["codex-1"]["reason"] == "quota"


def test_claude_launch_and_json_deliverable_parsing(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    lanes = [
        ThinLane("claude-2", "claude", "claude:max@policyengine.org", "claude-quota-max@policyengine.org", "keychain-token"),
    ]

    def fake_cred_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="oauth-secret-token\n", stderr="")

    captured: dict[str, Any] = {}

    def fake_proc(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["env"] = kwargs["env"]
        payload = {"type": "result", "is_error": False, "result": "Claude review complete."}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload) + "\n", stderr="")

    req = ThinRunRequest(
        prompt="Audit diff",
        workdir=repo,
        model=ModelSpec("opus", "claude", "claude-opus-5-5", "high"),
        sandbox="read-only",
    )
    res = execute_thin_run(
        req,
        subfleet_home=tmp_path / "sf-home",
        cache_dir=tmp_path / "cache",
        lanes=lanes,
        policy=load_policy(DEFAULT_POLICY_PATH),
        proc_runner=fake_proc,
        credential_runner=fake_cred_runner,
    )
    assert res.status == "ok"
    assert res.result_text == "Claude review complete."
    assert "--no-session-persistence" in captured["cmd"]
    assert "--permission-mode" in captured["cmd"]
    assert captured["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-secret-token"
    assert "ANTHROPIC_API_KEY" not in captured["env"]


def test_agy_launch_auto_cleans_conversation_even_on_error(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    calls: list[list[str]] = []

    def fake_proc(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if "conversations" in cmd and "clean" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="cleaned\n", stderr="")
        envelope = {
            "status": "SUCCESS",
            "conversation_id": "conv-abc-123",
            "response": "Neon audit looks solid.",
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(envelope) + "\n", stderr="")

    req = ThinRunRequest(
        prompt="Audit architecture",
        workdir=repo,
        model=ModelSpec("neon", "agy", "gemini-4-neon-high", "high"),
        sandbox="read-only",
    )
    res = execute_thin_run(
        req,
        subfleet_home=tmp_path / "sf-home",
        cache_dir=tmp_path / "cache",
        lanes=[ThinLane("agy-default", "agy", "agy:default", "agy-cli", "cli")],
        policy=load_policy(DEFAULT_POLICY_PATH),
        proc_runner=fake_proc,
    )
    assert res.status == "ok"
    assert res.result_text == "Neon audit looks solid."
    assert len(calls) == 2
    assert "--settings" in calls[0]
    assert calls[1][1:] == ["conversations", "clean", "-y", "conv-abc-123"]


def test_command_builders_and_failure_classifier():
    c_cmd = build_codex_command(
        codex_bin="codex",
        model=ModelSpec("astra", "codex", "gpt-6.3-astra", "ultra"),
        sandbox="workspace-write",
        exec_dir=Path("/repo"),
        last_message_path=Path("/tmp/last.md"),
    )
    assert "--ephemeral" in c_cmd
    assert "-s" in c_cmd and c_cmd[c_cmd.index("-s") + 1] == "workspace-write"

    cl_cmd = build_claude_command(
        claude_bin="claude",
        model=ModelSpec("opus", "claude", "claude-opus-5-5", "high"),
        sandbox="workspace-write",
    )
    assert "--no-session-persistence" in cl_cmd
    assert "--dangerously-skip-permissions" in cl_cmd

    a_cmd = build_agy_command(
        agy_bin="agy",
        model=ModelSpec("helium", "agy", "gemini-helium-high", "high"),
        sandbox="workspace-write",
        prompt="hi",
        timeout_s=120,
    )
    assert "--settings" not in a_cmd
    assert "--model" in a_cmd and a_cmd[a_cmd.index("--model") + 1] == "gemini-helium-high"

    assert classify_failure(1, "", "HTTP 429 too many requests") == "quota"
    assert classify_failure(1, "", "Incorrect API key provided") == "auth"
    assert classify_failure(1, "", "SyntaxError in user code") == "error"
    assert classify_failure(1, "You've hit your limit · resets 6:40pm (America/New_York)", "") == "quota"
    assert classify_failure(1, "You've hit your weekly limit · resets Dec 22 at 3am", "") == "quota"
    assert classify_failure(1, "Your AI credits balance is too low to continue.", "") == "quota"
    # Non-limit transient phrase and snake_case code identifiers must NOT trigger quota cooldowns.
    assert classify_failure(1, "Temporary slowdown (not your usage limit)", "") == "error"
    assert classify_failure(1, "AssertionError in test_rate_limit_event", "") == "error"
    assert classify_failure(1, "Selected model is at capacity", "") == "error"
    assert "--dangerously-skip-permissions" in a_cmd
    assert any(arg == "--print=hi" for arg in a_cmd)
    # Claude command carries CLAUDE_CODE_RETRY_WATCHDOG=0 and CLAUDE_CODE_EFFORT_LEVEL in --settings.
    assert cl_cmd.count("--settings") == 1
    cl_settings = json.loads(cl_cmd[cl_cmd.index("--settings") + 1])
    assert cl_settings["env"]["CLAUDE_CODE_RETRY_WATCHDOG"] == "0"
    assert cl_settings["env"]["CLAUDE_CODE_EFFORT_LEVEL"] == "high"
    # Codex command carries shell_environment_policy.experimental_use_profile=false (D-ENV3).
    assert "shell_environment_policy.experimental_use_profile=false" in c_cmd


# ---------------------------------------------------------------------------
# 5. CLI end-to-end: dry-run, lanes, status, detached run + wait
# ---------------------------------------------------------------------------


def test_cli_dry_run_lanes_status_and_detached_wait(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    sf_home = tmp_path / "sf-home"
    sf_home.mkdir()
    cache_dir = tmp_path / "cache"

    codex_home = _make_codex_lane_home(sf_home / "lanes", "codex-1")
    roster = [
        {
            "lane_id": "codex-1",
            "provider": "codex",
            "account_key": "codex:max@example.com",
            "credential_ref": str(codex_home),
            "credential_kind": "home",
            "home": str(codex_home),
            "enabled": True,
            "desktop": False,
        }
    ]
    (sf_home / "lanes.json").write_text(json.dumps(roster), encoding="utf-8")

    # 1. sf lanes --json
    rc = sf_main(["--subfleet-home", str(sf_home), "--cache-dir", str(cache_dir), "lanes", "--json"])
    assert rc == 0
    lanes_out = json.loads(capsys.readouterr().out)
    lane_ids = {r["lane_id"] for r in lanes_out["lanes"]}
    assert {"codex-1", "agy-default"} <= lane_ids

    # 2. sf run --dry-run
    rc = sf_main([
        "--subfleet-home", str(sf_home), "--cache-dir", str(cache_dir),
        "run", "-m", "astra", "-C", str(repo), "--dry-run", "Say hi",
    ])
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] is True
    assert plan["provider"] == "codex"
    assert plan["lane"] == "codex-1"
    assert plan["worktree"] is False

    # 3. sf run -d + sf wait using a tiny fake codex binary
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "out = args[args.index('-o') + 1]\n"
        "Path(out).write_text('Detached hello!\\n', encoding='utf-8')\n"
        "print('{\"type\":\"turn.completed\"}')\n",
        encoding="utf-8",
    )
    os.chmod(fake_codex, 0o755)
    monkeypatch.setenv("SF_CODEX_BIN", str(fake_codex))

    rc = sf_main([
        "--subfleet-home", str(sf_home), "--cache-dir", str(cache_dir),
        "run", "-m", "astra", "-C", str(repo), "-d", "--json", "Run detached",
    ])
    assert rc == 0
    started = json.loads(capsys.readouterr().out)
    run_id = started["run_id"]

    rc = sf_main([
        "--subfleet-home", str(sf_home), "--cache-dir", str(cache_dir),
        "wait", run_id, "--timeout", "15", "--json",
    ])
    assert rc == 0
    waited = json.loads(capsys.readouterr().out)
    assert waited["status"] == "ok"
    assert waited["lane_id"] == "codex-1"
    assert Path(waited["result_path"]).read_text().strip() == "Detached hello!"

    # 4. sf status --json
    rc = sf_main(["--subfleet-home", str(sf_home), "--cache-dir", str(cache_dir), "status", "--json"])
    assert rc == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["cache_bytes"] < 100 * 1024
    assert any(r["run_id"] == run_id for r in status_out["recent_runs"])


def test_thin_package_respects_launch_env_subfleet_name_invariant():
    """Ensure subfleet/thin never spells an unregistered SUBFLEET_* variable name."""
    known = (
        launch_env.ALLOWED_NAMES
        | launch_env.TEST_SESSION_NAMES
        | launch_env.LAUNCH_NAMES
        | launch_env.RETIRED_NAMES
        | launch_env.LOCAL_TOOL_NAMES
        | launch_env.HARNESS_NAMES
    )
    pattern = re.compile(r"SUBFLEET_[A-Z0-9_]*[A-Z0-9]", re.ASCII)
    thin_dir = Path(launch_env.__file__).resolve().parent / "thin"
    unknown: dict[str, set[str]] = {}
    for py_file in sorted(thin_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if pattern.fullmatch(node.value) and node.value not in known:
                    unknown.setdefault(node.value, set()).add(py_file.name)
    assert unknown == {}


# ---------------------------------------------------------------------------
# 6. Regression tests for review findings (P0-P3 hardening)
# ---------------------------------------------------------------------------


def test_thin_codex_home_fractional_iso_and_symlink_rejection(tmp_path: Path):
    lane_home = _make_codex_lane_home(
        tmp_path, "codex-frac", access_token="tok-v1", last_refresh="2026-12-19T06:00:00Z"
    )

    # Fractional second 500ms AFTER whole-second timestamp MUST sync (lexicographic '.' < 'Z' failed previously).
    ctx_frac = ThinCodexHome(lane_home)
    with ctx_frac as eph:
        (eph / "auth.json").write_text(
            json.dumps({
                "last_refresh": "2026-12-19T06:00:00.500000Z",
                "tokens": {"access_token": "tok-frac-newer", "refresh_token": "ref-new"},
            }),
            encoding="utf-8",
        )
    assert ctx_frac.auth_synced is True
    assert json.loads((lane_home / "auth.json").read_text())["tokens"]["access_token"] == "tok-frac-newer"

    # Whole-second timestamp 500ms BEFORE fractional timestamp must NOT regress source auth.json.
    ctx_older = ThinCodexHome(lane_home)
    with ctx_older as eph:
        (eph / "auth.json").write_text(
            json.dumps({
                "last_refresh": "2026-12-19T06:00:00Z",
                "tokens": {"access_token": "tok-older", "refresh_token": "ref-old"},
            }),
            encoding="utf-8",
        )
    assert ctx_older.auth_synced is False
    assert json.loads((lane_home / "auth.json").read_text())["tokens"]["access_token"] == "tok-frac-newer"

    # Symlinked ephemeral auth.json planted by a hostile child must NEVER be synced back.
    target = tmp_path / "external.json"
    target.write_text(
        json.dumps({
            "last_refresh": "2099-01-01T00:00:00Z",
            "tokens": {"access_token": "tok-symlink-attack", "refresh_token": "ref-evil"},
        }),
        encoding="utf-8",
    )
    ctx_sym = ThinCodexHome(lane_home)
    with ctx_sym as eph:
        (eph / "auth.json").unlink()
        os.symlink(target, eph / "auth.json")
    assert ctx_sym.auth_synced is False
    assert json.loads((lane_home / "auth.json").read_text())["tokens"]["access_token"] == "tok-frac-newer"


def test_real_offline_sqlite_reads_headroom_closures_and_auth_dead(tmp_path: Path):
    import sqlite3
    from subfleet.thin.router import read_offline_quota

    sf_home = tmp_path / "sf-home"
    sf_home.mkdir()
    db = sf_home / "state.sqlite3"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE lanes (lane_id TEXT PRIMARY KEY, enabled INTEGER, probe_status TEXT);
        CREATE TABLE readings (
            reading_id INTEGER PRIMARY KEY,
            lane_id TEXT,
            scope TEXT,
            window TEXT,
            utilization REAL,
            label TEXT,
            observed_at TEXT
        );
        CREATE TABLE closures (
            closure_id INTEGER PRIMARY KEY,
            lane_id TEXT,
            scope TEXT,
            reason TEXT,
            kind TEXT,
            until_at TEXT,
            released_at TEXT
        );
        INSERT INTO lanes VALUES ('codex-1', 1, 'ok');
        INSERT INTO lanes VALUES ('codex-2', 0, 'ok');
        INSERT INTO lanes VALUES ('claude-dead', 1, 'auth-dead');
        INSERT INTO readings VALUES (1, 'codex-1', 'account', 'seven_day', 0.40, 'provider', '2026-12-19T12:00:00Z');
        INSERT INTO closures VALUES (1, 'codex-3', 'account', 'operator-hold', 'hold', NULL, NULL);
        """
    )
    conn.commit()
    conn.close()

    hr, cl = read_offline_quota(sf_home, model_id="gpt-6.3-astra", now=1_797_681_700.0)
    assert hr["codex-1"] == 0.6
    assert cl["codex-2"][1] == "disabled"
    assert cl["claude-dead"][1] == "auth-dead"
    assert cl["codex-3"][1] == "operator-hold"


def test_claude_weekly_limit_json_envelope_fails_over_and_spawn_error_does_not_cooldown(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    lanes = [
        ThinLane("claude-1", "claude", "claude:a@example.com", "claude-quota-a@example.com", "keychain-token"),
        ThinLane("claude-2", "claude", "claude:b@example.com", "claude-quota-b@example.com", "keychain-token"),
    ]

    def fake_cred(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="oauth-tok\n", stderr="")

    calls = 0

    def fake_proc(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            envelope = {
                "type": "result",
                "is_error": True,
                "api_error_status": 429,
                "api_error": "usage_limit_reached",
                "api_error_type": "rate_limit_error",
                "result": "You've hit your weekly limit · resets Dec 22 at 3am (America/New_York)",
            }
            return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps(envelope) + "\n", stderr="")
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"type": "result", "is_error": False, "result": "Recovered on claude-2"}) + "\n",
            stderr="",
        )

    cache_dir = tmp_path / "cache"
    req = ThinRunRequest(
        prompt="Audit PR",
        workdir=repo,
        model=ModelSpec("opus", "claude", "claude-opus-5-5", "high"),
        sandbox="read-only",
    )
    res = execute_thin_run(
        req,
        subfleet_home=tmp_path / "sf-home",
        cache_dir=cache_dir,
        lanes=lanes,
        policy=load_policy(DEFAULT_POLICY_PATH),
        proc_runner=fake_proc,
        credential_runner=fake_cred,
    )
    assert res.status == "ok"
    assert res.lane_id == "claude-2"
    assert len(res.attempts) == 2
    assert res.attempts[0].outcome == "quota"
    assert "claude-1" in ThinStateStore(cache_dir).load()["cooldowns"]

    # Spawn FileNotFoundError (missing binary) must fail immediately WITHOUT cooling down healthy lanes!
    cache_spawn = tmp_path / "cache-spawn"

    def missing_bin(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("No such file or directory: 'claude'")

    res_missing = execute_thin_run(
        req,
        subfleet_home=tmp_path / "sf-home",
        cache_dir=cache_spawn,
        lanes=lanes,
        policy=load_policy(DEFAULT_POLICY_PATH),
        proc_runner=missing_bin,
        credential_runner=fake_cred,
    )
    assert res_missing.status == "failed"
    assert res_missing.exit_code == 127
    assert len(res_missing.attempts) == 1
    assert res_missing.attempts[0].outcome == "spawn_error"
    assert ThinStateStore(cache_spawn).load()["cooldowns"] == {}


def test_worktree_failover_resets_dirty_attempt_and_keep_worktree_preserves_index_and_path(tmp_path: Path):
    repo = tmp_path / "repo"
    head = _init_git_repo(repo)
    subdir = repo / "sub"
    subdir.mkdir()
    (subdir / "a.txt").write_text("sub\n", encoding="utf-8")
    _git(repo, "add", "sub/a.txt")
    _git(repo, "commit", "-q", "-m", "add subdir")

    lanes_root = tmp_path / "lanes"
    h1 = _make_codex_lane_home(lanes_root, "codex-1")
    h2 = _make_codex_lane_home(lanes_root, "codex-2")
    lanes = [
        ThinLane("codex-1", "codex", "codex:1@example.com", str(h1), "home", home=str(h1)),
        ThinLane("codex-2", "codex", "codex:2@example.com", str(h2), "home", home=str(h2)),
    ]
    attempt_num = 0

    def fake_codex(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal attempt_num
        attempt_num += 1
        cwd = Path(kwargs["cwd"])
        wt_root = cwd.parent
        if attempt_num == 1:
            (wt_root / "dirty_from_attempt1.txt").write_text("stale\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP/1.1 429 Too Many Requests")
        # Attempt 2 must see a cleanly reset worktree without attempt 1's untracked garbage!
        assert not (wt_root / "dirty_from_attempt1.txt").exists()
        # Create a root-level untracked file while exec_dir is nested subdir!
        (wt_root / "root_created.txt").write_text("from root\n", encoding="utf-8")
        out_idx = cmd.index("-o") + 1
        Path(cmd[out_idx]).write_text("Clean failover ok\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"type":"turn.completed"}\n', stderr="")

    req = ThinRunRequest(
        prompt="Edit",
        workdir=subdir,
        model=ModelSpec("astra", "codex", "gpt-6.3-astra", "ultra"),
        sandbox="workspace-write",
        worktree=True,
        keep_worktree=True,
    )
    res = execute_thin_run(
        req,
        subfleet_home=tmp_path / "sf-home",
        cache_dir=tmp_path / "cache",
        lanes=lanes,
        policy=load_policy(DEFAULT_POLICY_PATH),
        proc_runner=fake_codex,
    )
    assert res.status == "ok"
    assert res.worktree_path is not None
    kept = Path(res.worktree_path)
    assert kept.is_dir()
    assert res.patch_path is not None
    patch = Path(res.patch_path).read_text(encoding="utf-8")
    assert "root_created.txt" in patch
    # Kept worktree's git index must NOT have intent-to-add staged entry from capture_git_patch!
    status = _git(kept, "status", "--porcelain").stdout
    assert "?? root_created.txt" in status
    # Clean up kept worktree manually at end of test.
    _git(repo, "worktree", "remove", "--force", str(kept))


def test_cli_dry_run_beats_detach_and_wait_fails_fast_on_dead_child_and_unknown_task(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    sf_home = tmp_path / "sf-home"
    sf_home.mkdir()
    cache_dir = tmp_path / "cache"

    # 1. -d --dry-run must NOT spawn a detached process.
    rc = sf_main([
        "--subfleet-home", str(sf_home), "--cache-dir", str(cache_dir),
        "run", "-m", "neon", "-C", str(repo), "-d", "--dry-run", "Say hi",
    ])
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] is True
    assert not (cache_dir / "runs").exists()

    # 2. Unknown --task returns exit 2 cleanly (no KeyError traceback).
    rc = sf_main([
        "--subfleet-home", str(sf_home), "--cache-dir", str(cache_dir),
        "run", "--task", "totally-unknown-task", "-C", str(repo), "--json", "Hi",
    ])
    assert rc == 2
    err = json.loads(capsys.readouterr().out)
    assert err["status"] == "error"

    # 3. sf wait fails fast when detached PID is dead and receipt.json was never written.
    run_dir = cache_dir / "runs" / "sf-dead-child"
    run_dir.mkdir(parents=True)
    (run_dir / "detached.json").write_text(json.dumps({"run_id": "sf-dead-child", "pid": 999999}), encoding="utf-8")
    (run_dir / "detached.stderr").write_text("boom: startup failed\n", encoding="utf-8")
    rc = sf_main([
        "--subfleet-home", str(sf_home), "--cache-dir", str(cache_dir),
        "wait", "sf-dead-child", "--timeout", "60", "--json",
    ])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "failed"
    assert "boom: startup failed" in out["error"]


def test_load_lanes_supports_dict_wrapper_nested_credential_and_filters_v1(tmp_path: Path):
    sf_home = tmp_path / "sf-home"
    sf_home.mkdir()
    (sf_home / "lanes.json").write_text(
        json.dumps({
            "lanes": [
                {
                    "lane_id": "claude-v1",
                    "provider": "claude",
                    "owner": "v1",
                    "account_key": "claude:old@example.com",
                    "credential_kind": "keychain-token",
                    "credential_ref": "claude-quota-old@example.com",
                },
                {
                    "lane_id": "claude-v2",
                    "provider": "claude",
                    "owner": "v2",
                    "account_key": "claude:new@example.com",
                    "identity": "new@example.com",
                    "credential": {"kind": "keychain-token", "ref": "claude-quota-new@example.com"},
                },
            ]
        }),
        encoding="utf-8",
    )
    loaded = load_lanes(sf_home, include_agy=False)
    assert [ln.lane_id for ln in loaded] == ["claude-v2"]
    assert loaded[0].credential_ref == "claude-quota-new@example.com"
    assert loaded[0].identity == "new@example.com"


def test_probe_lane_live_uses_claude_probe_status_not_llm_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from subfleet.adapters.claude import ClaudeAdapter
    from subfleet.contracts import Reading, ReadingLabel
    from subfleet.thin.router import probe_lane_live

    called = {"probe_status": 0, "probe": 0}

    def fake_probe_status(self: Any, lane: Any, cred_env: Any) -> dict[str, Any]:
        called["probe_status"] += 1
        assert lane.label == "a@example.com"
        return {
            "status": "ok",
            "limit_reached": True,
            "readings": (
                Reading(
                    lane_id=lane.lane_id,
                    scope="account",
                    window="seven_day",
                    utilization=1.0,
                    resets_at=None,
                    label=ReadingLabel.PROVIDER,
                    source="oauth-usage",
                    observed_at="2026-12-19T12:00:00Z",
                ),
            ),
        }

    def forbidden_probe(self: Any, *args: Any, **kwargs: Any) -> Any:
        called["probe"] += 1
        raise AssertionError("probe_lane_live must call probe_status, not heavyweight LLM probe()")

    monkeypatch.setattr(ClaudeAdapter, "probe_status", fake_probe_status)
    monkeypatch.setattr(ClaudeAdapter, "probe", forbidden_probe)

    lane = ThinLane("claude-2", "claude", "claude:a@example.com", "claude-quota-a@example.com", "keychain-token")
    store = ThinStateStore(tmp_path / "cache")
    res = probe_lane_live(
        lane,
        state_store=store,
        credential_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="tok\n", stderr=""),
    )
    assert called == {"probe_status": 1, "probe": 0}
    assert res["status"] == "limited"
    assert res["headroom"] == 0.0
    assert "claude-2" in store.load()["cooldowns"]


# --- Regression tests for cross-family astra63 review (P1-1 through P3-17) ---


def test_worktree_preserved_on_truncated_patch_or_capture_failure_or_artifact_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from subfleet.thin import artifacts as thin_artifacts, runner as thin_runner

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    lanes_root = tmp_path / "lanes"
    h1 = _make_codex_lane_home(lanes_root, "codex-1")
    lanes = [ThinLane("codex-1", "codex", "codex:1@example.com", str(h1), "home", home=str(h1))]

    # 1. Large uncommitted diff (>64 KB) truncates patch -> worktree MUST be preserved for recovery.
    def big_diff_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cwd = Path(kwargs["cwd"])
        (cwd / "big.txt").write_text("X" * 100_000 + "\n", encoding="utf-8")
        out_idx = cmd.index("-o") + 1
        Path(cmd[out_idx]).write_text("Big edit done\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"type":"turn.completed"}\n', stderr="")

    req = ThinRunRequest(
        prompt="Big edit",
        workdir=repo,
        model=ModelSpec("astra", "codex", "gpt-6.3-astra", "low"),
        sandbox="workspace-write",
        worktree=True,
        keep_worktree=False,
    )
    res = execute_thin_run(
        req,
        subfleet_home=tmp_path / "sf-home",
        cache_dir=tmp_path / "cache-1",
        lanes=lanes,
        policy=load_policy(DEFAULT_POLICY_PATH),
        proc_runner=big_diff_runner,
    )
    assert res.status == "ok"
    assert res.patch_truncated is True
    assert res.worktree_cleaned is False
    assert res.worktree_preserved_reason == "patch_truncated"
    assert res.worktree_path is not None and Path(res.worktree_path).is_dir()
    assert (Path(res.worktree_path) / "big.txt").stat().st_size > 90_000
    _git(repo, "worktree", "remove", "--force", res.worktree_path)

    # 2. Failed patch capture -> worktree MUST be preserved.
    monkeypatch.setattr(
        thin_runner,
        "capture_git_patch_bytes",
        lambda *a, **kw: thin_artifacts.PatchCapture(b"", 0, False, ok=False, error="git diff boom"),
    )
    res_fail = execute_thin_run(
        req,
        subfleet_home=tmp_path / "sf-home",
        cache_dir=tmp_path / "cache-2",
        lanes=lanes,
        policy=load_policy(DEFAULT_POLICY_PATH),
        proc_runner=big_diff_runner,
    )
    assert res_fail.worktree_cleaned is False
    assert res_fail.worktree_preserved_reason is not None
    assert "patch_capture_failed" in res_fail.worktree_preserved_reason
    assert res_fail.worktree_path is not None and Path(res_fail.worktree_path).is_dir()
    _git(repo, "worktree", "remove", "--force", res_fail.worktree_path)

    # 3. Artifact staging failure -> worktree MUST be preserved (cleanup does not destroy it).
    created_wt: list[Path] = []
    orig_stage = thin_runner.stage_run_files

    def failing_stage(*a: Any, **kw: Any) -> Any:
        raise OSError("disk full during publish")

    def track_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        created_wt.append(Path(kwargs["cwd"]))
        return big_diff_runner(cmd, **kwargs)

    monkeypatch.setattr(thin_runner, "stage_run_files", failing_stage)
    with pytest.raises(OSError, match="disk full"):
        execute_thin_run(
            req,
            subfleet_home=tmp_path / "sf-home",
            cache_dir=tmp_path / "cache-3",
            lanes=lanes,
            policy=load_policy(DEFAULT_POLICY_PATH),
            proc_runner=track_runner,
        )
    monkeypatch.setattr(thin_runner, "stage_run_files", orig_stage)
    assert created_wt and created_wt[0].is_dir()
    _git(repo, "worktree", "remove", "--force", str(created_wt[0]))

    # 4. Git diff TimeoutExpired -> worktree MUST be preserved with recovery path in receipt.
    def timeout_capture(*a: Any, **kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=["git", "diff"], timeout=30)

    monkeypatch.setattr(thin_runner, "capture_git_patch_bytes", timeout_capture)
    res_to = execute_thin_run(
        req,
        subfleet_home=tmp_path / "sf-home",
        cache_dir=tmp_path / "cache-4",
        lanes=lanes,
        policy=load_policy(DEFAULT_POLICY_PATH),
        proc_runner=big_diff_runner,
    )
    assert res_to.worktree_cleaned is False
    assert res_to.worktree_path is not None and Path(res_to.worktree_path).is_dir()
    assert "patch_capture_failed" in (res_to.worktree_preserved_reason or "")
    _git(repo, "worktree", "remove", "--force", res_to.worktree_path)


def test_writable_in_place_disables_retry_on_dirty_repo_and_non_git_dir(tmp_path: Path):
    lanes_root = tmp_path / "lanes"
    h1 = _make_codex_lane_home(lanes_root, "codex-1")
    h2 = _make_codex_lane_home(lanes_root, "codex-2")
    lanes = [
        ThinLane("codex-1", "codex", "codex:1@example.com", str(h1), "home", home=str(h1)),
        ThinLane("codex-2", "codex", "codex:2@example.com", str(h2), "home", home=str(h2)),
    ]

    # 1. Initially dirty git repo (already-modified tracked file) must NOT replay on quota failure.
    repo = tmp_path / "dirty-repo"
    _init_git_repo(repo)
    (repo / "README.md").write_text("already dirty before run\n", encoding="utf-8")

    calls_dirty = 0

    def dirty_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls_dirty
        calls_dirty += 1
        (repo / "README.md").write_text("mutated further by attempt 1\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP/1.1 429 Too Many Requests")

    res_dirty = execute_thin_run(
        ThinRunRequest(
            prompt="Edit dirty repo",
            workdir=repo,
            model=ModelSpec("astra", "codex", "gpt-6.3-astra", "low"),
            sandbox="workspace-write",
            worktree=False,
        ),
        subfleet_home=tmp_path / "sf-home",
        cache_dir=tmp_path / "cache-dirty",
        lanes=lanes,
        policy=load_policy(DEFAULT_POLICY_PATH),
        proc_runner=dirty_runner,
    )
    assert calls_dirty == 1
    assert res_dirty.status == "failed"

    # 2. Writable non-git directory must NOT replay on quota failure.
    non_git = tmp_path / "plain-dir"
    non_git.mkdir()
    calls_plain = 0

    def plain_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls_plain
        calls_plain += 1
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP/1.1 429 Too Many Requests")

    res_plain = execute_thin_run(
        ThinRunRequest(
            prompt="Edit plain dir",
            workdir=non_git,
            model=ModelSpec("astra", "codex", "gpt-6.3-astra", "low"),
            sandbox="workspace-write",
            worktree=False,
        ),
        subfleet_home=tmp_path / "sf-home",
        cache_dir=tmp_path / "cache-plain",
        lanes=lanes,
        policy=load_policy(DEFAULT_POLICY_PATH),
        proc_runner=plain_runner,
    )
    assert calls_plain == 1
    assert res_plain.status == "failed"


def test_reset_worktree_detaches_without_moving_branch_and_aborts_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from subfleet.thin import runner as thin_runner
    from subfleet.thin.artifacts import reset_worktree

    repo = tmp_path / "repo"
    base_head = _init_git_repo(repo)
    _git(repo, "branch", "shared-feature")
    _git(repo, "checkout", "shared-feature")
    (repo / "feat.txt").write_text("branch work\n", encoding="utf-8")
    _git(repo, "add", "feat.txt")
    _git(repo, "commit", "-q", "-m", "shared commit")
    shared_head = _git(repo, "rev-parse", "shared-feature").stdout.strip()
    _git(repo, "checkout", "-")

    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "--detach", str(wt), base_head)
    # Simulate provider checking out a shared branch inside the worktree!
    _git(wt, "checkout", "shared-feature")
    assert reset_worktree(wt, base_head) is True
    # Shared branch ref MUST NOT have moved!
    assert _git(repo, "rev-parse", "shared-feature").stdout.strip() == shared_head
    assert _git(wt, "rev-parse", "HEAD").stdout.strip() == base_head
    _git(repo, "worktree", "remove", "--force", str(wt))

    # Failed reset_worktree MUST abort failover before starting attempt 2.
    lanes_root = tmp_path / "lanes"
    h1 = _make_codex_lane_home(lanes_root, "codex-1")
    h2 = _make_codex_lane_home(lanes_root, "codex-2")
    lanes = [
        ThinLane("codex-1", "codex", "codex:1@example.com", str(h1), "home", home=str(h1)),
        ThinLane("codex-2", "codex", "codex:2@example.com", str(h2), "home", home=str(h2)),
    ]
    calls = 0

    def quota_first(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP/1.1 429 Too Many Requests")

    monkeypatch.setattr(thin_runner, "reset_worktree", lambda *a, **kw: False)
    res = execute_thin_run(
        ThinRunRequest(
            prompt="Edit",
            workdir=repo,
            model=ModelSpec("astra", "codex", "gpt-6.3-astra", "low"),
            sandbox="workspace-write",
            worktree=True,
        ),
        subfleet_home=tmp_path / "sf-home",
        cache_dir=tmp_path / "cache",
        lanes=lanes,
        policy=load_policy(DEFAULT_POLICY_PATH),
        proc_runner=quota_first,
    )
    assert calls == 1
    assert res.status == "failed"
    assert "reset ephemeral worktree" in (res.error or "")


def test_codex_auth_sync_never_resurrects_deleted_or_unreadable_or_untimestamped_auth(tmp_path: Path):
    from subfleet.thin.env import _should_sync_auth

    initial = {"tokens": {"access_token": "tok-1"}, "last_refresh": "2026-12-19T06:00:00Z"}
    newer = {"tokens": {"access_token": "tok-2"}, "last_refresh": "2026-12-19T07:00:00Z"}
    untimestamped = {"tokens": {"access_token": "tok-3"}}

    # Deleted/missing/malformed source (None) must NEVER be recreated.
    assert _should_sync_auth(None, newer, initial_data=initial) is False
    # Untimestamped ephemeral token must NEVER overwrite persistent auth.
    assert _should_sync_auth(initial, untimestamped, initial_data=initial) is False
    assert _should_sync_auth({"tokens": {"access_token": "tok-1"}}, untimestamped) is False
    # Strictly newer timestamped token over valid live source syncs.
    assert _should_sync_auth(initial, newer, initial_data=initial) is True

    # End-to-end: operator logs out (deletes auth.json) while run is in flight -> must stay deleted!
    lane_home = tmp_path / "codex-logout"
    lane_home.mkdir()
    src_auth = lane_home / "auth.json"
    src_auth.write_text(json.dumps(initial), encoding="utf-8")
    with ThinCodexHome(lane_home) as eph:
        (eph / "auth.json").write_text(json.dumps(newer), encoding="utf-8")
        src_auth.unlink()
    assert not src_auth.exists()


def test_agy_read_only_uses_plan_mode_and_dry_run_shows_temp_worktree(tmp_path: Path):
    from subfleet.thin.runner import verify_agy_read_only_capable

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    ro_cmd = build_agy_command(
        agy_bin="agy",
        model=ModelSpec("neon", "agy", "gemini-4-neon-high", "high"),
        sandbox="read-only",
        prompt="Inspect",
        timeout_s=60,
    )
    assert "--mode" in ro_cmd and ro_cmd[ro_cmd.index("--mode") + 1] == "plan"
    assert "--sandbox" not in ro_cmd  # --sandbox breaks linked git worktree .git resolution
    assert "--settings" in ro_cmd
    assert "--dangerously-skip-permissions" not in ro_cmd

    # Capability check accepts CLI supporting --mode and --settings, rejects older binaries lacking them.
    assert verify_agy_read_only_capable(
        "agy",
        proc_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="--mode --settings", stderr=""),
    ) is True
    assert verify_agy_read_only_capable(
        "agy-old",
        proc_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="--print only", stderr=""),
    ) is False

    # Empty agy response with denied_actions must fail rather than reporting ok!
    lanes = [ThinLane("agy-default", "agy", "agy:default", "agy-cli", "cli")]
    res_empty = execute_thin_run(
        ThinRunRequest(
            prompt="Review",
            workdir=repo,
            model=ModelSpec("carbon", "agy", "gemini-4-carbon-high", "high"),
            sandbox="read-only",
        ),
        subfleet_home=tmp_path / "sf-home",
        cache_dir=tmp_path / "cache-empty",
        lanes=lanes,
        policy=load_policy(DEFAULT_POLICY_PATH),
        proc_runner=lambda cmd, **kw: subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"status": "SUCCESS", "response": "", "denied_actions": [{"action": "read_file"}]}) + "\n",
            stderr="",
        ),
    )
    assert res_empty.status == "failed"
    assert "empty response" in (res_empty.error or "")

    rw_cmd = build_agy_command(
        agy_bin="agy",
        model=ModelSpec("neon", "agy", "gemini-4-neon-high", "high"),
        sandbox="workspace-write",
        prompt="Edit",
        timeout_s=60,
    )
    assert "--mode" in rw_cmd and rw_cmd[rw_cmd.index("--mode") + 1] == "auto"
    assert "--dangerously-skip-permissions" in rw_cmd

    # Dry-run with --worktree must show <temp-worktree> in planned_exec_dir and Codex -C.
    h1 = _make_codex_lane_home(tmp_path / "lanes", "codex-1")
    lanes = [ThinLane("codex-1", "codex", "codex:1@example.com", str(h1), "home", home=str(h1))]
    plan = plan_thin_run(
        ThinRunRequest(
            prompt="Edit",
            workdir=repo,
            model=ModelSpec("astra", "codex", "gpt-6.3-astra", "low"),
            sandbox="workspace-write",
            worktree=True,
        ),
        subfleet_home=tmp_path / "sf-home",
        cache_dir=tmp_path / "cache",
        lanes=lanes,
    )
    assert plan["planned_exec_dir"] == "<temp-worktree>"
    assert plan["argv"][plan["argv"].index("-C") + 1] == "<temp-worktree>"
    assert plan["workdir"] == str(repo.resolve())


def test_codex_rejects_interrupted_turn_without_turn_completed_and_mcp_401_not_auth(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    h1 = _make_codex_lane_home(tmp_path / "lanes", "codex-1")
    lanes = [ThinLane("codex-1", "codex", "codex:1@example.com", str(h1), "home", home=str(h1))]

    # Exit 0 + leftover last.md WITHOUT turn.completed MUST NOT be reported as ok!
    def interrupted_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert "--json" in cmd
        out_idx = cmd.index("-o") + 1
        Path(cmd[out_idx]).write_text("Interim partial message\n", encoding="utf-8")
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout='{"type":"thread.started","thread_id":"t1"}\n{"type":"error","message":"stream disconnected"}\n',
            stderr="",
        )

    res = execute_thin_run(
        ThinRunRequest(
            prompt="Analyze",
            workdir=repo,
            model=ModelSpec("astra", "codex", "gpt-6.3-astra", "low"),
            sandbox="read-only",
        ),
        subfleet_home=tmp_path / "sf-home",
        cache_dir=tmp_path / "cache",
        lanes=lanes,
        policy=load_policy(DEFAULT_POLICY_PATH),
        proc_runner=interrupted_runner,
    )
    assert res.status == "failed"
    assert res.exit_code != 0
    assert "turn.completed" in (res.error or "") or "stream disconnected" in (res.error or "")

    # Unrelated MCP 401 unauthorized must NOT be classified as subscription auth failure!
    mcp_401 = "MCP server 'linear' failed: HTTP 401 Unauthorized from upstream tool"
    assert classify_failure(1, mcp_401, "") == "error"


def test_pins_never_bypass_disabled_operator_hold_desktop_or_latched_verdict(tmp_path: Path):
    import sqlite3

    sf_home = tmp_path / "sf-home"
    sf_home.mkdir()
    db = sf_home / "state.sqlite3"
    conn = sqlite3.connect(db)
    # Use the real production store schema columns (no invented lanes.probe_status column).
    conn.executescript(
        """
        CREATE TABLE lanes (
            lane_id TEXT PRIMARY KEY,
            provider TEXT,
            account_key TEXT,
            enabled INTEGER,
            desktop INTEGER,
            identity_status TEXT
        );
        CREATE TABLE readings (
            reading_id INTEGER PRIMARY KEY,
            lane_id TEXT,
            scope TEXT,
            window TEXT,
            utilization REAL,
            resets_at TEXT,
            label TEXT,
            observed_at TEXT
        );
        CREATE TABLE closures (
            closure_id INTEGER PRIMARY KEY,
            lane_id TEXT,
            scope TEXT,
            reason TEXT,
            until_at TEXT,
            released_at TEXT
        );
        CREATE TABLE events (
            event_id INTEGER PRIMARY KEY,
            kind TEXT,
            lane_id TEXT,
            data_json TEXT
        );
        INSERT INTO lanes VALUES ('codex-disabled', 'codex', 'codex:1', 0, 0, 'verified');
        INSERT INTO lanes VALUES ('codex-held', 'codex', 'codex:2', 1, 0, 'verified');
        INSERT INTO lanes VALUES ('codex-revoked', 'codex', 'codex:3', 1, 0, 'verified');
        INSERT INTO lanes VALUES ('codex-desktop', 'codex', 'codex:4', 1, 1, 'verified');
        INSERT INTO closures VALUES (1, 'codex-held', 'account', 'operator-hold', NULL, NULL);
        INSERT INTO events VALUES (1, 'timer.verdict', 'codex-revoked', '{"probe_status":"revoked","revoked_epoch":1}');
        """
    )
    conn.commit()
    conn.close()

    lanes = [
        ThinLane("codex-disabled", "codex", "codex:1", "/tmp/1", "home", enabled=True, desktop=False),
        ThinLane("codex-held", "codex", "codex:2", "/tmp/2", "home", enabled=True, desktop=False),
        ThinLane("codex-revoked", "codex", "codex:3", "/tmp/3", "home", enabled=True, desktop=False),
        ThinLane("codex-desktop", "codex", "codex:4", "/tmp/4", "home", enabled=True, desktop=True),
    ]
    model = ModelSpec("astra", "codex", "gpt-6.3-astra", "low")
    for blocked_id in ("codex-disabled", "codex-held", "codex-revoked", "codex-desktop"):
        ranked = rank_lanes(lanes, model, subfleet_home=sf_home, lane_pin=blocked_id, allow_desktop=False)
        assert ranked == [], f"pinning {blocked_id} must NOT bypass mandatory eligibility restriction"

    # Desktop lane becomes selectable only when allow_desktop=True.
    ranked_dt = rank_lanes(lanes, model, subfleet_home=sf_home, lane_pin="codex-desktop", allow_desktop=True)
    assert [r.lane.lane_id for r in ranked_dt] == ["codex-desktop"]


def test_thin_env_preserves_pytest_session_isolation_and_guards_personal_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from subfleet.home_paths import PYTEST_MARKER, PersonalPathRefused, under_pytest
    from subfleet.thin.router import default_thin_cache_dir, resolve_subfleet_home, resolve_thin_cache_dir

    # Child env built inside an active pytest session MUST keep under_pytest(env) == True!
    parent = dict(os.environ)
    parent[PYTEST_MARKER] = "1"
    for provider in ("codex", "claude", "agy"):
        child_env = build_thin_env(provider, {}, base_env=parent)
        assert under_pytest(child_env) is True, f"{provider} child env lost pytest isolation"

    # Personal paths via SF_CACHE_DIR, --cache-dir, or --subfleet-home MUST be refused under pytest.
    import pwd

    account_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    personal_cache = account_home / ".cache" / "subfleet-thin"
    monkeypatch.setenv("SF_CACHE_DIR", str(personal_cache))
    with pytest.raises(PersonalPathRefused):
        default_thin_cache_dir()
    with pytest.raises(PersonalPathRefused):
        resolve_thin_cache_dir(str(personal_cache))
    with pytest.raises(PersonalPathRefused):
        resolve_subfleet_home(str(account_home / ".subfleet"))


def test_offline_freshness_ttl_resets_at_and_scoped_probe_cache(tmp_path: Path):
    import sqlite3
    from subfleet.thin.router import read_offline_quota

    sf_home = tmp_path / "sf-home"
    sf_home.mkdir()
    db = sf_home / "state.sqlite3"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE lanes (lane_id TEXT PRIMARY KEY, enabled INTEGER);
        CREATE TABLE readings (
            reading_id INTEGER PRIMARY KEY,
            lane_id TEXT,
            scope TEXT,
            window TEXT,
            utilization REAL,
            resets_at TEXT,
            label TEXT,
            observed_at TEXT
        );
        CREATE TABLE closures (closure_id INTEGER PRIMARY KEY, lane_id TEXT, scope TEXT, reason TEXT, until_at TEXT, released_at TEXT);
        INSERT INTO lanes VALUES ('codex-fresh', 1);
        INSERT INTO lanes VALUES ('codex-stale', 1);
        INSERT INTO lanes VALUES ('codex-reset', 1);
        -- now = 2026-12-19T12:01:00Z (epoch 1797681660)
        INSERT INTO readings VALUES (1, 'codex-fresh', 'account', 'five_hour', 0.20, '2026-12-19T15:00:00Z', 'provider', '2026-12-19T12:00:00Z');
        -- 55 minutes old (> 120s READING_TTL_S) -> MUST be ignored!
        INSERT INTO readings VALUES (2, 'codex-stale', 'account', 'five_hour', 0.05, '2026-12-19T15:00:00Z', 'provider', '2026-12-19T11:06:00Z');
        -- resets_at already in the past -> MUST be ignored!
        INSERT INTO readings VALUES (3, 'codex-reset', 'account', 'five_hour', 0.01, '2026-12-19T12:00:30Z', 'provider', '2026-12-19T12:00:10Z');
        """
    )
    conn.commit()
    conn.close()

    now_ts = 1_797_681_660.0  # 2026-12-19T12:01:00Z
    hr, _ = read_offline_quota(sf_home, model_id="gpt-6.3-astra", now=now_ts)
    assert hr == {"codex-fresh": 0.8}

    # Scoped thin probe cache keeps opus vs sonnet model windows distinct.
    store = ThinStateStore(tmp_path / "cache")
    store.record_headroom(
        "claude-1",
        0.5,
        scopes={
            "account": {"headroom": 0.9, "resets_at": None},
            "claude-opus-5-5": {"headroom": 0.1, "resets_at": None},
            "claude-sonnet-5-5": {"headroom": 0.8, "resets_at": None},
        },
        now=now_ts,
    )
    lanes = [ThinLane("claude-1", "claude", "claude:a@example.com", "ref", "keychain-token")]
    r_opus = rank_lanes(lanes, ModelSpec("opus", "claude", "claude-opus-5-5", "high"), state_store=store, now=now_ts)
    r_sonnet = rank_lanes(lanes, ModelSpec("sonnet", "claude", "claude-sonnet-5-5", "high"), state_store=store, now=now_ts)
    assert r_opus[0].headroom == 0.1
    assert r_sonnet[0].headroom == 0.8


def test_detached_exclusive_run_dir_immutable_receipt_and_strict_size_budgets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from subfleet.thin import artifacts as thin_artifacts
    from subfleet.thin.artifacts import reserve_run_dir, write_run_artifacts
    from subfleet.thin.models import AttemptRecord, DEFAULT_MAX_RECEIPT_BYTES, ThinRunResult

    runs_dir = tmp_path / "runs"
    rid, rdir = reserve_run_dir(runs_dir, "sf-unique-1")
    assert rid == "sf-unique-1" and rdir.is_dir()
    with pytest.raises(FileExistsError):
        reserve_run_dir(runs_dir, "sf-unique-1")

    # Huge result (>100 KB) + huge errors across multiple attempts:
    # - --out receives FULL untruncated deliverable
    # - cached result.md <= 32 KB
    # - receipt.json <= 4 KB
    # - concurrent pruning failure MUST NOT fail publication or overwrite receipt.json!
    out_file = tmp_path / "full-out.md"
    huge_text = "A" * 80_000
    huge_err = "E" * 5_000
    res = ThinRunResult(
        run_id="sf-unique-1",
        status="ok",
        exit_code=0,
        provider="codex",
        model_alias="astra",
        model_id="gpt-6.3-astra",
        effort="high",
        lane_id="codex-1",
        account_key="codex:a",
        workdir=str(tmp_path),
        sandbox="read-only",
        worktree_used=False,
        worktree_cleaned=False,
        head_before=None,
        head_after=None,
        duration_s=1.2,
        result_text=huge_text,
        error=huge_err,
        attempts=[AttemptRecord("codex-1", "codex:a", 1, "quota", 0.5, huge_err) for _ in range(4)],
    )
    monkeypatch.setattr(thin_artifacts, "prune_old_runs", lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError("raced")))
    write_run_artifacts(runs_dir, res, out_path=out_file)
    assert out_file.read_text(encoding="utf-8") == huge_text + "\n"
    assert (rdir / "result.md").stat().st_size <= thin_artifacts.DEFAULT_MAX_RESULT_CACHE_BYTES
    assert (rdir / "receipt.json").stat().st_size <= DEFAULT_MAX_RECEIPT_BYTES
    assert json.loads((rdir / "receipt.json").read_text(encoding="utf-8"))["status"] == "ok"


def test_patch_capture_preserves_crlf_bytes_losslessly(tmp_path: Path):
    from subfleet.thin.artifacts import capture_git_patch_bytes

    repo = tmp_path / "repo-crlf"
    head = _init_git_repo(repo)
    (repo / "crlf.txt").write_bytes(b"line1\r\nline2\r\n")
    cap = capture_git_patch_bytes(repo, base_ref=head, include_untracked=True, preserve_index=True)
    assert cap.ok is True
    assert cap.truncated is False
    assert b"+line1\r\n+line2\r\n" in cap.data


def test_claude_builder_read_only_and_writable_watchdog_and_effort_invariants():
    for sandbox in ("read-only", "workspace-write", "danger-full-access"):
        for effort in ("low", "high", None):
            cmd = build_claude_command(
                claude_bin="claude",
                model=ModelSpec("opus", "claude", "claude-opus-5-5", effort),
                sandbox=sandbox,
            )
            assert cmd.count("--settings") == 1
            payload = json.loads(cmd[cmd.index("--settings") + 1])
            assert payload["env"]["CLAUDE_CODE_RETRY_WATCHDOG"] == "0"
            if effort is not None:
                assert payload["env"]["CLAUDE_CODE_EFFORT_LEVEL"] == effort
            if sandbox == "read-only":
                assert "--safe-mode" in cmd
                assert "--setting-sources" in cmd
                assert cmd[cmd.index("--setting-sources") + 1] == ""
                assert "--dangerously-skip-permissions" not in cmd
            else:
                assert "--dangerously-skip-permissions" in cmd


def test_carbon_r2_regression_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify all 8 items from Carbon r2 confirmation review."""
    import pwd
    import sqlite3
    from subfleet.home_paths import PersonalPathRefused
    from subfleet.thin import env as thin_env
    from subfleet.thin.artifacts import DEFAULT_MAX_DETACHED_STDERR_BYTES, trim_detached_stderr, write_run_artifacts
    from subfleet.thin.models import DEFAULT_MAX_RECEIPT_BYTES, ThinRunResult
    from subfleet.thin.router import resolve_artifacts_dir, resolve_thin_cache_dir

    # 1. Detached preserve_full_result keeps >32 KB deliverable intact in deliverable.md!
    runs_dir = tmp_path / "runs"
    huge_deliverable = "D" * 50_000
    res_det = ThinRunResult(
        run_id="sf-det-full",
        status="ok",
        exit_code=0,
        provider="codex",
        model_alias="astra",
        model_id="gpt-6.3-astra",
        effort="low",
        lane_id="codex-1",
        account_key="codex:1",
        workdir=str(tmp_path),
        sandbox="read-only",
        worktree_used=False,
        worktree_cleaned=False,
        worktree_preserved_reason="G" * 5000,
        head_before=None,
        head_after=None,
        duration_s=1.0,
        result_text=huge_deliverable,
    )
    rdir = write_run_artifacts(runs_dir, res_det, preserve_full_result=True)
    assert res_det.deliverable_path is not None
    assert Path(res_det.deliverable_path).read_text(encoding="utf-8") == huge_deliverable + "\n"
    assert (rdir / "receipt.json").stat().st_size <= DEFAULT_MAX_RECEIPT_BYTES

    # detached.stderr trimmed to <= 16 KB
    (rdir / "detached.stderr").write_bytes(b"X" * 40_000)
    trim_detached_stderr(rdir)
    assert (rdir / "detached.stderr").stat().st_size <= DEFAULT_MAX_DETACHED_STDERR_BYTES

    # 2. Custom-reason kind="operator-hold" and non-allowlisted credential_latched block pins!
    sf_home = tmp_path / "sf-home"
    sf_home.mkdir()
    conn = sqlite3.connect(sf_home / "state.sqlite3")
    conn.executescript(
        """
        CREATE TABLE lanes (lane_id TEXT PRIMARY KEY, provider TEXT, account_key TEXT, enabled INTEGER, desktop INTEGER, identity_status TEXT);
        CREATE TABLE readings (reading_id INTEGER PRIMARY KEY, lane_id TEXT, scope TEXT, window TEXT, utilization REAL, resets_at TEXT, label TEXT, observed_at TEXT);
        CREATE TABLE closures (closure_id INTEGER PRIMARY KEY, lane_id TEXT, scope TEXT, kind TEXT, reason TEXT, until_at TEXT, released_at TEXT);
        CREATE TABLE events (event_id INTEGER PRIMARY KEY, kind TEXT, lane_id TEXT, data_json TEXT);
        INSERT INTO lanes VALUES ('codex-custom-hold', 'codex', 'codex:h', 1, 0, 'verified');
        INSERT INTO lanes VALUES ('codex-custom-latch', 'codex', 'codex:l', 1, 0, 'verified');
        INSERT INTO closures VALUES (1, 'codex-custom-hold', 'account', 'operator-hold', 'maintenance window', NULL, NULL);
        INSERT INTO events VALUES (1, 'timer.verdict', 'codex-custom-latch', '{"probe_status":"custom-status","revoked_epoch":2}');
        """
    )
    conn.commit()
    conn.close()
    lanes_blk = [
        ThinLane("codex-custom-hold", "codex", "codex:h", "/tmp/h", "home"),
        ThinLane("codex-custom-latch", "codex", "codex:l", "/tmp/l", "home"),
    ]
    model = ModelSpec("astra", "codex", "gpt-6.3-astra", "low")
    assert rank_lanes(lanes_blk, model, subfleet_home=sf_home, lane_pin="codex-custom-hold") == []
    assert rank_lanes(lanes_blk, model, subfleet_home=sf_home, lane_pin="codex-custom-latch") == []

    # 3. AuthSyncError on successful Codex turn is surfaced in result.auth_sync_error!
    repo = tmp_path / "repo-sync"
    _init_git_repo(repo)
    h_sync = _make_codex_lane_home(tmp_path / "lanes-sync", "codex-1")

    def boom_sync(self: Any, *a: Any, **kw: Any) -> None:
        raise thin_env.AuthSyncError("readonly auth.lock")

    monkeypatch.setattr(thin_env.ThinCodexHome, "_maybe_sync_refreshed_auth", boom_sync)
    res_sync = execute_thin_run(
        ThinRunRequest(prompt="Hi", workdir=repo, model=model, sandbox="read-only"),
        subfleet_home=tmp_path / "empty-sf",
        cache_dir=tmp_path / "cache-sync",
        lanes=[ThinLane("codex-1", "codex", "codex:1", str(h_sync), "home", home=str(h_sync))],
        policy=load_policy(DEFAULT_POLICY_PATH),
        proc_runner=lambda cmd, **kw: (
            Path(cmd[cmd.index("-o") + 1]).write_text("OK\n", encoding="utf-8"),
            subprocess.CompletedProcess(cmd, 0, stdout='{"type":"turn.completed"}\n', stderr=""),
        )[1],
    )
    assert res_sync.status == "ok"
    assert "readonly auth.lock" in (res_sync.auth_sync_error or "")

    # 4. Multi-window probe cache preserves 7d window when 5h window resets!
    now_ts = 1_797_681_660.0
    store = ThinStateStore(tmp_path / "cache-win")
    store.record_headroom(
        "codex-w",
        0.2,
        windows=[
            {"scope": "account", "window": "five_hour", "headroom": 0.05, "resets_at": "2026-12-19T12:00:30Z"},
            {"scope": "account", "window": "seven_day", "headroom": 0.42, "resets_at": "2026-12-25T12:00:00Z"},
        ],
        now=now_ts,
    )
    ranked_w = rank_lanes(
        [ThinLane("codex-w", "codex", "codex:w", "/tmp/w", "home")],
        model,
        state_store=store,
        now=now_ts,
    )
    assert ranked_w[0].headroom == 0.42

    # 5. Path guards refuse --artifacts-dir, parent ~/.cache, and symlinks to ~/.cache/subfleet-thin!
    account_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    with pytest.raises(PersonalPathRefused):
        resolve_artifacts_dir(str(account_home / ".cache" / "subfleet-thin" / "runs"))
    with pytest.raises(PersonalPathRefused):
        resolve_thin_cache_dir(str(account_home / ".cache"))
    sym = tmp_path / "link-to-cache"
    sym.symlink_to(account_home / ".cache" / "subfleet-thin")
    with pytest.raises(PersonalPathRefused):
        resolve_thin_cache_dir(str(sym))


# ---------------------------------------------------------------------------
# 10. PR #477 safety: Codex single-use refresh token protection (daemon refusal
#     + full-run login lease) and host WRITE_STOP / sf pause / active-run gates
# ---------------------------------------------------------------------------


def _make_codex_runner(reply: str = "OK\n"):
    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        out_path = Path(cmd[cmd.index("-o") + 1])
        out_path.write_text(reply, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"type":"turn.completed"}\n', stderr="")

    return runner


def test_codex_refuses_daemon_owned_lanes_fail_closed_across_lock_socket_db_and_cross_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import shutil
    import socket
    import sqlite3
    import tempfile
    import subfleet.thin.router as thin_router
    from subfleet.client import Client
    from subfleet.thin.env import CODEX_LOGIN_LEASE_NAME
    from subfleet.thin.router import codex_lane_daemon_block_reason, is_subfleetd_active, rank_lanes_detailed

    policy = load_policy(DEFAULT_POLICY_PATH)
    model = ModelSpec("astra", "codex", "gpt-6.3-astra", "low")
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    sf_home = tmp_path / "sf-live"
    sf_home.mkdir()
    lane_home = _make_codex_lane_home(sf_home / "lanes", "codex-2")
    lane = ThinLane("codex-2", "codex", "codex:2", str(lane_home), "home", home=str(lane_home))

    # 1. Live daemon.lock (alive=True) refuses even under explicit --lane pin;
    #    never reads auth.json, never creates .sf-codex-login.lock, never spawns codex.
    (sf_home / "daemon.lock").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    monkeypatch.setattr(Client, "holder_report", lambda self, **kw: (os.getpid(), True, "running", "S"))
    active, why = is_subfleetd_active(sf_home)
    assert active is True and "holds" in (why or "")

    ranked, refusals = rank_lanes_detailed([lane], model, subfleet_home=sf_home, lane_pin="codex-2")
    assert ranked == []
    assert "codex-2" in refusals and "single-use refresh token" in refusals["codex-2"]

    spawned: list[list[str]] = []
    res = execute_thin_run(
        ThinRunRequest(prompt="Hi", workdir=repo, model=model, sandbox="read-only", lane_pin="codex-2"),
        subfleet_home=sf_home,
        cache_dir=tmp_path / "cache-1",
        lanes=[lane],
        policy=policy,
        proc_runner=lambda cmd, **kw: (spawned.append(cmd), _make_codex_runner()(cmd, **kw))[1],
    )
    assert res.status == "refused"
    assert res.exit_code == 2
    assert "single-use refresh token" in (res.error or "")
    assert spawned == []
    assert not (lane_home / CODEX_LOGIN_LEASE_NAME).exists()

    # Cross-home bypass attempt: --subfleet-home points at an empty dir while lane.home
    # (or a symlink to it) sits under sf_home/lanes/ where subfleetd is live -> STILL refused!
    empty_sf = tmp_path / "sf-decoy"
    empty_sf.mkdir()
    sym_home = tmp_path / "sym-codex-2"
    sym_home.symlink_to(lane_home)
    sym_lane = ThinLane("codex-2", "codex", "codex:2", str(sym_home), "home", home=str(sym_home))
    assert codex_lane_daemon_block_reason(sym_lane, empty_sf) is not None

    # Non-Codex providers (agy, claude) are NOT blocked by Codex daemon refusal.
    agy_lane = ThinLane("agy-default", "agy", "agy:default", "agy-cli", "cli")
    claude_lane = ThinLane("claude-1", "claude", "claude:1", "tok", "keychain-token")
    assert codex_lane_daemon_block_reason(agy_lane, sf_home) is None
    assert codex_lane_daemon_block_reason(claude_lane, sf_home) is None

    # 2. Unverifiable daemon.lock (alive=None) fails closed!
    monkeypatch.setattr(Client, "holder_report", lambda self, **kw: (None, None, "corrupt lock", None))
    active_u, why_u = is_subfleetd_active(sf_home)
    assert active_u is True and "unverifiable" in (why_u or "")
    assert codex_lane_daemon_block_reason(lane, sf_home) is not None

    # 3. Provably dead stale daemon.lock (alive=False) with no live socket -> allowed!
    monkeypatch.setattr(Client, "holder_report", lambda self, **kw: (999999, False, "gone", None))
    active_dead, _ = is_subfleetd_active(sf_home)
    assert active_dead is False
    assert codex_lane_daemon_block_reason(lane, sf_home) is None

    # 4. Active listening daemon.sock (even without daemon.lock!) fails closed!
    (sf_home / "daemon.lock").unlink()
    sock_root = Path(tempfile.mkdtemp(prefix="sf-sock-"))
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock_path = sock_root / "daemon.sock"
        srv.bind(str(sock_path))
        srv.listen(4)
        active_s, why_s = is_subfleetd_active(sock_root)
        assert active_s is True and "socket" in (why_s or "")
        sock_lane = ThinLane("codex-2", "codex", "codex:2", str(lane_home), "home", home=str(lane_home))
        assert codex_lane_daemon_block_reason(sock_lane, sock_root) is not None
    finally:
        srv.close()
        shutil.rmtree(sock_root, ignore_errors=True)

    # 5. Active attempt or lane slot lease in state.sqlite3 (even without daemon.lock)
    #    refuses that Codex lane while leaving unrelated Codex lanes usable!
    conn = sqlite3.connect(sf_home / "state.sqlite3")
    conn.executescript(
        """
        CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, lane_id TEXT, state TEXT);
        CREATE TABLE leases (lease_key TEXT PRIMARY KEY, holder TEXT);
        INSERT INTO attempts VALUES ('a1', 'codex-2', 'running');
        INSERT INTO leases VALUES ('lane:codex-3:slot:0', 'probe:1');
        """
    )
    conn.commit()
    conn.close()
    lane_3 = ThinLane("codex-3", "codex", "codex:3", str(tmp_path / "l3"), "home", home=str(tmp_path / "l3"))
    lane_4 = ThinLane("codex-4", "codex", "codex:4", str(tmp_path / "l4"), "home", home=str(tmp_path / "l4"))
    assert codex_lane_daemon_block_reason(lane, sf_home) is not None
    assert codex_lane_daemon_block_reason(lane_3, sf_home) is not None
    assert codex_lane_daemon_block_reason(lane_4, sf_home) is None

    # 6. TOCTOU defense: if subfleetd becomes active AFTER rank_lanes_detailed and BEFORE
    #    _execute_single_attempt, the pre-launch re-check still refuses fail-closed!
    sf_toctou = tmp_path / "sf-toctou"
    sf_toctou.mkdir()
    h_toctou = _make_codex_lane_home(sf_toctou / "lanes", "codex-9")
    lane_toctou = ThinLane("codex-9", "codex", "codex:9", str(h_toctou), "home", home=str(h_toctou))
    calls = {"n": 0}
    orig_check = thin_router.codex_lane_daemon_block_reason

    def flip_active(ln: ThinLane, root: Path | None, **kw: Any) -> str | None:
        calls["n"] += 1
        if calls["n"] == 1:
            return None  # rank_lanes_detailed sees daemon down
        return "refusing Codex lane codex-9: subfleetd started mid-launch"

    monkeypatch.setattr(thin_router, "codex_lane_daemon_block_reason", flip_active)
    import subfleet.thin.runner as thin_runner

    monkeypatch.setattr(thin_runner, "codex_lane_daemon_block_reason", flip_active)
    spawned_t: list[list[str]] = []
    res_t = execute_thin_run(
        ThinRunRequest(prompt="Hi", workdir=repo, model=model, sandbox="read-only"),
        subfleet_home=sf_toctou,
        cache_dir=tmp_path / "cache-toctou",
        lanes=[lane_toctou],
        policy=policy,
        proc_runner=lambda cmd, **kw: (spawned_t.append(cmd), _make_codex_runner()(cmd, **kw))[1],
    )
    assert res_t.status == "refused"
    assert res_t.exit_code == 2
    assert spawned_t == []
    assert res_t.attempts and res_t.attempts[0].outcome == "daemon_owned"
    assert not (h_toctou / CODEX_LOGIN_LEASE_NAME).exists()
    monkeypatch.setattr(thin_router, "codex_lane_daemon_block_reason", orig_check)


def test_thin_codex_home_login_lease_serializes_single_use_refresh_tokens_and_fails_over(tmp_path: Path):
    import threading
    import time
    from subfleet.thin.env import CodexLoginLeaseBusyError, is_codex_login_leased

    policy = load_policy(DEFAULT_POLICY_PATH)
    model = ModelSpec("astra", "codex", "gpt-6.3-astra", "low")
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    h1 = _make_codex_lane_home(tmp_path / "lanes", "codex-1", access_token="acc-1", last_refresh="2026-12-19T01:00:00Z")
    h2 = _make_codex_lane_home(tmp_path / "lanes", "codex-2", access_token="acc-2", last_refresh="2026-12-19T01:00:00Z")
    lane1 = ThinLane("codex-1", "codex", "codex:1", str(h1), "home", home=str(h1))
    lane2 = ThinLane("codex-2", "codex", "codex:2", str(h2), "home", home=str(h2))
    sf_home = tmp_path / "sf-standalone"
    sf_home.mkdir()

    # Non-mutating check before any lease exists must not create lock files.
    assert is_codex_login_leased(h1) is False
    assert not (h1 / ".sf-codex-login.lock").exists()

    # While Holder 1 holds codex-1's exclusive login lease:
    # - Holder 2 non-blocking immediately gets CodexLoginLeaseBusyError.
    # - Auto-routed execute_thin_run skips codex-1 (zero auth cooldown!) and runs on codex-2.
    # - Pinned execute_thin_run(--lane codex-1) returns status="busy" with zero auth cooldown.
    with ThinCodexHome(h1):
        assert is_codex_login_leased(h1) is True
        with pytest.raises(CodexLoginLeaseBusyError):
            with ThinCodexHome(h1):
                pass

        cache_auto = tmp_path / "cache-auto"
        res_auto = execute_thin_run(
            ThinRunRequest(prompt="Hi", workdir=repo, model=model, sandbox="read-only", max_failovers=0),
            subfleet_home=sf_home,
            cache_dir=cache_auto,
            lanes=[lane1, lane2],
            policy=policy,
            proc_runner=_make_codex_runner("FROM_CODEX_2\n"),
        )
        assert res_auto.status == "ok"
        assert res_auto.lane_id == "codex-2"
        # codex-1 must NOT have been penalized with an auth/quota cooldown.
        assert ThinStateStore(cache_auto).load().get("cooldowns", {}) == {}

        cache_pin = tmp_path / "cache-pin"
        res_pin = execute_thin_run(
            ThinRunRequest(prompt="Hi", workdir=repo, model=model, sandbox="read-only", lane_pin="codex-1"),
            subfleet_home=sf_home,
            cache_dir=cache_pin,
            lanes=[lane1, lane2],
            policy=policy,
            proc_runner=_make_codex_runner("SHOULD_NOT_RUN\n"),
        )
        assert res_pin.status == "busy"
        assert res_pin.exit_code == 2
        assert res_pin.attempts and res_pin.attempts[0].outcome == "lane_busy"
        assert ThinStateStore(cache_pin).load().get("cooldowns", {}) == {}

    assert is_codex_login_leased(h1) is False

    # Concurrent serialization proof: Holder 1 rotates single-use refresh token ref-1 -> ref-2
    # while Holder 2 waits on the login lease. Holder 2 MUST observe ref-2 (never stale ref-1).
    holder1_entered = threading.Event()
    holder2_seen_refresh: list[str] = []
    errors: list[BaseException] = []

    def holder1() -> None:
        try:
            with ThinCodexHome(h1) as eph:
                holder1_entered.set()
                time.sleep(0.15)
                rotated = {
                    "last_refresh": "2026-12-19T05:00:00Z",
                    "tokens": {"access_token": "acc-rotated", "refresh_token": "ref-2-single-use"},
                }
                (eph / "auth.json").write_text(json.dumps(rotated), encoding="utf-8")
        except BaseException as exc:
            errors.append(exc)

    def holder2() -> None:
        try:
            assert holder1_entered.wait(timeout=5.0)
            with ThinCodexHome(h1, lease_wait_s=5.0) as eph:
                seeded = json.loads((eph / "auth.json").read_text(encoding="utf-8"))
                holder2_seen_refresh.append(seeded["tokens"]["refresh_token"])
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=holder1)
    t2 = threading.Thread(target=holder2)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert errors == []
    assert holder2_seen_refresh == ["ref-2-single-use"]

    # Lease must also be released cleanly if __enter__ fails (missing auth.json).
    broken_home = tmp_path / "lanes" / "codex-broken"
    broken_home.mkdir(parents=True)
    with pytest.raises(FileNotFoundError):
        with ThinCodexHome(broken_home):
            pass
    assert is_codex_login_leased(broken_home) is False


def test_host_write_stop_central_pause_resume_and_active_run_visibility(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    from subfleet.thin.gates import list_active_runs, register_active_run

    policy = load_policy(DEFAULT_POLICY_PATH)
    model = ModelSpec("neon", "agy", "gemini-4-neon-high", "high")
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    sf_home = tmp_path / "sf-home"
    sf_home.mkdir()
    cache_dir = tmp_path / "cache"
    ws_file = tmp_path / "WRITE_STOP"
    monkeypatch.setenv("SF_WRITE_STOP_PATH", str(ws_file))

    # 1. WRITE_STOP active -> refuses foreground run AND detached sf run -d with exit_code=3,
    #    creating zero worktrees and leaving user --out untouched!
    ws_file.write_text("34.8 GB free (< 35.0 GB stop)\n", encoding="utf-8")
    out_file = tmp_path / "deliverable.md"
    out_file.write_text("KEEP_ME\n", encoding="utf-8")
    spawned: list[list[str]] = []
    res_ws = execute_thin_run(
        ThinRunRequest(
            prompt="Hi", workdir=repo, model=model, sandbox="read-only", worktree=True, out_path=out_file
        ),
        subfleet_home=sf_home,
        cache_dir=cache_dir,
        policy=policy,
        proc_runner=lambda cmd, **kw: (spawned.append(cmd), subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr=""))[1],
    )
    assert res_ws.status == "write_stop"
    assert res_ws.exit_code == 3
    assert "WRITE_STOP" in (res_ws.error or "")
    assert spawned == []
    assert out_file.read_text(encoding="utf-8") == "KEEP_ME\n"

    # Detached launch must also refuse immediately under WRITE_STOP without spawning a child.
    rc_det_ws = sf_main(
        [
            "--subfleet-home",
            str(sf_home),
            "--cache-dir",
            str(cache_dir),
            "run",
            "Hi",
            "-m",
            "neon",
            "-C",
            str(repo),
            "-d",
            "--json",
        ]
    )
    assert rc_det_ws == 3
    det_payload = json.loads(capsys.readouterr().out)
    assert det_payload["status"] == "write_stop"
    ws_file.unlink()

    # 2. Central `sf pause` / `sf status` / `sf resume` flow!
    rc_pause = sf_main(
        ["--subfleet-home", str(sf_home), "--cache-dir", str(cache_dir), "pause", "--reason", "fleet-ops hold", "--json"]
    )
    assert rc_pause == 0
    pause_out = json.loads(capsys.readouterr().out)
    assert pause_out["paused"] is True and pause_out["reason"] == "fleet-ops hold"

    res_paused = execute_thin_run(
        ThinRunRequest(prompt="Hi", workdir=repo, model=model, sandbox="read-only"),
        subfleet_home=sf_home,
        cache_dir=cache_dir,
        policy=policy,
        proc_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr=""),
    )
    assert res_paused.status == "paused"
    assert res_paused.exit_code == 3
    assert "fleet-ops hold" in (res_paused.error or "")

    rc_resume = sf_main(["--subfleet-home", str(sf_home), "--cache-dir", str(cache_dir), "resume", "--json"])
    assert rc_resume == 0
    assert json.loads(capsys.readouterr().out)["was_paused"] is True

    # 3. Live active-run visibility during execution + automatic cleanup + stale-PID reaping.
    observed_active: list[list[dict[str, Any]]] = []

    def observing_agy_runner(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        observed_active.append(list_active_runs(cache_dir))
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"status": "SUCCESS", "response": "VISIBLE OK"}),
            stderr="",
        )

    res_ok = execute_thin_run(
        ThinRunRequest(prompt="Hi", workdir=repo, model=model, sandbox="read-only"),
        subfleet_home=sf_home,
        cache_dir=cache_dir,
        policy=policy,
        proc_runner=observing_agy_runner,
    )
    assert res_ok.status == "ok"
    assert len(observed_active) == 1 and len(observed_active[0]) == 1
    live_entry = observed_active[0][0]
    assert live_entry["run_id"] == res_ok.run_id
    assert live_entry["lane_id"] == "agy-default"
    assert live_entry["pid"] == os.getpid()
    assert "account_key" not in live_entry
    # Cleaned up automatically on exit!
    assert list_active_runs(cache_dir) == []

    # Stale active marker with a dead PID is reaped cleanly by `sf status --json`.
    stale_marker = register_active_run(
        cache_dir,
        run_id="sf-stale-dead",
        provider="agy",
        model_alias="neon",
        model_id="gemini-4-neon-high",
        sandbox="read-only",
        workdir=str(repo),
        lane_id="agy-default",
        pid=999_999_999,
    )
    assert stale_marker.is_file()
    rc_st = sf_main(["--subfleet-home", str(sf_home), "--cache-dir", str(cache_dir), "status", "--json"])
    assert rc_st == 0
    st_data = json.loads(capsys.readouterr().out)
    assert st_data["active_runs"] == []
    assert st_data["gates"]["paused"] is False
    assert st_data["gates"]["write_stop_active"] is False
    assert not stale_marker.exists()


def test_sf_lanes_reports_daemon_owned_and_leased_codex_states(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    from subfleet.client import Client

    sf_home = tmp_path / "sf-lanes-view"
    sf_home.mkdir()
    h1 = _make_codex_lane_home(sf_home / "lanes", "codex-1")
    h2 = _make_codex_lane_home(sf_home / "lanes", "codex-2")
    (sf_home / "lanes.json").write_text(
        json.dumps(
            {
                "lanes": [
                    {"lane_id": "codex-1", "provider": "codex", "account_key": "codex:1", "home": str(h1), "owner": "v2"},
                    {"lane_id": "codex-2", "provider": "codex", "account_key": "codex:2", "home": str(h2), "owner": "v2"},
                ]
            }
        ),
        encoding="utf-8",
    )
    cache_dir = tmp_path / "cache-lanes"

    # Case A: subfleetd active -> sf lanes marks Codex lanes daemon_owned=True.
    (sf_home / "daemon.lock").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    monkeypatch.setattr(Client, "holder_report", lambda self, **kw: (os.getpid(), True, "running", "S"))
    rc = sf_main(["--subfleet-home", str(sf_home), "--cache-dir", str(cache_dir), "lanes", "--provider", "codex", "--json"])
    assert rc == 0
    rows = json.loads(capsys.readouterr().out)["lanes"]
    assert all(r["daemon_owned"] is True for r in rows)

    # Case B: subfleetd stopped + codex-1 login leased -> sf lanes shows codex-1 leased, codex-2 ready.
    (sf_home / "daemon.lock").unlink()
    with ThinCodexHome(h1):
        rc2 = sf_main(["--subfleet-home", str(sf_home), "--cache-dir", str(cache_dir), "lanes", "--provider", "codex", "--json"])
        assert rc2 == 0
        rows2 = {r["lane_id"]: r for r in json.loads(capsys.readouterr().out)["lanes"]}
        assert rows2["codex-1"]["daemon_owned"] is False
        assert rows2["codex-1"]["login_leased"] is True
        assert rows2["codex-2"]["login_leased"] is False


def test_carbon_r4_fail_closed_and_concurrency_regression_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import errno
    import fcntl
    import socket
    from subfleet.client import Client
    from subfleet.thin.env import CODEX_LOGIN_LEASE_NAME, is_codex_login_leased
    from subfleet.thin.gates import list_active_runs, register_active_run
    from subfleet.thin.router import codex_lane_daemon_block_reason, is_subfleetd_active

    policy = load_policy(DEFAULT_POLICY_PATH)
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    # P1-1a: daemon.sock probe fails closed on EPERM/EACCES (e.g. macOS Seatbelt) and path-too-long,
    # while still treating ECONNREFUSED as inactive.
    sock_home = tmp_path / "sf-sock-eperm"
    sock_home.mkdir()
    (sock_home / "daemon.sock").write_bytes(b"")

    class _FakeSock:
        def __init__(self, err: OSError) -> None:
            self._err = err

        def settimeout(self, _t: float) -> None:
            pass

        def connect(self, _addr: str) -> None:
            raise self._err

        def close(self) -> None:
            pass

    monkeypatch.setattr(socket, "socket", lambda *a, **kw: _FakeSock(PermissionError(errno.EPERM, "Seatbelt")))
    active_ep, why_ep = is_subfleetd_active(sock_home)
    assert active_ep is True and "could not be probed" in (why_ep or "")

    monkeypatch.setattr(socket, "socket", lambda *a, **kw: _FakeSock(ConnectionRefusedError(errno.ECONNREFUSED, "refused")))
    active_cr, _ = is_subfleetd_active(sock_home)
    assert active_cr is False
    monkeypatch.undo()

    # P1-1b: unreadable/corrupt state.sqlite3 fails closed for Codex lanes.
    bad_db_home = tmp_path / "sf-corrupt-db"
    bad_db_home.mkdir()
    (bad_db_home / "state.sqlite3").write_bytes(b"not a valid sqlite database")
    bad_lane = ThinLane("codex-2", "codex", "codex:2", str(tmp_path / "h"), "home")
    reason_db = codex_lane_daemon_block_reason(bad_lane, bad_db_home)
    assert reason_db is not None and "failing closed" in reason_db

    # P1-2: state_store.record_used() runs BEFORE proc_runner returns, spreading concurrent Claude runs!
    claude_cache = tmp_path / "cache-claude-spread"
    claude_lanes = [
        ThinLane("claude-1", "claude", "claude:1", "tok-1", "keychain-token"),
        ThinLane("claude-2", "claude", "claude:2", "tok-2", "keychain-token"),
    ]
    claude_model = ModelSpec("opus", "claude", "claude-opus-5-5", "high")
    second_pick_during_run: list[str] = []

    def claude_proc(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        # While claude-1 is still running, a concurrent caller ranking lanes must pick claude-2 first!
        ranked_now = rank_lanes(claude_lanes, claude_model, state_store=ThinStateStore(claude_cache))
        second_pick_during_run.append(ranked_now[0].lane.lane_id)
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"is_error": False, "result": "OK"}), stderr=""
        )

    res_c = execute_thin_run(
        ThinRunRequest(prompt="Hi", workdir=repo, model=claude_model, sandbox="read-only"),
        subfleet_home=tmp_path / "sf-empty-c",
        cache_dir=claude_cache,
        lanes=claude_lanes,
        policy=policy,
        proc_runner=claude_proc,
        credential_runner=lambda *a, **kw: subprocess.CompletedProcess(["agent-secret"], 0, stdout="tok\n", stderr=""),
    )
    assert res_c.status == "ok" and res_c.lane_id == "claude-1"
    assert second_pick_during_run == ["claude-2"]

    # P2-1: Reverse symlink (<live_sf>/lanes/codex-2 -> external_dir) + credential_kind != "home" STILL caught!
    live_sf = tmp_path / "sf-live-rev"
    (live_sf / "lanes").mkdir(parents=True)
    ext_dir = _make_codex_lane_home(tmp_path / "external", "codex-ext")
    rev_link = live_sf / "lanes" / "codex-2"
    rev_link.symlink_to(ext_dir)
    (live_sf / "daemon.lock").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    monkeypatch.setattr(Client, "holder_report", lambda self, **kw: (os.getpid(), True, "running", "S"))
    rev_lane = ThinLane("codex-2", "codex", "codex:2", str(rev_link), "custom-kind", home=None)
    assert codex_lane_daemon_block_reason(rev_lane, tmp_path / "sf-decoy-rev") is not None
    monkeypatch.undo()

    # P2-2: Concurrent LOCK_SH probe does not cause is_codex_login_leased to report True!
    h_sh = _make_codex_lane_home(tmp_path / "lanes-sh", "codex-sh")
    lease_file = h_sh / CODEX_LOGIN_LEASE_NAME
    fd = os.open(lease_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        assert is_codex_login_leased(h_sh) is False
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    # P2-3: In-loop `busy` and pre-loop `no_lane` NEVER clobber existing --out!
    codex_model = ModelSpec("astra", "codex", "gpt-6.3-astra", "low")
    out_busy = tmp_path / "keep-busy.md"
    out_busy.write_text("PRESERVE_ME\n", encoding="utf-8")
    lane_sh = ThinLane("codex-sh", "codex", "codex:sh", str(h_sh), "home", home=str(h_sh))
    with ThinCodexHome(h_sh):
        res_busy = execute_thin_run(
            ThinRunRequest(prompt="Hi", workdir=repo, model=codex_model, lane_pin="codex-sh", out_path=out_busy),
            subfleet_home=tmp_path / "sf-empty-b",
            cache_dir=tmp_path / "cache-busy",
            lanes=[lane_sh],
            policy=policy,
            proc_runner=_make_codex_runner(),
        )
    assert res_busy.status == "busy"
    assert out_busy.read_text(encoding="utf-8") == "PRESERVE_ME\n"

    res_nolane = execute_thin_run(
        ThinRunRequest(prompt="Hi", workdir=repo, model=codex_model, out_path=out_busy),
        subfleet_home=tmp_path / "sf-empty-n",
        cache_dir=tmp_path / "cache-nolane",
        lanes=[],
        policy=policy,
        proc_runner=_make_codex_runner(),
    )
    assert res_nolane.status == "no_lane"
    assert out_busy.read_text(encoding="utf-8") == "PRESERVE_ME\n"

    # P2-4 & P3-1b: Foreground WRITE_STOP performs ZERO disk writes under runs_dir,
    # while detached WRITE_STOP writes receipt.json; list_active_runs reaps finished runs even if PID alive.
    ws_path = tmp_path / "WS_ZERO_WRITE"
    ws_path.write_text("stop\n", encoding="utf-8")
    fg_cache = tmp_path / "cache-ws-fg"
    res_fg = execute_thin_run(
        ThinRunRequest(prompt="Hi", workdir=repo, model=ModelSpec("neon", "agy", "gemini-4-neon-high", "high")),
        subfleet_home=tmp_path / "sf-empty-ws",
        cache_dir=fg_cache,
        policy=policy,
        write_stop_path=ws_path,
        detached=False,
    )
    assert res_fg.status == "write_stop" and res_fg.exit_code == 3
    assert not (fg_cache / "runs").exists()

    det_cache = tmp_path / "cache-ws-det"
    res_det = execute_thin_run(
        ThinRunRequest(prompt="Hi", workdir=repo, model=ModelSpec("neon", "agy", "gemini-4-neon-high", "high"), run_id="sf-det-ws"),
        subfleet_home=tmp_path / "sf-empty-ws",
        cache_dir=det_cache,
        policy=policy,
        write_stop_path=ws_path,
        detached=True,
    )
    assert res_det.status == "write_stop" and (det_cache / "runs" / "sf-det-ws" / "receipt.json").is_file()

    # Active marker whose receipt.json is already published is reaped even if PID is alive (PID reuse guard).
    m_done = register_active_run(
        det_cache,
        run_id="sf-det-ws",
        provider="agy",
        model_alias="neon",
        model_id="gemini-4-neon-high",
        sandbox="read-only",
        workdir=str(repo),
        pid=os.getpid(),
    )
    assert m_done.is_file()
    assert list_active_runs(det_cache) == []
    assert not m_done.exists()

    # P3-1a: reset_worktree must NOT run when next failover candidate is skipped as lane_busy!
    import subfleet.thin.runner as thin_runner

    h_wt1 = _make_codex_lane_home(tmp_path / "lanes-wt", "codex-wt1")
    h_wt2 = _make_codex_lane_home(tmp_path / "lanes-wt", "codex-wt2")
    l_wt1 = ThinLane("codex-wt1", "codex", "codex:wt1", str(h_wt1), "home", home=str(h_wt1))
    l_wt2 = ThinLane("codex-wt2", "codex", "codex:wt2", str(h_wt2), "home", home=str(h_wt2))
    reset_calls: list[Path] = []
    orig_reset = thin_runner.reset_worktree
    monkeypatch.setattr(thin_runner, "reset_worktree", lambda p, h: (reset_calls.append(p), orig_reset(p, h))[1])

    def quota_fail(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 429 usage limit reached")

    with ThinCodexHome(h_wt2):
        res_wt = execute_thin_run(
            ThinRunRequest(prompt="Hi", workdir=repo, model=codex_model, sandbox="workspace-write", worktree=True),
            subfleet_home=tmp_path / "sf-empty-wt",
            cache_dir=tmp_path / "cache-wt-busy",
            lanes=[l_wt1, l_wt2],
            policy=policy,
            proc_runner=quota_fail,
        )
    assert res_wt.status == "failed"
    assert reset_calls == []
    assert [a.outcome for a in res_wt.attempts] == ["quota", "lane_busy"]


def test_carbon_r5_stat_eperm_fail_closed_failed_out_preservation_and_custom_artifacts_reap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import errno
    from subfleet.thin.gates import list_active_runs, register_active_run
    from subfleet.thin.router import _inspect_active_daemon_lanes, codex_lane_daemon_block_reason, is_subfleetd_active

    policy = load_policy(DEFAULT_POLICY_PATH)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    codex_model = ModelSpec("astra", "codex", "gpt-6.3-astra", "low")

    # 1. os.lstat EPERM on daemon.lock / daemon.sock fails closed in is_subfleetd_active
    #    (never silently returning False on Python 3.13+ Path.exists/os.path.lexists).
    sf_perm = tmp_path / "sf-perm"
    sf_perm.mkdir()
    orig_lstat = os.lstat

    def eperm_lock(p: Any, *a: Any, **kw: Any) -> Any:
        if Path(p).name == "daemon.lock":
            raise PermissionError(errno.EPERM, "Seatbelt lstat blocked")
        return orig_lstat(p, *a, **kw)

    monkeypatch.setattr(os, "lstat", eperm_lock)
    active_l, why_l = is_subfleetd_active(sf_perm)
    assert active_l is True and "failed closed" in (why_l or "")
    monkeypatch.undo()

    def eperm_sock(p: Any, *a: Any, **kw: Any) -> Any:
        if Path(p).name == "daemon.sock":
            raise PermissionError(errno.EPERM, "Seatbelt sock lstat blocked")
        return orig_lstat(p, *a, **kw)

    monkeypatch.setattr(os, "lstat", eperm_sock)
    active_s, why_s = is_subfleetd_active(sf_perm)
    assert active_s is True and "failed closed" in (why_s or "")
    monkeypatch.undo()

    # 2. os.stat EPERM on state.sqlite3 fails closed in _inspect_active_daemon_lanes & codex_lane_daemon_block_reason.
    orig_stat = os.stat

    def eperm_db(p: Any, *a: Any, **kw: Any) -> Any:
        if Path(p).name == "state.sqlite3":
            raise PermissionError(errno.EPERM, "Seatbelt stat blocked")
        return orig_stat(p, *a, **kw)

    monkeypatch.setattr(os, "stat", eperm_db)
    lanes_set, db_err = _inspect_active_daemon_lanes(sf_perm)
    assert lanes_set == set() and db_err is not None and "cannot be stated" in db_err
    lane_p = ThinLane("codex-p", "codex", "codex:p", str(tmp_path / "hp"), "home")
    assert codex_lane_daemon_block_reason(lane_p, sf_perm) is not None
    monkeypatch.undo()

    # 3. Failed run AFTER executing >=1 attempt must NEVER clobber an existing --out file!
    h_fail = _make_codex_lane_home(tmp_path / "lanes-fail-out", "codex-f")
    l_fail = ThinLane("codex-f", "codex", "codex:f", str(h_fail), "home", home=str(h_fail))
    out_existing = tmp_path / "prior-good-output.md"
    out_existing.write_text("PRIOR GOOD CONTENT\n", encoding="utf-8")
    res_fail = execute_thin_run(
        ThinRunRequest(prompt="Hi", workdir=repo, model=codex_model, out_path=out_existing),
        subfleet_home=tmp_path / "sf-empty-f",
        cache_dir=tmp_path / "cache-fail-out",
        lanes=[l_fail],
        policy=policy,
        proc_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 429 usage limit reached"),
    )
    assert res_fail.status == "failed" and len(res_fail.attempts) == 1
    assert out_existing.read_text(encoding="utf-8") == "PRIOR GOOD CONTENT\n"

    # 4. Custom --artifacts-dir active marker is reaped via recorded receipt_path even when PID is alive!
    custom_cache = tmp_path / "cache-custom-art"
    custom_runs = tmp_path / "external-artifacts"
    custom_receipt = custom_runs / "sf-custom-1" / "receipt.json"
    custom_receipt.parent.mkdir(parents=True)
    custom_receipt.write_text('{"status":"ok"}\n', encoding="utf-8")
    marker = register_active_run(
        custom_cache,
        run_id="sf-custom-1",
        provider="agy",
        model_alias="neon",
        model_id="gemini-4-neon-high",
        sandbox="read-only",
        workdir=str(repo),
        pid=os.getpid(),
        receipt_path=custom_receipt,
    )
    assert marker.is_file()
    assert list_active_runs(custom_cache) == []
    assert not marker.exists()


def test_opus_r2_token_safety_probe_lease_recovery_and_fail_closed_gates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    import errno
    import shutil
    import subfleet.thin.env as thin_env
    import subfleet.thin.router as thin_router
    import subfleet.thin.runner as thin_runner
    from subfleet.adapters.codex import CodexAdapter
    from subfleet.client import Client
    from subfleet.thin.env import (
        AuthSyncError,
        CODEX_LOGIN_LEASE_NAME,
        CodexLoginLeaseError,
        _parse_refresh_epoch,
        _should_sync_auth,
        is_codex_login_leased,
    )
    from subfleet.thin.gates import check_launch_gates, gate_status, list_active_runs, register_active_run
    from subfleet.thin.router import probe_lane_live, rank_lanes_detailed

    policy = load_policy(DEFAULT_POLICY_PATH)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    codex_model = ModelSpec("astra", "codex", "gpt-6.3-astra", "low")
    claude_model = ModelSpec("opus", "claude", "claude-opus-5-5", "high")

    # P1-1: probe_lane_live enforces daemon refusal + ThinCodexHome login lease for Codex,
    # and `sf lanes --probe` honors WRITE_STOP / sf pause!
    sf_probe = tmp_path / "sf-probe"
    sf_probe.mkdir()
    h_probe = _make_codex_lane_home(sf_probe / "lanes", "codex-2")
    lane_probe = ThinLane("codex-2", "codex", "codex:2", str(h_probe), "home", home=str(h_probe))
    seen_probe_homes: list[str] = []

    def fake_codex_probe(self: Any, contract_lane: Any, cred_env: Any) -> dict[str, Any]:
        seen_probe_homes.append(cred_env.get("CODEX_HOME", ""))
        assert is_codex_login_leased(h_probe) is True
        return {"status": "ok", "readings": (), "limit_reached": False}

    monkeypatch.setattr(CodexAdapter, "probe_status", fake_codex_probe)

    # (a) Daemon active -> refused without calling CodexAdapter.probe_status or creating lock.
    (sf_probe / "daemon.lock").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    monkeypatch.setattr(Client, "holder_report", lambda self, **kw: (os.getpid(), True, "running", "S"))
    p_daemon = probe_lane_live(lane_probe, subfleet_home=sf_probe)
    assert p_daemon["status"] == "daemon-owned"
    assert seen_probe_homes == []
    assert not (h_probe / CODEX_LOGIN_LEASE_NAME).exists()
    (sf_probe / "daemon.lock").unlink()

    # (b) Active sf run holds login lease -> probe returns busy without calling probe_status.
    with ThinCodexHome(h_probe):
        p_busy = probe_lane_live(lane_probe, subfleet_home=sf_probe)
        assert p_busy["status"] == "busy"
        assert seen_probe_homes == []

    # (c) Available lane -> probe runs inside leased ephemeral ThinCodexHome (NOT persistent home!).
    p_ok = probe_lane_live(lane_probe, subfleet_home=sf_probe)
    assert p_ok["status"] == "ok"
    assert len(seen_probe_homes) == 1 and Path(seen_probe_homes[0]).resolve() != h_probe.resolve()
    assert is_codex_login_leased(h_probe) is False

    # (d) `sf lanes --probe` refuses with exit code 3 under WRITE_STOP!
    ws_probe = tmp_path / "WS_PROBE"
    ws_probe.write_text("low disk\n", encoding="utf-8")
    monkeypatch.setenv("SF_WRITE_STOP_PATH", str(ws_probe))
    rc_probe_ws = sf_main(
        ["--subfleet-home", str(sf_probe), "--cache-dir", str(tmp_path / "c-probe"), "lanes", "--probe", "--json"]
    )
    assert rc_probe_ws == 3
    assert json.loads(capsys.readouterr().out)["status"] == "write_stop"
    ws_probe.unlink()
    monkeypatch.delenv("SF_WRITE_STOP_PATH", raising=False)

    # P1-2 & P2-6: 9-digit nanosecond RFC3339 timestamp + refresh_token rotation fallback +
    # recovery preservation when auth sync fails (both in source_home AND unwritable source_home fallback)
    # + auth-sync-failed cooldown!
    ts_ns = _parse_refresh_epoch("2026-12-19T06:00:00.123456789Z")
    assert ts_ns is not None and ts_ns > (_parse_refresh_epoch("2026-12-19T06:00:00Z") or 0)
    init_rt = {"last_refresh": "2026-12-19T01:00:00Z", "tokens": {"access_token": "a1", "refresh_token": "rt_1"}}
    rot_unparseable = {"last_refresh": "not-a-timestamp", "tokens": {"access_token": "a2", "refresh_token": "rt_2"}}
    assert _should_sync_auth(init_rt, rot_unparseable, initial_data=init_rt) is True

    # (a) Recovery inside source_home when auth.lock is a symlink (O_NOFOLLOW ELOOP).
    h_rec1 = _make_codex_lane_home(tmp_path / "lanes-rec1", "codex-r1")
    (h_rec1 / "auth.lock").symlink_to(tmp_path / "decoy-lock")
    ctx_r1 = ThinCodexHome(h_rec1)
    with pytest.raises(AuthSyncError, match="refreshed auth preserved at"):
        with ctx_r1 as eph:
            (eph / "auth.json").write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-12-19T09:00:00.987654321Z",
                        "tokens": {"access_token": "acc-new", "refresh_token": "rt_new_1"},
                    }
                ),
                encoding="utf-8",
            )
    assert ctx_r1.recovery_auth_path is not None and ctx_r1.recovery_auth_path.is_file()
    assert ctx_r1.recovery_auth_path.parent == h_rec1.resolve()
    assert stat.S_IMODE(ctx_r1.recovery_auth_path.stat().st_mode) == 0o600
    assert json.loads(ctx_r1.recovery_auth_path.read_text(encoding="utf-8"))["tokens"]["refresh_token"] == "rt_new_1"

    # (b) Recovery fallback in preserved ephemeral dir when BOTH auth.lock AND source_home write fail,
    #     discarding bloat files while keeping auth.json intact at mode 0600!
    h_rec2 = _make_codex_lane_home(tmp_path / "lanes-rec2", "codex-r2")
    (h_rec2 / "auth.lock").symlink_to(tmp_path / "decoy-lock-2")
    orig_atomic = thin_env._atomic_write_private_bytes

    def fail_recovery_write(target: Path, data: bytes, *, prefix: str) -> None:
        if target.parent == h_rec2.resolve():
            raise PermissionError(errno.EROFS, "read-only lane home")
        orig_atomic(target, data, prefix=prefix)

    monkeypatch.setattr(thin_env, "_atomic_write_private_bytes", fail_recovery_write)
    ctx_r2 = ThinCodexHome(h_rec2)
    with pytest.raises(AuthSyncError, match="refreshed auth preserved at"):
        with ctx_r2 as eph:
            (eph / "thread_history_1.sqlite").write_bytes(b"BLOAT")
            (eph / "auth.json").write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-12-19T09:00:00.123456789Z",
                        "tokens": {"access_token": "acc-new2", "refresh_token": "rt_new_2"},
                    }
                ),
                encoding="utf-8",
            )
    monkeypatch.setattr(thin_env, "_atomic_write_private_bytes", orig_atomic)
    assert ctx_r2.recovery_auth_path is not None and ctx_r2.recovery_auth_path.is_file()
    assert json.loads(ctx_r2.recovery_auth_path.read_text(encoding="utf-8"))["tokens"]["refresh_token"] == "rt_new_2"
    assert not (ctx_r2.recovery_auth_path.parent / "thread_history_1.sqlite").exists()
    shutil.rmtree(ctx_r2.recovery_auth_path.parent, ignore_errors=True)

    # (c) execute_thin_run cools the lane with "auth-sync-failed" on AuthSyncError (even when outcome == "ok").
    cache_sync_cd = tmp_path / "cache-sync-cd"
    res_sync_cd = execute_thin_run(
        ThinRunRequest(prompt="Hi", workdir=repo, model=codex_model),
        subfleet_home=tmp_path / "sf-empty-sc",
        cache_dir=cache_sync_cd,
        lanes=[ThinLane("codex-r1", "codex", "codex:r1", str(h_rec1), "home", home=str(h_rec1))],
        policy=policy,
        proc_runner=lambda cmd, **kw: (
            Path(kw["env"]["CODEX_HOME"]).joinpath("auth.json").write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-12-19T10:00:00.111222333Z",
                        "tokens": {"access_token": "acc-3", "refresh_token": "rt_3"},
                    }
                ),
                encoding="utf-8",
            ),
            _make_codex_runner("OK\n")(cmd, **kw),
        )[1],
    )
    assert res_sync_cd.status == "ok"
    assert "refreshed auth preserved at" in (res_sync_cd.auth_sync_error or "")
    cd_entry = ThinStateStore(cache_sync_cd).load()["cooldowns"].get("codex-r1")
    assert cd_entry is not None and cd_entry["reason"] == "auth-sync-failed"

    # P2-3: Local CodexLoginLeaseError (e.g. symlink/EPERM on .sf-codex-login.lock) refuses immediately
    #       with ZERO cooldowns and does NOT iterate/cool remaining Codex lanes!
    h_le1 = _make_codex_lane_home(tmp_path / "lanes-le", "codex-le1")
    h_le2 = _make_codex_lane_home(tmp_path / "lanes-le", "codex-le2")
    (h_le1 / CODEX_LOGIN_LEASE_NAME).symlink_to(tmp_path / "bad-lease")
    with pytest.raises(CodexLoginLeaseError):
        with ThinCodexHome(h_le1):
            pass
    cache_le = tmp_path / "cache-le"
    res_le = execute_thin_run(
        ThinRunRequest(prompt="Hi", workdir=repo, model=codex_model),
        subfleet_home=tmp_path / "sf-empty-le",
        cache_dir=cache_le,
        lanes=[
            ThinLane("codex-le1", "codex", "codex:le1", str(h_le1), "home", home=str(h_le1)),
            ThinLane("codex-le2", "codex", "codex:le2", str(h_le2), "home", home=str(h_le2)),
        ],
        policy=policy,
        proc_runner=_make_codex_runner("SHOULD_NOT_RUN\n"),
    )
    assert res_le.status == "refused" and res_le.exit_code == 2
    assert len(res_le.attempts) == 1 and res_le.attempts[0].outcome == "lease_error"
    assert ThinStateStore(cache_le).load().get("cooldowns", {}) == {}

    # P2-4: Corrupt/unreadable state.sqlite3 fails closed on Claude lanes too (even under --lane pin)!
    sf_corrupt_claude = tmp_path / "sf-corrupt-claude"
    sf_corrupt_claude.mkdir()
    (sf_corrupt_claude / "state.sqlite3").write_bytes(b"corrupted sqlite")
    cl_lane = ThinLane("claude-1", "claude", "claude:1", "tok-1", "keychain-token")
    ranked_c, refusals_c = rank_lanes_detailed([cl_lane], claude_model, subfleet_home=sf_corrupt_claude, lane_pin="claude-1")
    assert ranked_c == [] and "claude-1" in refusals_c and "offline-db-unreadable" in refusals_c["claude-1"]

    # P2-5: WRITE_STOP and PAUSED checks fail closed when os.lstat raises EPERM!
    orig_lstat = os.lstat

    def eperm_ws(p: Any, *a: Any, **kw: Any) -> Any:
        if Path(p).name == "WRITE_STOP":
            raise PermissionError(errno.EPERM, "Seatbelt lstat blocked")
        return orig_lstat(p, *a, **kw)

    monkeypatch.setattr(os, "lstat", eperm_ws)
    gk, gm = check_launch_gates(tmp_path / "c-perm-ws")
    assert gk == "write_stop" and "failed closed" in (gm or "")
    gs = gate_status(tmp_path / "c-perm-ws")
    assert gs["write_stop_active"] is True
    monkeypatch.setattr(os, "lstat", orig_lstat)

    def eperm_pause(p: Any, *a: Any, **kw: Any) -> Any:
        if Path(p).name == "PAUSED":
            raise PermissionError(errno.EPERM, "Seatbelt pause lstat blocked")
        return orig_lstat(p, *a, **kw)

    monkeypatch.setattr(os, "lstat", eperm_pause)
    gk2, gm2 = check_launch_gates(tmp_path / "c-perm-p")
    assert gk2 == "paused" and "failed closed" in (gm2 or "")
    monkeypatch.setattr(os, "lstat", orig_lstat)

    # P2-7: Post-lease daemon TOCTOU re-check releases .sf-codex-login.lock cleanly without spawning Codex!
    h_post = _make_codex_lane_home(tmp_path / "lanes-post", "codex-post")
    l_post = ThinLane("codex-post", "codex", "codex:post", str(h_post), "home", home=str(h_post))
    post_calls = {"n": 0}
    orig_block = thin_router.codex_lane_daemon_block_reason

    def block_after_lease(ln: ThinLane, root: Path | None, **kw: Any) -> str | None:
        post_calls["n"] += 1
        if post_calls["n"] <= 2:
            return None  # rank_lanes_detailed + pre-lease check see daemon down
        assert is_codex_login_leased(h_post) is True  # lease IS held on 3rd check!
        return "refusing Codex lane codex-post: subfleetd started after lease"

    monkeypatch.setattr(thin_router, "codex_lane_daemon_block_reason", block_after_lease)
    monkeypatch.setattr(thin_runner, "codex_lane_daemon_block_reason", block_after_lease)
    spawned_post: list[list[str]] = []
    res_post = execute_thin_run(
        ThinRunRequest(prompt="Hi", workdir=repo, model=codex_model),
        subfleet_home=tmp_path / "sf-empty-post",
        cache_dir=tmp_path / "cache-post",
        lanes=[l_post],
        policy=policy,
        proc_runner=lambda cmd, **kw: (spawned_post.append(cmd), _make_codex_runner()(cmd, **kw))[1],
    )
    monkeypatch.setattr(thin_router, "codex_lane_daemon_block_reason", orig_block)
    monkeypatch.setattr(thin_runner, "codex_lane_daemon_block_reason", orig_block)
    assert res_post.status == "refused" and spawned_post == []
    assert post_calls["n"] == 3
    assert is_codex_login_leased(h_post) is False  # lease cleanly released!

    # P2-8: Shared SF_CONTROL_DIR coordinates pause & active_runs across distinct --cache-dir sessions,
    #       and build_thin_env preserves SF_WRITE_STOP_PATH & SF_CONTROL_DIR!
    ctrl_dir = tmp_path / "shared-ctrl"
    cache_a = tmp_path / "cache-session-a"
    cache_b = tmp_path / "cache-session-b"
    monkeypatch.setenv("SF_CONTROL_DIR", str(ctrl_dir))
    assert sf_main(["--subfleet-home", str(sf_probe), "--cache-dir", str(cache_a), "pause", "--reason", "central"]) == 0
    capsys.readouterr()
    res_cross_pause = execute_thin_run(
        ThinRunRequest(prompt="Hi", workdir=repo, model=ModelSpec("neon", "agy", "gemini-4-neon-high", "high")),
        subfleet_home=sf_probe,
        cache_dir=cache_b,
        policy=policy,
    )
    assert res_cross_pause.status == "paused" and res_cross_pause.exit_code == 3
    assert sf_main(["--subfleet-home", str(sf_probe), "--cache-dir", str(cache_a), "resume"]) == 0
    capsys.readouterr()

    register_active_run(
        cache_b,
        run_id="sf-cross-vis",
        provider="agy",
        model_alias="neon",
        model_id="gemini-4-neon-high",
        sandbox="read-only",
        workdir=str(repo),
        pid=os.getpid(),
    )
    assert [r["run_id"] for r in list_active_runs(cache_a)] == ["sf-cross-vis"]
    monkeypatch.delenv("SF_CONTROL_DIR", raising=False)

    env_gates = build_thin_env(
        "agy",
        base_env={"SF_WRITE_STOP_PATH": "/tmp/ws", "SF_CONTROL_DIR": "/tmp/ctrl"},
    )
    assert env_gates["SF_WRITE_STOP_PATH"] == "/tmp/ws"
    assert env_gates["SF_CONTROL_DIR"] == "/tmp/ctrl"

    # P3: Synchronous --run-id under WRITE_STOP writes ZERO run directories, and gemini-pro/flash use explicit IDs.
    ws_sync = tmp_path / "WS_SYNC_RUNID"
    ws_sync.write_text("stop\n", encoding="utf-8")
    monkeypatch.setenv("SF_WRITE_STOP_PATH", str(ws_sync))
    c_sync = tmp_path / "cache-sync-runid"
    rc_sync = sf_main(
        [
            "--subfleet-home",
            str(sf_probe),
            "--cache-dir",
            str(c_sync),
            "run",
            "Hi",
            "-m",
            "neon",
            "-C",
            str(repo),
            "--run-id",
            "sf-must-not-create",
            "--json",
        ]
    )
    assert rc_sync == 3
    assert not (c_sync / "runs" / "sf-must-not-create").exists()
    monkeypatch.delenv("SF_WRITE_STOP_PATH", raising=False)
    assert resolve_model_spec(policy, model="gemini-pro").model_id == "gemini-4-neon-high"
    assert resolve_model_spec(policy, model="gemini-flash").model_id == "gemini-helium-high"
