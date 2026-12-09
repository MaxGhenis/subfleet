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

from subfleet import cli, folders
from subfleet import daemon as daemon_module
from subfleet.adapters.base import AdapterError
from subfleet.adapters.claude import ClaudeAdapter
from subfleet.adapters.codex import CodexAdapter
from subfleet.adapters import isolation
from subfleet.adapters.isolation import broad_folder, review_places, validate_isolated_review
from subfleet.contracts import Exit
from subfleet.daemon import REVIEW_PREAMBLE_READ_ONLY, REVIEW_ROOT_NOTE, note_path
from subfleet.gate.cli import MANAGED
from tests.unit.test_gate_admission import (  # noqa: F401 - shared admission fixture and helpers
    args as gate_args, core, job, lane, metadata,
)

@pytest.fixture
def account_home():
    """The password database's home for this account; skipped where there is none."""
    try:
        folder = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except (KeyError, OSError, RuntimeError):
        pytest.skip("this account has no password-database home")
    if not folder.is_dir() or folder == Path("/"):
        pytest.skip("this account's home is not a folder of its own")
    return folder


@pytest.fixture
def no_homes(monkeypatch):
    """Neither $HOME nor the password database names a home."""
    monkeypatch.setenv("HOME", "")
    def missing(uid):
        raise KeyError(uid)
    monkeypatch.setattr(pwd, "getpwuid", missing)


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


@pytest.mark.skipif(not Path("/System/Volumes/Data").is_dir(), reason="macOS data volume firmlinks only")
def test_the_data_volume_spelling_of_the_home_is_broad(account_home):
    """`/System/Volumes/Data/Users/<u>` is the home through its firmlink."""
    if account_home.parts[:2] != ("/", "Users"):
        pytest.skip("the account home is not under /Users")
    data = Path("/System/Volumes/Data")
    assert broad_folder(data)
    assert broad_folder(data / account_home.relative_to("/"))
    assert broad_folder(data / "Users")
    # The folders above the data volume hold the home through it.
    assert broad_folder("/System/Volumes")
    assert broad_folder("/System")
    assert not broad_folder("/System/Library")


@pytest.mark.parametrize("value", ["", "/", "relative/home", "a file"])
def test_an_empty_or_odd_home_variable_still_finds_the_account_home(monkeypatch, tmp_path, account_home, value):
    if value == "a file":
        value = str(tmp_path / "file")
        Path(value).write_text("")
    monkeypatch.setenv("HOME", value)
    assert broad_folder(account_home)
    assert broad_folder(account_home.parent)
    assert not broad_folder(tmp_path)              # not even through a $HOME that is a file


def test_a_path_that_cannot_be_read_is_left_to_the_callers_own_check(tmp_path):
    assert not broad_folder(tmp_path / "missing", tmp_path / "home")
    assert not broad_folder(str(tmp_path) + chr(0), tmp_path)        # ValueError, not raised
    assert not broad_folder(tmp_path, str(tmp_path) + chr(0) + "home")


def test_a_home_that_is_a_file_is_no_home(tmp_path):
    (tmp_path / "file").write_text("")
    assert not broad_folder(tmp_path, tmp_path / "file")
    assert broad_folder(tmp_path / "file", tmp_path / "file") is False


def test_a_looping_home_is_skipped_not_raised(monkeypatch, tmp_path):
    """Python 3.12's `Path.resolve` raises RuntimeError on a loop; CI's 3.12 job proves it."""
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    (tmp_path / "narrow").mkdir()
    monkeypatch.setenv("HOME", str(loop))
    assert not broad_folder(tmp_path / "narrow")
    assert not broad_folder(tmp_path / "narrow", loop)
    assert not broad_folder(loop, tmp_path / "narrow")
    review_places(str(tmp_path / "narrow"), str(tmp_path / "narrow"))


def test_root_is_broad_with_no_home_at_all(no_homes, tmp_path):
    """The `/` anchor stands alone: with no home, `/` and a symlink to it are broad."""
    (tmp_path / "narrow").mkdir()
    (tmp_path / "to-root").symlink_to("/")
    assert isolation._homes() == []
    assert broad_folder("/") and broad_folder(tmp_path / "to-root")
    assert not broad_folder(tmp_path / "narrow") and not broad_folder(tmp_path)


