"""D-READ-ROOT1: the read-only Codex permission profile (`subfleet.adapters.codex_profile`).

A read-only Codex attempt names every place its commands may read; real Codex
refuses the rest (tests/process/test_codex_read_profile.py runs it).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import types
from dataclasses import replace
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

from subfleet import dependencies
from subfleet.adapters import codex_profile
from subfleet.adapters.base import AdapterError
from subfleet.adapters.codex import CodexAdapter
from subfleet.contracts import Credential, JobSpec, Lane, LaneOwner, Sandbox
from subfleet.refusals import HANDLER_MESSAGES
from subfleet.review_publish import _package

MODEL = "gpt-6-astra"
FIXED = {":minimal": "read", ":slash_tmp": "none", ":tmpdir": "none"}
GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def _parse(args: list[str]) -> dict[str, str]:
    """The filesystem table as Codex reads it: the `-c` value parsed as TOML."""
    assert args[:3] == ["-c", 'default_permissions="subfleet_job"', "-c"]
    assert args[4:6] in ([], ["-c", "allow_login_shell=false"])
    key, _, value = args[3].partition("=")
    assert key == "permissions.subfleet_job.filesystem"
    return tomllib.loads(f"t = {value}")["t"]


def _argv_table(argv) -> dict[str, str]:
    index = argv.index('default_permissions="subfleet_job"')
    return _parse(list(argv[index - 1:index + 3]))


@pytest.fixture
def no_git(monkeypatch):
    """Keep an enclosing checkout's storage (the test may run inside one) out of the table."""
    monkeypatch.setattr(dependencies, "git_storage", lambda path, incomplete=None: [])


def _job(workdir: Path, prompt: Path, sandbox: Sandbox = Sandbox.READ_ONLY, **fields) -> JobSpec:
    job = JobSpec(
        request_id="codex-profile-test", kind="dispatch", workdir=str(workdir),
        prompt_path=str(prompt), task=None, tier=None, pinned_model=MODEL,
        pinned_lane="codex-9", sandbox=sandbox, out_path=None, name="profile-test",
    )
    return replace(job, **fields)


def _lane(home: Path) -> Lane:
    return Lane("codex-9", "codex", "codex:account-9", Credential("codex", str(home), "home"),
                str(home), LaneOwner.V2, False)


def _build(tmp_path: Path, job: JobSpec, guard: str | None = "hooks={}"):
    attempt = tmp_path / "attempt"
    prompt = Path(job.prompt_path)
    if not prompt.exists():
        prompt.write_bytes(b"Caller prompt.\n")
    adapter = CodexAdapter(codex_bin="/test/bin/codex")
    adapter.isolation_inspector = lambda *args, **kwargs: (
        {"requirements": None}, {"layers": [{"name": {"type": "user"}, "config": {}}]}, [])
    return attempt, adapter.build_launch(
        job, "job-nonexistent-0001/a1", attempt, _lane(tmp_path / "home"),
        {"CODEX_HOME": str(tmp_path / "home")}, MODEL, None, prompt, guard)


def test_the_profile_lists_the_job_folder_and_nothing_else(tmp_path, no_git):
    work = tmp_path / "work"
    work.mkdir()
    table = codex_profile.filesystem(str(work), toolchains=())
    assert table == {**FIXED, os.path.realpath(work): "read"}
    assert list(table)[:3] == list(FIXED)
    assert set(table.values()) <= {"read", "none"}


def test_a_linked_folder_is_listed_by_its_real_path(tmp_path, no_git):
    work = tmp_path / "work"
    work.mkdir()
    link = tmp_path / "link"
    link.symlink_to(work)
    table = codex_profile.filesystem(str(link), toolchains=())
    assert os.path.realpath(work) in table
    assert str(link) not in table


