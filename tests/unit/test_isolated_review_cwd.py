"""D-REVIEW-CWD1, C-23.2: an isolated review never starts in, or reviews, `/`, a home
folder or a folder that holds one, and a non-gate isolated review is told its root.

Job 20261208-133116-review was submitted with `run -I` from `/`. Its working folder
was `/`, and a Codex review learns its root only from the brief; looking for files
the brief named, it ran six `rg --files --hidden` at once over the home and other
roots.
"""
from dataclasses import replace
import itertools
import json
import os
from pathlib import Path
import pwd
import sys

import pytest

from subfleet import cli
from subfleet.adapters.base import AdapterError
from subfleet.adapters.claude import ClaudeAdapter
from subfleet.adapters.codex import CodexAdapter
from subfleet.adapters.isolation import broad_folder, review_places, validate_isolated_review
from subfleet.contracts import Exit
from subfleet.daemon import REVIEW_ROOT_NOTE
from subfleet.gate.cli import MANAGED
from tests.unit.test_gate_admission import (  # noqa: F401 - shared admission fixture and helpers
    args as gate_args, core, job, lane, metadata,
)

REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A stand-in $HOME whose parent is `tmp_path`, so `tmp_path` holds a home."""
    folder = tmp_path / "home"
    (folder / "repo").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(folder))
    for name in MANAGED:
        monkeypatch.delenv(name, raising=False)
    return folder.resolve()


# --- the check -----------------------------------------------------------------

def test_root_a_home_and_every_folder_above_it_are_broad(tmp_path):
    home = tmp_path / "a" / "home"
    home.mkdir(parents=True)
    home = home.resolve()
    assert broad_folder(Path("/"), home)
    assert broad_folder(home, home)
    assert all(broad_folder(parent, home) for parent in home.parents)


def test_folders_inside_or_beside_a_home_are_not_broad(tmp_path):
    home = (tmp_path / "home").resolve()
    (home / "repo" / "sub").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    assert not broad_folder(home / "repo", home)
    assert not broad_folder(home / "repo" / "sub", home)
    assert not broad_folder((tmp_path / "elsewhere").resolve(), home)


def test_another_spelling_of_a_broad_folder_is_still_broad(tmp_path):
    """Identity, not the string: `..`, and symlinks to the home or above it."""
    home = (tmp_path / "home").resolve()
    (home / "repo").mkdir(parents=True)
    (tmp_path / "to-home").symlink_to(home)
    (tmp_path / "to-above").symlink_to(tmp_path)
    assert broad_folder(Path(str(home / "repo") + "/.."), home)
    assert broad_folder(tmp_path / "to-home", home)
    assert broad_folder(tmp_path / "to-above", home)


@pytest.mark.skipif(sys.platform != "darwin", reason="case-insensitive volumes are a macOS default")
def test_another_case_of_a_broad_folder_is_still_broad(tmp_path):
    if os.pathconf(tmp_path, 11) != 0:              # _PC_CASE_SENSITIVE
        pytest.skip("this volume is case-sensitive")
    home = (tmp_path / "Home").resolve()
    home.mkdir()
    assert broad_folder(Path(str(home)[:-4] + "hOME"), home)


@pytest.mark.skipif(not Path("/System/Volumes/Data").is_dir() or REAL_HOME.parts[:2] != ("/", "Users"),
                    reason="macOS data volume firmlinks only")
def test_the_data_volume_spelling_of_the_home_is_broad():
    """`/System/Volumes/Data/Users/<u>` is the home through its firmlink."""
    data = Path("/System/Volumes/Data")
    assert broad_folder(data)
    assert broad_folder(data / REAL_HOME.relative_to("/"))
    assert broad_folder(data / "Users")
    # The folders above the data volume hold the home through it.
    assert broad_folder("/System/Volumes")
    assert broad_folder("/System")
    assert not broad_folder("/System/Library")


@pytest.mark.parametrize("value", ["", "/", "relative/home"])
def test_an_empty_or_odd_home_variable_still_finds_the_account_home(monkeypatch, value):
    monkeypatch.setenv("HOME", value)
    assert broad_folder(REAL_HOME)
    assert broad_folder(REAL_HOME.parent)


def test_a_path_that_cannot_be_read_is_left_to_the_callers_own_check(tmp_path):
    assert not broad_folder(tmp_path / "missing", tmp_path / "home")


def test_review_places_names_the_root_before_the_start(home):
    with pytest.raises(AdapterError) as refused:
        review_places(str(home), "/")
    assert refused.value.reason == "isolated-review-root" and refused.value.code == 7
    with pytest.raises(AdapterError) as refused:
        review_places(str(home / "repo"), str(home))
    assert refused.value.reason == "isolated-review-cwd"
    review_places(str(home / "repo"), str(home / "repo"))


# --- at launch: a job stored before the check never starts there ---------------

def test_launch_validation_checks_places_only_when_given_a_workdir(home):
    validate_isolated_review("read-only", str(home / "repo"), {})
    with pytest.raises(AdapterError) as refused:
        validate_isolated_review("read-only", str(home / "repo"), {}, workdir="/")
    assert refused.value.reason == "isolated-review-cwd"


def test_a_codex_isolated_review_stored_with_a_broad_workdir_is_refused_at_launch(tmp_path):
    adapter = CodexAdapter()
    adapter.isolation_inspector = lambda *a, **k: metadata()
    spec = replace(job(tmp_path), workdir="/")
    with pytest.raises(AdapterError) as refused:
        adapter.build_launch(spec, "job/a1", tmp_path / "a1", lane(tmp_path / "lane"), {},
                             "gpt-6-astra", "high", Path(spec.prompt_path), None)
    assert refused.value.reason == "isolated-review-cwd"


def test_a_claude_isolated_review_stored_with_a_broad_root_is_refused_at_launch(tmp_path):
    spec = replace(job(tmp_path, "claude"), review_root="/")
    with pytest.raises(AdapterError) as refused:
        ClaudeAdapter().build_launch(spec, "job/a1", tmp_path / "a1", lane(tmp_path, "claude"),
                                     {}, "claude-fable-5", None, Path(spec.prompt_path), None)
    assert refused.value.reason == "isolated-review-root"


# --- the CLI -------------------------------------------------------------------

def run_args(*extra):
    return cli.build_parser().parse_args(["run", "-m", "sol62", "--allow-tmp", *extra])


def isolated(home, *extra, root=None):
    return run_args("-I", "-s", "read-only", "-D", str(root or home / "repo"), *extra)


def test_the_incident_submission_is_refused_before_connecting(home, monkeypatch, capsys):
    """`run -I` from `/` with no -C: -C still defaults to the current folder, which is `/`."""
    monkeypatch.chdir("/")
    assert cli._validate_run(isolated(home)) == (None, int(Exit.REFUSED))
    err = capsys.readouterr().err
    assert "D-REVIEW-CWD1" in err and "pass -C with a narrower folder" in err


@pytest.mark.parametrize("where", ["/", "home", "above", "dotdot"])
def test_an_isolated_review_named_at_a_broad_folder_is_refused(home, capsys, where):
    folder = {"/": "/", "home": str(home), "above": str(home.parent),
              "dotdot": str(home / "repo") + "/.."}[where]
    assert cli._validate_run(isolated(home, "-C", folder)) == (None, int(Exit.REFUSED))
    assert "D-REVIEW-CWD1" in capsys.readouterr().err


def test_a_broad_review_root_is_refused_even_from_a_narrow_folder(home, capsys):
    assert cli._validate_run(isolated(home, "-C", str(home / "repo"), root=home)) == (None, int(Exit.REFUSED))
    assert "pass -D with the folder under review" in capsys.readouterr().err


def test_an_isolated_review_from_a_narrow_folder_is_accepted(home, monkeypatch):
    assert cli._validate_run(isolated(home, "-C", str(home / "repo"))) == (str(home / "repo"), None)
    monkeypatch.chdir(home / "repo")
    assert cli._validate_run(isolated(home)) == (str(home / "repo"), None)


def test_a_job_that_is_not_an_isolated_review_may_run_in_the_home(home, monkeypatch):
    monkeypatch.chdir(home)
    assert cli._validate_run(run_args("-s", "read-only")) == (str(home), None)


# --- the daemon ----------------------------------------------------------------

_ids = itertools.count()


def review(core, workdir, root=None, **changes):  # noqa: F811 - the fixture, passed on
    return replace(gate_args(core), kind="dispatch", round_lease=None, workdir=str(workdir),
                   review_root=str(root or workdir), request_id=f"review-cwd-{next(_ids)}", **changes)


@pytest.mark.parametrize("where", ["/", "home", "above"])
def test_the_daemon_refuses_a_broad_isolated_review_folder(core, home, where):  # noqa: F811
    """Whatever client submits: a direct protocol call never reaches the store."""
    folder = {"/": Path("/"), "home": home, "above": home.parent}[where]
    with pytest.raises(AdapterError) as refused:
        core.submit(review(core, folder, root=home / "repo"))
    assert refused.value.reason == "isolated-review-cwd"
    assert core.store.list_jobs() == []


def test_the_daemon_refuses_a_broad_review_root(core, home):  # noqa: F811
    with pytest.raises(AdapterError) as refused:
        core.submit(review(core, home / "repo", root=home))
    assert refused.value.reason == "isolated-review-root"
    assert core.store.list_jobs() == []


def test_a_narrow_isolated_review_is_admitted_and_told_its_root(core, home):  # noqa: F811
    result = core.submit(review(core, home / "repo"))
    jobdir = core.root / "jobs" / result["job_id"]
    manifest = json.loads((jobdir / "manifest.json").read_text())
    assert manifest["review_root_note"] is True
    prepared = Path(manifest["prepared_prompt_path"]).read_text()
    note = REVIEW_ROOT_NOTE.format(root=home / "repo", cwd=home / "repo")
    assert prepared.startswith(note) and prepared.endswith((core.root / "prompt.md").read_text())
    assert (jobdir / "prompt.md").read_text() == (core.root / "prompt.md").read_text()


def test_the_note_survives_no_preamble_and_follows_a_review_template(core, home):  # noqa: F811
    bare = core.submit(review(core, home / "repo", no_preamble=True))
    task = core.submit(review(core, home / "repo", task="review", tier="hard", pinned_model=None))
    for result, template in ((bare, False), (task, True)):
        manifest = json.loads((core.root / "jobs" / result["job_id"] / "manifest.json").read_text())
        prepared = Path(manifest["prepared_prompt_path"]).read_text()
        assert prepared.startswith("<!-- subfleet:review -->") is template
        assert "Your review root is " + str(home / "repo") in prepared


def test_a_gate_round_gets_no_note(core):  # noqa: F811
    """C-23.9: a peer prompt allows no text outside the verdict sentinels."""
    result = core.submit(gate_args(core))
    jobdir = core.root / "jobs" / result["job_id"]
    assert "review_root_note" not in json.loads((jobdir / "manifest.json").read_text())
    prepared = jobdir / "prompt.prepared.md"
    assert not prepared.exists() or "Your review root is" not in prepared.read_text()


def test_the_daemon_admits_a_job_that_is_not_an_isolated_review_in_the_home(core, home):  # noqa: F811
    plain = replace(review(core, home), isolated_review=False, review_root=None)
    assert core.submit(plain)["created"] is True
