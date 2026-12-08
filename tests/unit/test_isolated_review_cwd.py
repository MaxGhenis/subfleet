"""D-REVIEW-CWD1, C-23.2: an isolated review never starts in `/`, the home folder or above it.

Job 20261208-133116-review was submitted with `run -I` from `/`. `-C` defaulted to
the submitter's folder, the Codex agent started there, knew its review root only
from the brief, and ran six `rg --files --hidden` scans over the home at once.
"""
from dataclasses import replace
from pathlib import Path

import pytest

from subfleet import cli
from subfleet.adapters.base import AdapterError
from subfleet.adapters.isolation import broad_review_cwd
from subfleet.contracts import Exit
from subfleet.gate.cli import MANAGED
from tests.unit.test_gate_admission import args as gate_args, core  # noqa: F401 - shared admission fixture


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A stand-in home whose parent is `tmp_path`, so `tmp_path` is "above the home"."""
    folder = tmp_path / "home"
    (folder / "repo").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(folder))
    for name in MANAGED:
        monkeypatch.delenv(name, raising=False)
    return folder.resolve()


# --- the check ---------------------------------------------------------------------

def test_root_home_and_every_folder_above_home_are_broad(tmp_path):
    home = tmp_path / "a" / "home"
    home.mkdir(parents=True)
    home = home.resolve()
    assert broad_review_cwd(Path("/"), home)
    assert broad_review_cwd(home, home)
    assert all(broad_review_cwd(parent, home) for parent in home.parents)


def test_folders_inside_home_or_beside_it_are_not_broad(tmp_path):
    home = (tmp_path / "home").resolve()
    (home / "repo" / "sub").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    assert not broad_review_cwd(home / "repo", home)
    assert not broad_review_cwd(home / "repo" / "sub", home)
    assert not broad_review_cwd((tmp_path / "elsewhere").resolve(), home)


def test_the_default_home_is_the_process_home(home):
    assert broad_review_cwd(home)
    assert broad_review_cwd(home.parent)
    assert not broad_review_cwd(home / "repo")


# --- the CLI -----------------------------------------------------------------------

def run_args(*extra):
    return cli.build_parser().parse_args(["run", "-m", "sol62", "--allow-tmp", *extra])


def test_an_isolated_review_without_c_starts_in_its_review_root(home, monkeypatch):
    """The submitter's folder is not the review's: submitting from `/` still starts in the root."""
    monkeypatch.chdir("/")
    workdir, code = cli._validate_run(run_args("-I", "-s", "read-only", "-D", str(home / "repo")))
    assert (workdir, code) == (str(home / "repo"), None)


@pytest.mark.parametrize("where", ["/", "home", "above"])
def test_an_isolated_review_named_at_a_broad_folder_is_refused(home, capsys, where):
    folder = {"/": Path("/"), "home": home, "above": home.parent}[where]
    workdir, code = cli._validate_run(run_args("-I", "-s", "read-only", "-D", str(home / "repo"),
                                               "-C", str(folder)))
    assert (workdir, code) == (None, int(Exit.REFUSED))
    err = capsys.readouterr().err
    assert "D-REVIEW-CWD1" in err and "omit -C to start in the review root" in err


def test_a_broad_review_root_without_c_is_refused_not_started(home, capsys):
    workdir, code = cli._validate_run(run_args("-I", "-s", "read-only", "-D", str(home)))
    assert (workdir, code) == (None, int(Exit.REFUSED))
    assert "D-REVIEW-CWD1" in capsys.readouterr().err


def test_an_isolated_review_may_start_inside_its_home(home):
    workdir, code = cli._validate_run(run_args("-I", "-s", "read-only", "-D", str(home / "repo"),
                                               "-C", str(home / "repo")))
    assert (workdir, code) == (str(home / "repo"), None)


def test_a_job_that_is_not_an_isolated_review_keeps_the_current_folder(home, monkeypatch):
    """Only -I changes: a plain read-only job still runs where it was submitted, home included."""
    monkeypatch.chdir(home)
    assert cli._validate_run(run_args("-s", "read-only")) == (str(home), None)


# --- the daemon --------------------------------------------------------------------

def review(core, workdir):  # noqa: F811 - the fixture, passed on
    return replace(gate_args(core), kind="dispatch", round_lease=None, workdir=str(workdir),
                   request_id="review-cwd-" + Path(workdir).name.replace("/", "") + "x")


@pytest.mark.parametrize("where", ["/", "home", "above"])
def test_the_daemon_refuses_a_broad_isolated_review_folder(core, home, where):  # noqa: F811
    """Whatever client submits: a direct protocol call never reaches the store."""
    folder = {"/": Path("/"), "home": home, "above": home.parent}[where]
    with pytest.raises(AdapterError) as refused:
        core.submit(review(core, folder))
    assert refused.value.reason == "isolated-review-cwd"
    assert core.store.list_jobs() == []


def test_the_daemon_admits_an_isolated_review_in_a_narrow_folder(core, home):  # noqa: F811
    result = core.submit(review(core, home / "repo"))
    assert result["created"] is True
    assert core.store.get_job(result["job_id"])["workdir"] == str(home / "repo")