def test_a_volume_root_is_not_slash_by_inode_alone(no_homes):
    """Identity is device and inode: another volume's root shares `/`'s inode number."""
    slash = os.stat("/")
    others = []
    for name in ("/System/Volumes/Data", "/System/Volumes/VM", "/System/Volumes/Preboot", "/boot",
                 "/dev", "/proc", "/sys", "/run"):
        try:
            status = os.stat(name)
        except OSError:
            continue
        if status.st_ino == slash.st_ino and status.st_dev != slash.st_dev:
            others.append(name)
    if not others:
        pytest.skip("no other volume root here shares the root's inode number")
    assert not any(broad_folder(name) for name in others)


def test_a_symlinked_home_counts_as_the_folder_it_names(tmp_path):
    """The home is resolved first: its real folder's parent holds it, under the real name."""
    real = tmp_path / "real-home"
    real.mkdir()
    (tmp_path / "links").mkdir()
    (tmp_path / "links" / "home").symlink_to(real)
    assert broad_folder(tmp_path, tmp_path / "links" / "home")
    assert broad_folder(real, tmp_path / "links" / "home")
    assert not broad_folder(tmp_path / "links", tmp_path / "links" / "home")


def test_a_folder_that_reaches_a_home_only_through_a_symlink_inside_it_is_not_broad(tmp_path):
    """As `/Volumes` reaches `/` through `Macintosh HD`: `rg` and `find` do not follow it."""
    home = tmp_path / "a" / "home"
    home.mkdir(parents=True)
    neutral = tmp_path / "neutral"
    neutral.mkdir()
    (neutral / "home").symlink_to(home)
    (neutral / "a").symlink_to(tmp_path / "a")
    assert not broad_folder(neutral, home)
    assert broad_folder(neutral / "home", home)    # the symlink itself names the home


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
    validate_isolated_review("read-only", "/", {})               # no workdir: no places check
    with pytest.raises(AdapterError) as refused:
        validate_isolated_review("read-only", "/", {}, workdir=str(home / "repo"))
    assert refused.value.reason == "isolated-review-root"
    with pytest.raises(AdapterError) as refused:
        validate_isolated_review("read-only", str(home / "repo"), {}, workdir="/")
    assert refused.value.reason == "isolated-review-cwd"


def launch(provider, spec, tmp_path, calls):
    if provider == "codex":
        adapter = CodexAdapter()
        adapter.isolation_inspector = lambda *a, **k: calls.append(k) or metadata()
        return adapter.build_launch(spec, "job/a1", tmp_path / "a1", lane(tmp_path / "lane"), {},
                                    "gpt-6-astra", "high", Path(spec.prompt_path), None)
    return ClaudeAdapter().build_launch(spec, "job/a1", tmp_path / "a1", lane(tmp_path, "claude"),
                                        {}, "claude-fable-5", None, Path(spec.prompt_path), None)


@pytest.mark.parametrize("provider", ["codex", "claude"])
@pytest.mark.parametrize("place", ["root", "cwd"])
def test_an_isolated_review_stored_with_a_broad_place_is_refused_at_launch(tmp_path, monkeypatch, provider, place):
    """Both places, both providers; Codex refuses before its inspection spawns Codex there."""
    for name in MANAGED:
        monkeypatch.delenv(name, raising=False)
    narrow = tmp_path / "narrow"
    narrow.mkdir()
    spec = replace(job(tmp_path, provider), workdir="/" if place == "cwd" else str(narrow),
                   review_root="/" if place == "root" else str(narrow))
    calls = []
    with pytest.raises(AdapterError) as refused:
        launch(provider, spec, tmp_path, calls)
    assert refused.value.reason == f"isolated-review-{place}"
    assert calls == []


