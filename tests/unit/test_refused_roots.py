"""D-READ-ROOT1 (part 2): policy `read_root.refused_roots`, folders no non-Claude lane may work in or list."""

from __future__ import annotations

import json
import os
import types
from pathlib import Path

import pytest

from subfleet import dependencies, refused_roots
from subfleet.adapters import codex_profile
from subfleet.adapters.base import AdapterError
from subfleet.adapters.codex import CodexAdapter
from subfleet.daemon import Daemon
from subfleet.policy import DEFAULT_POLICY_PATH, PolicyError, load_policy
from subfleet.refusals import HANDLER_MESSAGES
from tests.unit.test_codex_profile import MODEL, _job, _lane, _repo_with_alternates


@pytest.fixture
def no_git(monkeypatch):
    monkeypatch.setattr(dependencies, "git_storage", lambda path, incomplete=None: [])


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """A home folder holding a refused folder, its sibling with a longer name, and a project."""
    home = tmp_path / "home"
    for name in ("private-notes/state", "private-notes-copies", "project"):
        (home / name).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(refused_roots.pwd, "getpwuid", lambda uid: types.SimpleNamespace(pw_dir=str(home)))
    return home


@pytest.mark.parametrize("root,ok", [
    ("/Users/someone/private-notes", True), ("~/private-notes", True), ("~/a/b", True),
    ("relative/path", False), ("~", False), ("~/", False), ("/", False), ("//", False),
    ("~/a/../b", False), ("/a/\nb", False), ("", False), (None, False), (["~/a"], False),
    ("~someone/a", False),
])
def test_valid_roots(root, ok):
    assert refused_roots.valid(root) is ok


def _policy_with(tmp_path: Path, section) -> Path:
    raw = json.loads(DEFAULT_POLICY_PATH.read_bytes())
    raw["read_root"] = section
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(raw))
    return path


def test_the_default_policy_refuses_no_root():
    assert refused_roots.roots(load_policy(DEFAULT_POLICY_PATH)) == ()


def test_a_policy_lists_its_refused_roots(tmp_path):
    loaded = load_policy(_policy_with(tmp_path, {"refused_roots": ["~/private-notes", "/srv/held"]}))
    assert refused_roots.roots(loaded) == ("~/private-notes", "/srv/held")


@pytest.mark.parametrize("section,key", [
    ([], "read_root"), ({"refused_roots": "~/a"}, "read_root.refused_roots"),
    ({"refused_roots": ["~/a", "relative"]}, "read_root.refused_roots[1]"),
    ({"refused_roots": ["/"]}, "read_root.refused_roots[0]"),
])
def test_an_invalid_section_names_its_key(tmp_path, section, key):
    with pytest.raises(PolicyError) as caught:
        load_policy(_policy_with(tmp_path, section))
    assert caught.value.key == key


@pytest.mark.parametrize("place,hit", [
    ("private-notes", True), ("private-notes/state", True), (".", True),      # at, under, holds
    ("project", False), ("private-notes-copies", False),                       # beside, longer name
])
def test_at_under_or_holding_a_refused_root(tree, place, hit):
    path = os.path.normpath(tree / place)
    assert refused_roots.touches(path, ["~/private-notes"]) is hit
    assert refused_roots.touches(path, [str(tree / "private-notes")]) is hit


def test_other_spellings_of_a_refused_folder_still_match(tree, tmp_path):
    """A link to it, another case, and the /System/Volumes/Data firmlink spelling."""
    link = tmp_path / "link-to-notes"
    link.symlink_to(tree / "private-notes")
    roots = ["~/private-notes"]
    assert refused_roots.touches(str(link), roots)
    assert refused_roots.touches(str(link / "state"), roots)
    assert refused_roots.touches(str(tree / "PRIVATE-NOTES" / "state"), roots)
    assert refused_roots.touches("/System/Volumes/Data" + os.path.realpath(tree / "private-notes"), roots)
    # A link that names the refused folder as the root does not free its contents either.
    assert refused_roots.touches(str(tree / "private-notes" / "state"), [str(link)])


def test_a_root_that_does_not_exist_still_refuses_by_its_text(tree):
    roots = ["~/not-made-yet"]
    assert refused_roots.touches(str(tree / "not-made-yet" / "x"), roots)
    assert refused_roots.touches(str(tree), roots)                    # the home folder holds it
    assert not refused_roots.touches(str(tree / "project"), roots)


def test_refuse_places_raises_the_refused_root_refusal(tree):
    refused_roots.refuse_places([None, str(tree / "project")], ["~/private-notes"])
    refused_roots.refuse_places([str(tree / "private-notes")], [])
    with pytest.raises(AdapterError) as exc:
        refused_roots.refuse_places([str(tree / "project"), str(tree / "private-notes" / "state")],
                                    ["~/private-notes"])
    assert exc.value.reason == "refused-root" and exc.value.code == 7
    assert (str(exc.value), exc.value.fix) == HANDLER_MESSAGES["refused-root"]


def test_the_profile_refuses_git_storage_in_a_refused_root(tree, tmp_path):
    """Alternates in the job's own .git that name a refused folder refuse the table."""
    held = tree / "private-notes" / "state"
    repo = _repo_with_alternates(tmp_path / "a", held)
    assert codex_profile.filesystem(str(repo), toolchains=())[os.path.realpath(held)] == "read"
    with pytest.raises(AdapterError) as exc:
        codex_profile.filesystem(str(repo), toolchains=(), refused=["~/private-notes"])
    assert exc.value.reason == "refused-root"