def test_review_root_extra_places_and_present_toolchains_are_listed(tmp_path, no_git):
    work, review, extra, toolchain = (tmp_path / name for name in ("work", "review", "extra", "toolchain"))
    for folder in (work, review, toolchain):
        folder.mkdir()
    table = codex_profile.filesystem(str(work), review_root=str(review), extra_read=[str(extra)],
                                     toolchains=(str(tmp_path / "absent"), str(toolchain)))
    assert table == {**FIXED, **{os.path.realpath(p): "read" for p in (work, review, toolchain, extra)}}


def test_a_linked_worktree_lists_the_storage_git_needs(tmp_path):
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not installed")
    env = {**os.environ, **GIT_ENV}
    repo, worktree = tmp_path / "repo", tmp_path / "wt"

    def run(*args, cwd=repo):
        subprocess.run([git, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
                       cwd=cwd, env=env, check=True, capture_output=True)
    repo.mkdir()
    run("init", "-q", "-b", "main")
    (repo / "f.txt").write_text("x\n")
    run("add", "f.txt")
    run("commit", "-q", "-m", "base")
    run("worktree", "add", "-q", "-b", "side", str(worktree))
    table = codex_profile.filesystem(str(worktree), toolchains=())
    assert table[os.path.realpath(worktree)] == "read"
    assert table[os.path.realpath(repo / ".git")] == "read"
    assert table[os.path.realpath(repo / ".git" / "worktrees" / "wt")] == "read"
    # The main checkout's files are not listed: only its storage.
    assert os.path.realpath(repo) not in table


def _repo_with_alternates(tmp_path: Path, target: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git" / "objects" / "info").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (repo / ".git" / "objects" / "info" / "alternates").write_text(f"{target}\n")
    return repo


def test_storage_a_job_folder_names_is_listed_but_never_the_home_folder(tmp_path, monkeypatch):
    """Alternates in a job's own `.git` add the object folder they name (git needs it);
    one naming the home folder, or a folder above it, refuses the launch."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    sibling = tmp_path / "sibling-objects"
    sibling.mkdir()
    table = codex_profile.filesystem(str(_repo_with_alternates(tmp_path / "a", sibling)), toolchains=())
    assert table[os.path.realpath(sibling)] == "read"
    with pytest.raises(AdapterError) as exc:
        codex_profile.filesystem(str(_repo_with_alternates(tmp_path / "b", home)), toolchains=())
    assert exc.value.reason == "codex-read-profile"


def test_homebrew_is_listed_by_its_program_folders_only():
    assert "/opt/homebrew" not in codex_profile.TOOLCHAIN_READ
    assert not {"/opt/homebrew/var", "/opt/homebrew/etc"} & set(codex_profile.TOOLCHAIN_READ)
    assert "/opt/homebrew/bin" in codex_profile.TOOLCHAIN_READ


@settings(max_examples=40, deadline=None)
@given(name=st.text(st.characters(blacklist_categories=("Cs", "Cc"), blacklist_characters='"\\/'),
                    min_size=1, max_size=16).filter(lambda n: n not in (".", "..")))
def test_any_printable_folder_name_round_trips_through_toml(name):
    base = tempfile.mkdtemp(prefix="profile-")
    try:
        work = Path(base) / name
        try:
            work.mkdir()
        except OSError:
            return  # a name the filesystem itself refuses
        real = os.path.realpath(work)
        table = codex_profile.filesystem(str(work), toolchains=())
        assert _parse(codex_profile.profile_args(str(work)))[real] == "read"
        assert tomllib.loads("t = " + codex_profile.toml_table(table))["t"] == table
    finally:
        shutil.rmtree(base)


@pytest.mark.parametrize("make", [
    pytest.param(lambda t: str(t / "absent"), id="missing-folder"),
    pytest.param(lambda t: "relative/work", id="relative"),
    pytest.param(lambda t: "/", id="root"),
    pytest.param(lambda t: str(_mkdir(t / "a\nb")), id="control-character"),
    pytest.param(lambda t: str(_mkdir(t / 'a"b')), id="quote"),
    pytest.param(lambda t: str(_mkdir(t / "a\\b")), id="backslash"),
])
def test_a_place_the_profile_cannot_carry_refuses_the_launch(tmp_path, no_git, make):
    """Fail closed: never a fallback to `--sandbox read-only`, and nothing written."""
    workdir = make(tmp_path)
    with pytest.raises(AdapterError) as exc:
        codex_profile.profile_args(workdir)
    assert exc.value.reason == "codex-read-profile"
    assert str(exc.value) == HANDLER_MESSAGES["codex-read-profile"][0]
    assert exc.value.fix == HANDLER_MESSAGES["codex-read-profile"][1]
    if workdir.startswith("/") and workdir != "/":
        attempt, prompt = tmp_path / "attempt", tmp_path / "prompt.md"
        prompt.write_bytes(b"Caller prompt.\n")
        with pytest.raises(AdapterError):
            CodexAdapter().build_launch(_job(Path(workdir), prompt), "job-nonexistent-0001/a1", attempt,
                                        _lane(tmp_path / "home"), {"CODEX_HOME": str(tmp_path / "home")},
                                        MODEL, None, prompt, None)
        assert not (attempt / "prompt.sent.md").exists()


@pytest.mark.parametrize("where", ["home", "above-home", "review-root-home"])
def test_a_job_folder_at_or_above_home_refuses_the_launch(tmp_path, no_git, monkeypatch, where):
    """Listing the home folder (or /Users) would list every private place under it."""
    home = tmp_path / "users" / "person"
    (home / "project").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    workdir = {"home": home, "above-home": home.parent, "review-root-home": home / "project"}[where]
    review = str(home) if where == "review-root-home" else None
    with pytest.raises(AdapterError) as exc:
        codex_profile.filesystem(str(workdir), review_root=review, toolchains=())
    assert exc.value.reason == "codex-read-profile"
    assert codex_profile.filesystem(str(home / "project"), toolchains=())[os.path.realpath(home / "project")] == "read"


@pytest.mark.parametrize("env_home", ["elsewhere", "relative", "unset"])
def test_the_accounts_own_home_is_protected_whatever_home_says(tmp_path, no_git, monkeypatch, env_home):
    """HOME may name another folder, a relative path or nothing: the passwd home stays protected,
    and a relative HOME does not turn the daemon's working folder into a home folder."""
    account = tmp_path / "users" / "person"
    (account / "project").mkdir(parents=True)
    monkeypatch.setattr(codex_profile.pwd, "getpwuid", lambda uid: types.SimpleNamespace(pw_dir=str(account)))
    work = tmp_path / "work"
    (work / "dummy").mkdir(parents=True)
    monkeypatch.chdir(work)
    if env_home == "unset":
        monkeypatch.delenv("HOME", raising=False)
    else:
        monkeypatch.setenv("HOME", {"elsewhere": str(tmp_path / "other"), "relative": "dummy"}[env_home])
    with pytest.raises(AdapterError):
        codex_profile.filesystem(str(account.parent), toolchains=())
    assert codex_profile.filesystem(str(work), toolchains=())[os.path.realpath(work)] == "read"
    assert codex_profile.filesystem(str(account / "project"), toolchains=())


def test_a_name_that_is_not_utf_8_refuses_the_launch(tmp_path, no_git):
    """APFS stores no such name, but another filesystem may: Python reads its byte as a
    lone surrogate, which neither TOML nor Codex can carry."""
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(AdapterError) as exc:
        codex_profile.filesystem(str(work), extra_read=[str(tmp_path / "a\udcff")], toolchains=())
    assert exc.value.reason == "codex-read-profile"


def _mkdir(path: Path) -> Path:
    path.mkdir()
    return path


def test_wrapper_places_name_the_wrappers_interpreter_and_package(tmp_path):
    places = codex_profile.wrapper_places(tmp_path / "attempt")
    for place in (str(tmp_path / "attempt" / "publish-bin"), sys.prefix, sys.base_prefix,
                  os.path.dirname(os.path.realpath(sys.executable)), _package()):
        assert place in places
    assert len(places) == len(set(places))


def test_a_read_only_launch_runs_under_the_profile(tmp_path, no_git):
    work = tmp_path / "work"
    work.mkdir()
    attempt, launch = _build(tmp_path, _job(work, tmp_path / "prompt.md"))
    assert "--sandbox" not in launch.argv
    table = _argv_table(launch.argv)
    assert {key: table[key] for key in FIXED} == FIXED
    assert table[os.path.realpath(work)] == "read"
    assert str(attempt / "publish-bin") not in table and os.path.realpath(attempt) not in table
    assert {name: launch.env_add[name] for name in GIT_ENV} == GIT_ENV
    assert launch.argv[launch.argv.index("allow_login_shell=false") - 1] == "-c"
    assert launch.notes["read_profile"] == "subfleet_job"
    assert launch.notes["sandbox"] == "read-only"


def test_a_writable_launch_keeps_its_sandbox_and_no_profile(tmp_path, no_git):
    work = tmp_path / "work"
    work.mkdir()
    _, launch = _build(tmp_path, _job(work, tmp_path / "prompt.md", Sandbox.WORKSPACE_WRITE))
    assert launch.argv[launch.argv.index("--sandbox") + 1] == "workspace-write"
    assert not any(value.startswith(("default_permissions=", "permissions.")) for value in launch.argv)
    assert not set(GIT_ENV) & set(launch.env_add)
    assert "allow_login_shell=false" not in launch.argv
    assert "read_profile" not in launch.notes


def test_a_read_only_review_reads_its_wrappers_and_isolated_root(tmp_path, no_git):
    work, review = tmp_path / "work", tmp_path / "review"
    work.mkdir()
    review.mkdir()
    job = _job(work, tmp_path / "prompt.md", task="review", isolated_review=True, review_root=str(review))
    attempt, launch = _build(tmp_path, job)
    table = _argv_table(launch.argv)
    for place in (work, review, attempt / "publish-bin"):
        assert table[os.path.realpath(place)] == "read"
    assert table[os.path.realpath(_package())] == "read"
    assert table[os.path.realpath(sys.prefix)] == "read"
    # The wrappers protect_launch writes run from a folder the profile lists.
    assert launch.env_add["PATH"].split(os.pathsep)[0] == str(attempt / "publish-bin")
    for tool in ("git", "gh"):
        shebang = (attempt / "publish-bin" / tool).read_text().splitlines()[0][2:]
        assert os.path.dirname(os.path.realpath(shebang)) in table


def test_a_non_isolated_review_root_is_not_listed(tmp_path, no_git):
    work, review = tmp_path / "work", tmp_path / "review"
    work.mkdir()
    review.mkdir()
    _, launch = _build(tmp_path, _job(work, tmp_path / "prompt.md", review_root=str(review)))
    assert os.path.realpath(review) not in _argv_table(launch.argv)


@pytest.mark.parametrize("sandbox", list(Sandbox))
def test_resume_keeps_the_same_reach(tmp_path, no_git, sandbox):
    work = tmp_path / "work"
    work.mkdir()
    prompt = tmp_path / "prompt.md"
    prompt.write_bytes(b"Continue.\n")
    launch = CodexAdapter().resume_launch(
        _job(work, prompt, sandbox), "job-nonexistent-0001/a2", tmp_path / "a2", _lane(tmp_path / "home"),
        {"CODEX_HOME": str(tmp_path / "home")}, "01991c18-2680-7000-8000-000000000001", prompt, "hooks={}")
    assert launch is not None
    if sandbox == Sandbox.READ_ONLY:
        assert "--sandbox" not in launch.argv
        assert _argv_table(launch.argv)[os.path.realpath(work)] == "read"
    else:
        assert launch.argv[launch.argv.index("--sandbox") + 1] == "workspace-write"