def test_a_codex_isolated_review_in_narrow_places_reaches_its_inspection(tmp_path, monkeypatch):
    """The control for the test above: the recording inspector does see a launch."""
    for name in MANAGED:
        monkeypatch.delenv(name, raising=False)
    narrow = tmp_path / "narrow"
    narrow.mkdir()
    calls = []
    launch("codex", replace(job(tmp_path), workdir=str(narrow), review_root=str(narrow)), tmp_path, calls)
    assert len(calls) == 1 and calls[0]["workdir"] == str(narrow)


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
    assert "D-REVIEW-CWD1" in err and "(-C /)" in err
    assert "pass -C with a neutral folder" in err and "-C defaults to the current folder" in err
    assert "the review root" not in err


@pytest.mark.parametrize("where", ["/", "home", "above", "dotdot"])
def test_an_isolated_review_named_at_a_broad_folder_is_refused(home, capsys, where):
    folder = {"/": "/", "home": str(home), "above": str(home.parent),
              "dotdot": str(home / "repo") + "/.."}[where]
    assert cli._validate_run(isolated(home, "-C", folder)) == (None, int(Exit.REFUSED))
    assert "D-REVIEW-CWD1" in capsys.readouterr().err


def test_a_broad_review_root_is_refused_even_from_a_narrow_folder(home, capsys):
    assert cli._validate_run(isolated(home, "-C", str(home / "repo"), root=home)) == (None, int(Exit.REFUSED))
    err = capsys.readouterr().err
    assert "pass -D with the folder under review" in err and f"(-D {home})" in err
    assert "pass -C" not in err


def test_the_cli_names_both_broad_places_at_once(home, capsys):
    """`-D .` from the home: one refusal names the root and the start folder."""
    assert cli._validate_run(isolated(home, "-C", str(home), root=home)) == (None, int(Exit.REFUSED))
    err = capsys.readouterr().err
    assert f"(-D {home})" in err and f"(-C {home})" in err
    assert "pass -D with the folder under review" in err and "pass -C with a neutral folder" in err


def test_a_review_root_that_cannot_be_resolved_does_not_crash_the_cli(home, tmp_path):
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    code = cli._validate_run(isolated(home, "-C", str(home / "repo"), root=loop))
    assert code in ((None, int(Exit.INVALID_INPUT)), (str(home / "repo"), None))   # 3.12 raises, later versions don't


@pytest.mark.parametrize("extra", [(), ("-I", "-s", "read-only", "-D", "repo")])
def test_a_start_folder_that_cannot_be_expanded_does_not_crash_the_cli(home, capsys, extra):
    """`-C ~name` for no such account: `expanduser` raises, for an isolated run or any other."""
    code = cli._validate_run(run_args(*extra, "-C", "~no-such-account-sf-rcwd/repo"))
    assert code == (None, int(Exit.INVALID_INPUT))
    assert "run: -C ~no-such-account-sf-rcwd/repo" in capsys.readouterr().err


def test_a_review_root_error_names_the_folder_on_one_line(home, capsys):
    """A -D that cannot be resolved (a NUL makes `resolve` raise) is named escaped."""
    code = cli._validate_run(isolated(home, "-C", str(home / "repo"), root="re" + chr(10) + "po" + chr(0)))
    assert code == (None, int(Exit.INVALID_INPUT))
    err = capsys.readouterr().err
    assert "run: -D re" + chr(92) + "npo" + chr(92) + "x00" in err and "re" + chr(10) + "po" not in err


def test_a_start_folder_error_names_the_folder_on_one_line(home, capsys):
    """`-C ~no-such-account<newline>x`: the expansion error names the typed folder escaped."""
    code = cli._validate_run(run_args("-C", "~no-such-account-sf-rcwd" + chr(10) + "x/repo"))
    assert code == (None, int(Exit.INVALID_INPUT))
    err = capsys.readouterr().err
    assert "run: -C ~no-such-account-sf-rcwd" + chr(92) + "nx/repo" in err