def _build(tmp_path: Path, workdir: Path, sandbox, refused, **fields):
    attempt, prompt = tmp_path / "attempt", tmp_path / "prompt.md"
    prompt.write_bytes(b"Caller prompt.\n")
    adapter = CodexAdapter(codex_bin="/test/bin/codex")
    adapter.refused_roots = tuple(refused)
    launch = adapter.build_launch(_job(workdir, prompt, sandbox, **fields), "job-nonexistent-0001/a1", attempt,
                                  _lane(tmp_path / "codex-home"), {"CODEX_HOME": str(tmp_path / "codex-home")},
                                  MODEL, None, prompt, "hooks={}")
    return attempt, launch


@pytest.mark.parametrize("sandbox", ["read-only", "workspace-write"])
@pytest.mark.parametrize("place", ["private-notes", "private-notes/state"])
def test_a_codex_launch_in_a_refused_root_is_refused_before_anything_is_written(tree, tmp_path, no_git,
                                                                               sandbox, place):
    from subfleet.contracts import Sandbox
    with pytest.raises(AdapterError) as exc:
        _build(tmp_path, tree / place, Sandbox(sandbox), ["~/private-notes"])
    assert exc.value.reason == "refused-root"
    assert not (tmp_path / "attempt").exists()
    # The same job beside the refused folder launches.
    attempt, launch = _build(tmp_path, tree / "project", Sandbox(sandbox), ["~/private-notes"])
    assert (attempt / "prompt.sent.md").exists()


def test_an_isolated_review_root_in_a_refused_root_is_refused(tree, tmp_path, no_git):
    from subfleet.contracts import Sandbox
    with pytest.raises(AdapterError) as exc:
        _build(tmp_path, tree / "project", Sandbox.READ_ONLY, ["~/private-notes"],
               review_root=str(tree / "private-notes" / "state"))
    assert exc.value.reason == "refused-root"


def test_the_daemon_gives_refused_roots_to_non_claude_adapters_only(monkeypatch):
    made = []

    def fake_get(provider):
        made.append(types.SimpleNamespace(provider=provider))
        return made[-1]
    monkeypatch.setattr("subfleet.daemon.get_adapter", fake_get)
    owner = types.SimpleNamespace(policy={"read_root": {"refused_roots": ["~/private-notes"]}})
    assert Daemon._adapter(owner, "codex").refused_roots == ("~/private-notes",)
    assert not hasattr(Daemon._adapter(owner, "claude"), "refused_roots")
    assert Daemon._adapter(types.SimpleNamespace(policy={}), "codex").refused_roots == ()


def test_a_home_relative_root_with_no_home_known_refuses_every_place(tmp_path, monkeypatch):
    monkeypatch.delenv("HOME", raising=False)

    def no_entry(uid):
        raise KeyError(uid)
    monkeypatch.setattr(refused_roots.pwd, "getpwuid", no_entry)
    assert refused_roots.touches(str(tmp_path), ["~/private-notes"])
    assert not refused_roots.touches(str(tmp_path / "work"), [str(tmp_path / "elsewhere")])


def test_a_review_runs_when_its_attempt_folder_is_under_a_refused_root(tree, tmp_path, no_git):
    """A review's wrapper folder lies inside its own attempt folder, under the state root's jobs folder,
    which an operator may refuse for every other job's records: the daemon's own places are not checked."""
    from subfleet.contracts import Sandbox
    from tests.unit.test_codex_profile import _argv_table
    jobs = tmp_path / "state" / "jobs"
    attempt = jobs / "job-nonexistent-0001" / "a1"
    prompt = tmp_path / "prompt.md"
    prompt.write_bytes(b"Caller prompt.\n")
    adapter = CodexAdapter(codex_bin="/test/bin/codex")
    adapter.refused_roots = (str(jobs),)
    job = _job(tree / "project", prompt, Sandbox.READ_ONLY, task="review")
    launch = adapter.build_launch(job, "job-nonexistent-0001/a1", attempt, _lane(tmp_path / "codex-home"),
                                  {"CODEX_HOME": str(tmp_path / "codex-home")}, MODEL, None, prompt, "hooks={}")
    assert _argv_table(launch.argv)[os.path.realpath(attempt / "publish-bin")] == "read"
    # A job folder under that root is still refused.
    (jobs / "other").mkdir(parents=True)
    with pytest.raises(AdapterError) as exc:
        adapter.build_launch(_job(jobs / "other", prompt, Sandbox.READ_ONLY, task="review"),
                             "job-nonexistent-0002/a1", tmp_path / "attempt2", _lane(tmp_path / "codex-home"),
                             {"CODEX_HOME": str(tmp_path / "codex-home")}, MODEL, None, prompt, "hooks={}")
    assert exc.value.reason == "refused-root"


def test_tool_state_folders_and_files_are_valid_roots(tmp_path):
    roots = ["~/.claude/projects", "~/.claude/history.jsonl", "~/.claude/file-history", "~/.subfleet/jobs",
             "~/.subfleet/archive", "~/.codex/sessions"]
    assert refused_roots.roots(load_policy(_policy_with(tmp_path, {"refused_roots": roots}))) == tuple(roots)