def test_the_cli_names_a_broad_folder_on_one_line(tmp_path, monkeypatch, capsys):
    """A home whose name holds a newline is named escaped, so the refusal stays one line."""
    odd = tmp_path / ("ho" + chr(10) + "me")
    (odd / "repo").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(odd))
    for name in MANAGED:
        monkeypatch.delenv(name, raising=False)
    odd = odd.resolve()
    assert cli._validate_run(isolated(odd, "-C", str(odd), root=odd)) == (None, int(Exit.REFUSED))
    err = capsys.readouterr().err
    assert "ho" + chr(10) + "me" not in err
    shown = folders.one_line(odd)
    assert shown.endswith("ho" + chr(92) + "nme") and f"(-D {shown})" in err and f"(-C {shown})" in err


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
    changes.setdefault("request_id", f"review-cwd-{next(_ids)}")
    return replace(gate_args(core), kind="dispatch", round_lease=None, workdir=str(workdir),
                   review_root=str(root or workdir), **changes)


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


def prepared_of(core, result):  # noqa: F811
    manifest = json.loads((core.root / "jobs" / result["job_id"] / "manifest.json").read_text())
    return manifest, Path(manifest["prepared_prompt_path"]).read_text()


def test_a_narrow_isolated_review_is_admitted_and_told_its_root(core, home):  # noqa: F811
    """The root and the start folder differ, so a note that swapped them would show."""
    (home / "neutral").mkdir()
    result = core.submit(review(core, home / "neutral", root=home / "repo"))
    manifest, prepared = prepared_of(core, result)
    assert manifest["review_root_note"] is True
    note = REVIEW_ROOT_NOTE.format(root=home / "repo", cwd=home / "neutral")
    assert prepared == note + (core.root / "prompt.md").read_text()
    jobdir = core.root / "jobs" / result["job_id"]
    assert (jobdir / "prompt.md").read_text() == (core.root / "prompt.md").read_text()


def test_the_note_survives_no_preamble_and_follows_a_review_template(core, home):  # noqa: F811
    (home / "neutral").mkdir()
    note = REVIEW_ROOT_NOTE.format(root=home / "repo", cwd=home / "neutral")
    bare = core.submit(review(core, home / "neutral", root=home / "repo", no_preamble=True))
    assert prepared_of(core, bare)[1].startswith(note)
    for no_preamble in (False, True):
        task = core.submit(review(core, home / "neutral", root=home / "repo", task="review", tier="hard",
                                  pinned_model=None, no_preamble=no_preamble))
        assert prepared_of(core, task)[1].startswith(REVIEW_PREAMBLE_READ_ONLY + note)


def test_the_note_names_a_folder_on_one_line(core, home):  # noqa: F811
    """A control character in a folder's name is written escaped, not as itself."""
    root = home / ("re" + chr(10) + "po")
    root.mkdir()
    result = core.submit(review(core, home / "repo", root=root))
    prepared = prepared_of(core, result)[1]
    assert chr(10) not in note_path(root) and note_path(root).endswith("re" + repr(chr(10))[1:-1] + "po")
    assert prepared.startswith(REVIEW_ROOT_NOTE.format(root=note_path(root), cwd=home / "repo"))
    assert prepared.split(chr(10), 1)[0].endswith("instead of searching for it.")


def test_the_note_escapes_every_line_separator_in_both_folders(core, home):  # noqa: F811
    """U+2028 and U+0085 end a line for `str.splitlines` as a newline does; the root and
    the start folder are each escaped, and a backslash is doubled so the name reads back."""
    root = home / ("ro" + chr(0x2028) + "ot")
    start = home / ("st" + chr(0x85) + "a" + chr(10) + "rt")
    root.mkdir()
    start.mkdir()
    result = core.submit(review(core, start, root=root))
    prepared = prepared_of(core, result)[1]
    assert note_path(root).endswith("ro" + chr(92) + "u2028ot")
    assert note_path(start).endswith("st" + chr(92) + "x85a" + chr(92) + "nrt")
    note = REVIEW_ROOT_NOTE.format(root=note_path(root), cwd=note_path(start))
    assert prepared.startswith(note)
    assert len(note.splitlines()) == len(REVIEW_ROOT_NOTE.format(root="r", cwd="c").splitlines())
    assert note_path("a" + chr(92) + "nb") == "a" + chr(92) * 2 + "nb"


def test_the_note_spells_the_root_as_the_daemon_records_folders(core, home):  # noqa: F811
    """A root typed in another case is named in the stored case, as the start folder is."""
    if sys.platform != "darwin" or os.pathconf(home, 11) != 0:      # _PC_CASE_SENSITIVE
        pytest.skip("needs a case-insensitive macOS volume")
    (home / "Mixed").mkdir()
    result = core.submit(review(core, home / "repo", root=home / "MIXED"))
    prepared = prepared_of(core, result)[1]
    assert prepared.startswith(REVIEW_ROOT_NOTE.format(root=home / "Mixed", cwd=home / "repo"))


def test_a_retry_of_a_request_accepted_before_the_check_gets_its_job(core, home, monkeypatch):  # noqa: F811
    """C-6.2 first: the lookup answers with the stored job (its launch refuses it), and
    only a new request, or a dry run, meets the refusal."""
    accepted = review(core, home, root=home / "repo")
    with monkeypatch.context() as before:
        before.setattr(isolation, "broad_folder", lambda *a, **k: False)
        first = core.submit(accepted)
    assert first["created"] is True
    again = core.submit(accepted)
    assert again["created"] is False and again["job_id"] == first["job_id"]
    for dry_run in (False, True):
        with pytest.raises(AdapterError) as refused:
            core.submit(review(core, home, root=home / "repo", dry_run=dry_run))
        assert refused.value.reason == "isolated-review-cwd"
    assert len(core.store.list_jobs()) == 1


def broad_request(core, home, broad, **changes):  # noqa: F811
    """A review whose start folder (`cwd`) or review root (`root`) alone is the home."""
    if broad == "cwd":
        return review(core, home, root=home / "repo", **changes), "isolated-review-cwd"
    return review(core, home / "repo", root=home, **changes), "isolated-review-root"


@pytest.mark.parametrize("broad", ["cwd", "root"])
def test_a_new_broad_request_is_refused_before_the_folder_is_inspected(core, home, monkeypatch, broad):  # noqa: F811
    """Neither the prompt read nor a git call runs for a request the daemon has not
    accepted: a slow `git` in the home would otherwise hold every submit behind it.
    Either folder alone is enough (review r4)."""
    calls = []
    def spy(name, real):
        def wrapped(*a, **k):
            calls.append(name)
            return real(*a, **k)
        return wrapped
    for name in ("read_regular", "git_head"):
        monkeypatch.setattr(daemon_module, name, spy(name, getattr(daemon_module, name)))
    monkeypatch.setattr(daemon_module.dependencies, "record", spy("record", daemon_module.dependencies.record))
    for dry_run in (False, True):
        request, reason = broad_request(core, home, broad, dry_run=dry_run)
        with pytest.raises(AdapterError) as refused:
            core.submit(request)
        assert refused.value.reason == reason
    assert calls == [] and core.store.list_jobs() == []
    (home / "neutral").mkdir()
    core.submit(review(core, home / "neutral", root=home / "repo"))
    assert {"read_regular", "git_head", "record"} <= set(calls)   # the spies do see a narrow request


@pytest.mark.parametrize("broad", ["cwd", "root"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_request_whose_job_is_gone_by_the_lookup_is_still_refused(core, home, monkeypatch, dry_run, broad):  # noqa: F811
    """The second check: the job was there at the first check (a retry) and retention
    pruned it before the C-6.2 lookup, so the request is a new one after all. It comes
    before the dry run's answer too, for either folder alone (review r4)."""
    monkeypatch.setattr(core, "_accepted_request", lambda request_id: True)
    request, reason = broad_request(core, home, broad, dry_run=dry_run)
    with pytest.raises(AdapterError) as refused:
        core.submit(request)
    assert refused.value.reason == reason
    assert core.store.list_jobs() == []


def test_a_gate_round_in_a_broad_folder_gets_the_gate_hint(core):  # noqa: F811
    """The gate's own checks come first: `/` is not a neutral folder under the state root."""
    with pytest.raises(AdapterError) as refused:
        core.submit(replace(gate_args(core), workdir="/"))
    assert refused.value.reason == "gate-review-cwd"
    with pytest.raises(AdapterError) as refused:
        core.submit(replace(gate_args(core), review_root="/"))
    assert refused.value.reason == "isolated-review-root"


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
