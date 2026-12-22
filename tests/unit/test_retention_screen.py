"""C-8.8 screening on synthetic archived bytes. Job commands are inert text."""
from __future__ import annotations

import argparse
import hashlib
import io
import itertools
import json
import os
import struct
import tarfile
import time
import zipfile
import zlib
from dataclasses import replace
from pathlib import Path

import pytest
import random
from hypothesis import HealthCheck, given, settings, strategies as st

from subfleet import retention_cli
from subfleet import retention_offload as off
from subfleet import retention_screen as screen
from tests.unit.test_retention_offload_r4 import Archive, BUNDLE, REF, synthetic


def dry(a: Archive) -> dict:
    return a.report(dry_run=True)


def held(a: Archive, rule: str, secret: str | None = None) -> None:
    report = dry(a)
    assert not report["batch"] and not report["refused"]
    assert report["screen"][rule]["count"] == 1
    assert report["skipped"] == [] and report["screen_omitted"] == 0
    if secret:
        assert secret.lower() not in json.dumps(report).lower()
    assert not a.external.exists() and not (a.internal / off.STUB).exists()


def manifest(a: Archive) -> dict:
    return json.loads((a.internal / "manifest.json").read_bytes())


def update(a: Archive, doc: dict) -> None:
    raw = json.dumps(doc).encode()
    (a.internal / "manifest.json").write_bytes(raw)
    summary = a.internal / "summary.json"
    summary.write_text(json.dumps({**json.loads(summary.read_bytes()), "manifest_sha256": hashlib.sha256(raw).hexdigest()}))


def stored(a: Archive, path: str, data: bytes) -> None:
    doc = manifest(a)
    entry = doc["trees"]["job"]["entries"][0]
    entry.update(p=path, size=len(data), sha256=hashlib.sha256(data).hexdigest())
    (a.internal / "files" / entry["store"]).write_bytes(data)
    update(a, doc)


@pytest.mark.parametrize("dry_run", [True, False])
def test_missing_policy_refuses_before_any_target_access(synthetic, monkeypatch, dry_run):
    a = synthetic()
    monkeypatch.setattr(off, "target", lambda *args, **kwargs: pytest.fail("target access"))
    report = off.offload(a.root, a.target, only=a.only(), dry_run=dry_run)
    assert report["refused"] == [screen.REASONS["policy"]]


@pytest.mark.parametrize("raw", ['{}', 'null', '{"repositories":["nonexistent-relative"]}',
                                 '{"repositories":[],"patterns":"nonexistent"}',
                                 '{"repositories":[],"repositories":[]}', '{"repositories":[],"typo":[]}'])
def test_invalid_policy_refuses(synthetic, raw):
    a = synthetic()
    a.cleared.write_text(raw)
    assert dry(a)["refused"] == [screen.REASONS["policy"]]


def test_whole_parts_and_extra_literal_names(synthetic, capsys):
    a = synthetic(1, bundle=False)
    stored(a, "subfolder/wasp_spiral_first.txt", b"neutral")
    assert dry(a)["batch_archives"] == 1
    a.cleared.write_text(json.dumps({"repositories": [manifest(a)["git"]["common"]], "patterns": ["spiral"]}))
    held(a, "name", "spiral")
    parser = argparse.ArgumentParser()
    retention_cli.add_verbs(parser.add_subparsers())
    args = parser.parse_args(["retention", "offload", "--dry-run", "--to", str(a.target),
                              "--only", a.only(), "--cleared", str(a.cleared)])
    assert retention_cli._offload(a.root, args, as_json=False) == 0
    output = capsys.readouterr().out
    assert "screen name (1)" in output and "spiral" not in output


@pytest.mark.parametrize("common", [None, "/nonexistent-unlisted/repository.git"])
def test_only_the_recorded_repository_can_clear(synthetic, common):
    a = synthetic(1, bundle=False)
    doc = manifest(a)
    doc["git"]["common"] = common
    update(a, doc)
    held(a, "repository")


def test_nested_repository_requires_its_own_clearance(synthetic):
    a = synthetic(1, bundle=False)
    doc = manifest(a)
    doc["trees"]["worktree"] = {"original": "/nonexistent-root", "entries": [{"p": "sub/.git", "sig": {"t": "d"}}]}
    update(a, doc)
    held(a, "repository")


@pytest.mark.parametrize("entry", [
    {"p": "a/FAMILY_resources-Survey.csv", "blob": "0" * 40},
    {"p": "tmp/LCFS-cache", "regen": True},
    {"p": "link", "sig": {"t": "l"}, "link": "../UkDaTa/neutral"},
    {"p": "nonexistent-file", "link": "/nonexistent/HBAI_archive"},
])
def test_paths_including_omissions_regenerable_and_links(synthetic, entry):
    a = synthetic(1, bundle=False)
    doc = manifest(a)
    doc["trees"]["job"]["entries"].append(entry)
    update(a, doc)
    held(a, "name", entry.get("link", entry["p"]))


@pytest.mark.parametrize("label", ["job", "worktree"])
def test_original_folder_even_when_empty(synthetic, label):
    a = synthetic(1, bundle=False)
    doc = manifest(a)
    doc["trees"].setdefault(label, {"entries": []})["original"] = "/nonexistent/uk-data"
    update(a, doc)
    held(a, "name", "uk-data")


@pytest.mark.parametrize("field", ["prompt", "command", "workdir", "other"])
def test_rows_are_decoded_and_checked_in_full(synthetic, field):
    a = synthetic(1, bundle=False)
    rows = a.rows(**{field: "/nonexistent/Survey of Personal Incomes"})
    (a.internal / "rows.json").write_text(json.dumps(rows).replace("Personal", r"Perso\u006eal"))
    held(a, "records", "Survey of Personal")


@pytest.mark.parametrize(("name", "data"), [
    ("prompt.md", b"Use the nonexistent/FrS/source"),
    ("attempt/prompt.sent.md", b"nonexistent-FRS-input"),
    ("attempt/launch.json", br'{"cwd":"/nonexistent/F\u0052S"}'),
    ("command.txt", b"nonexistent-command nonexistent_frs.csv"),
])
def test_job_record_contents_in_a_cleared_repository(synthetic, name, data):
    a = synthetic(1, bundle=False)
    stored(a, name, data)
    held(a, "records", "frs")


@pytest.mark.parametrize("leaf", ["stdout", "stream.jsonl", "stream.frozen-nonexistent.jsonl"])
def test_provider_streams_require_decoded_json_lines(synthetic, leaf):
    a = synthetic(1, bundle=False)
    path = f"attempt/{leaf}"
    first = b'{"type":"nonexistent"}\n'
    stored(a, path, first)
    assert dry(a)["batch_archives"] == 1
    stored(a, path, first + br'{"item":{"type":"command_execution","command":"nonexistent F\u0052S.csv"}}')
    held(a, "records", "nonexistent F")
    stored(a, path, first + b'{"item":')
    held(a, "unreadable")


def nested_zip(path: str) -> bytes:
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(path, b"neutral")
    outer = io.BytesIO()
    with tarfile.open(fileobj=outer, mode="w") as archive:
        info = tarfile.TarInfo("nonexistent-inner.zip")
        info.size = len(inner.getvalue())
        archive.addfile(info, io.BytesIO(inner.getvalue()))
    return outer.getvalue()


def test_zip_inside_tar_by_signature(synthetic):
    a = synthetic(1, bundle=False)
    stored(a, "outer", nested_zip("neutral.txt"))
    assert dry(a)["batch_archives"] == 1
    stored(a, "outer", nested_zip("secret-nonexistent/UkDS.csv"))
    held(a, "container", "secret-nonexistent")


@pytest.mark.parametrize(("path", "data"), [
    ("opaque", b"7z\xbc\xaf\x27\x1c"), ("bad.zip", b"invalid"), ("bad.tar", b"truncated"),
    ("nonexistent.rar", b"invalid"), ("data", b"\xfd7zXZ\0"),
])
def test_unlistable_containers_stay(synthetic, path, data):
    a = synthetic(1, bundle=False)
    stored(a, path, data)
    held(a, "opaque")


def _oid(kind: str, body: bytes) -> bytes:
    return hashlib.sha1(f"{kind} {len(body)}\0".encode() + body).digest()


def _object(kind: str, body: bytes) -> bytes:
    size = len(body)
    byte = (("commit", "tree", "blob", "tag").index(kind) + 1) * 16 + size % 16
    header = bytearray()
    size >>= 4
    while size:
        header.append(128 | byte)
        byte = size % 128
        size >>= 7
    return bytes(header) + bytes([byte]) + zlib.compress(body)


def history(a: Archive, *, old=b"neutral", message=b"neutral", tag=None, ref=REF,
            missing=False, extra_tree=False) -> bytes:
    """Construct a complete two-commit pack, without creating Git history on disk."""
    objects = []

    def add(kind: str, data: bytes) -> bytes:
        objects.append(_object(kind, data))
        return _oid(kind, data)

    def commit(tree: bytes, parent: bytes | None, text: bytes) -> bytes:
        ident = b"nonexistent <nonexistent@example.invalid> 0 +0000\n"
        headers = b"tree " + tree.hex().encode() + b"\n"
        if parent:
            headers += b"parent " + parent.hex().encode() + b"\n"
        return add("commit", headers + b"author " + ident + b"committer " + ident + b"\n" + text + b"\n")

    blob = add("blob", b"neutral")
    first = add("tree", b"100644 " + old + b"\0" + blob)
    base = bytes.fromhex("a" * 40) if missing else None
    parent = commit(first, base, message)
    head = commit(add("tree", b""), parent, b"neutral")
    if tag:
        head = add("tag", b"object " + head.hex().encode() + b"\ntype commit\ntag nonexistent\n\n" + tag)
    if extra_tree:
        add("tree", b"100644 UKDS.dat\0" + blob)
    pack = b"PACK" + struct.pack(">II", 2, len(objects)) + b"".join(objects)
    pack += hashlib.sha1(pack).digest()
    header = b"# v2 git bundle\n" + (b"-" + base.hex().encode() + b" base\n" if base else b"")
    data = header + head.hex().encode() + b" " + ref.encode() + b"\n\n" + pack
    (a.internal / BUNDLE).write_bytes(data)
    doc = manifest(a)
    doc["git"].update(bundle_bytes=len(data), bundle_heads={ref: head.hex()})
    update(a, doc)
    return pack


@pytest.mark.parametrize("kwargs", [
    {"old": b"FRS-2019.csv"}, {"message": b"nonexistent WAS source"}, {"tag": b"nonexistent ETB input"},
    {"extra_tree": True},
])
def test_history_including_unreferenced_trees(synthetic, kwargs):
    a = synthetic()
    history(a)
    assert dry(a)["batch_archives"] == 1
    history(a, **kwargs)
    held(a, "history", "FRS-2019")


#: Everyday words that are also survey names. Every prompt, transcript or message has some.
ORDINARY = ("The build was red.", "it was\nslow", "three add-ons", "git lfs pull", "GIT_LFS_SKIP_SMUDGE=1",
            "filter=lfs diff=lfs")
SURVEYS = ("the WAS", "WAS round 7", "/nonexistent/was/person.tab", "was_2018.tab", "was-2018", "was.csv",
           "an ONS table", "ons_population.csv", "LFS microdata", "the lfs quarter", "Wealth and assets survey",
           "frs2019.csv", "lcfs2021_22.dta")


@pytest.mark.parametrize("text", ORDINARY)
def test_everyday_words_in_prose_do_not_keep_an_archive_here(synthetic, text):
    a = synthetic()
    stored(a, "prompt.md", text.encode())
    history(a, message=text.encode(), tag=text.encode())
    assert dry(a)["batch_archives"] == 1
    stored(a, "attempt/stream.jsonl", json.dumps({"text": text}).encode() + b"\n")
    assert dry(a)["batch_archives"] == 1
    (a.internal / "rows.json").write_text(json.dumps(a.rows(message=text)))
    assert dry(a)["batch_archives"] == 1


@pytest.mark.parametrize("text", SURVEYS)
def test_surveys_in_prose_still_keep_an_archive_here(synthetic, text):
    a = synthetic()
    stored(a, "prompt.md", b"neutral")
    history(a)
    assert dry(a)["batch_archives"] == 1
    stored(a, "prompt.md", text.encode())
    held(a, "records", text)
    stored(a, "prompt.md", b"neutral")
    history(a, message=text.encode())
    held(a, "history", text)


@pytest.mark.parametrize("path", ["was.txt", "notes/what-was-wrong.md", "add-ons/list.md", "lfs/pointer", "frs2019.csv"])
def test_paths_match_every_name_in_any_case(synthetic, path):
    a = synthetic(1, bundle=False)
    stored(a, path, b"neutral")
    held(a, "name", path)


def test_an_operators_own_pattern_is_strict_in_prose_too(synthetic):
    a = synthetic(1, bundle=False)
    stored(a, "prompt.md", b"The build was red.")
    assert dry(a)["batch_archives"] == 1
    a.cleared.write_text(json.dumps({"repositories": [manifest(a)["git"]["common"]], "patterns": ["was"]}))
    held(a, "records", "was red")


@pytest.mark.parametrize("path, rule", [("logs/HEAD", None), ("COMMIT_EDITMSG", None), ("HEAD", "history")])
def test_a_registrations_messages_are_prose_and_its_refs_are_not(synthetic, path, rule):
    a = synthetic(1, bundle=False)
    doc = manifest(a)
    doc["trees"]["admin"] = doc["trees"].pop("job")
    data = b"commit: say what was wrong\n" if rule is None else b"ref: refs/heads/what-was-wrong\n"
    entry = doc["trees"]["admin"]["entries"][0]
    entry.update(p=path, size=len(data), sha256=hashlib.sha256(data).hexdigest())
    (a.internal / "files" / entry["store"]).write_bytes(data)
    update(a, doc)
    if rule:
        held(a, rule, "what-was-wrong")
    else:
        assert dry(a)["batch_archives"] == 1


@pytest.fixture
def policy(tmp_path):
    path = tmp_path / "nonexistent-cleared"
    path.write_text('{"repositories":[]}')
    return screen.load(path)


# Each input is the sole evidence in a free-text body. The controls also
# pin the Unicode boundaries, deliberate omissions and conservative holds.
@pytest.mark.parametrize("ordinary,evidence", [
    ("The build was red.", "the was round 7 microdata"),
    ("it was\nslow", "use ons weights"), ("Was it?", "Was wave 2"),
    ("three add-ons", "oNs data"), ("it was fine", "was’s weights"),
    ("the build was ready", "was's files"), ("onset", "ons's files"),
    ("add-ons", "ons's survey"), ("it was blank", "the ons 2021 release"),
    ("Was it ready?", "the was data from 2021"), ("it was green", "dataset from the was"),
    ("it was green", "was raw input weights"), ("it was red", "release from was"),
    ("it was clear", "microdata from was"), ("it was clear", "was sample survey"),
    ("it was clear", "the was round"), ("it was clear", "was 3 more words wave"),
    ("it was clear", "'was'"), ("add-ons", "(ons)"), ("Was it?", "[was]"),
    ("Was it?", "**was**"), ("wasp", "$was"), ("add-ons", "${ons}"),
    ('{"wasp":"raw"}', '{"was":"raw"}'), ('{"source":"one"}', '{"source":"ons"}'),
    ("wass", "WAS"), ("onss", "ONS"), ("lfss", "the lfs quarter"),
    ("wasdata", "WAS’s weights"), ("myons", "ons"), ("rawwas2019", "$lfs"),
    ("frsfile", "LFS pointer"), ("wasp-wave7.tab", "was-wave7.tab"),
    ("one-release.csv", "ons-release.csv"), ("nonexistent-r7.dta", "was-r7.dta"),
    ("nonexistent-round-7.dta", "was-round-7.dta"), ("neutral.w7.tab", "was.w7.tab"),
    ("wasp-2018", "was-2018"), ("wasp_2018.tab", "was_2018.tab"),
    ("/nonexistent/", "/was/"), ("file_one", "file_ons"),
    ("/data/raw-wasp-v2.csv", "/data/raw-was-v2.csv"), ("/tmp/raw-wasp", "/tmp/raw-was"),
    (r"C:\data\wasp\person.tab", r"C:\data\was\person.tab"),
    ("/data/one-release.csv", "/data/ons-release.csv"), ("/tmp/raw-wasp/", "/tmp/raw-was/"),
    (r"C:\wasp.csv", r"C:\was.csv"), ("C:wasp", "C:was"),
    ("cd wasp", "cd was"), ("cd 'wasp'", "cd 'was'"), ("cd wasp", 'cd "was"'),
    ("nonexistent", "was-file"), ("nonexistent", "was_file"), ("nonexistent", "raw-was"),
    ("nonexistent", "raw_was"), ("nonexistent", "was.txt"), ("nonexistent", "was/child"),
    ("nonexistent", "/tmp/was"), ("nonexistent", r"was\foo"), ("nonexistent", r"dir\was"),
    ("nonexistent", "/data/was-wave7.tab"), ("nonexistent", "add-ons.csv"),
    ("https://x/neutral", "https://x/raw-ons-wave2.csv"), ("https://x/", "https://x/?survey=ons"),
    ("[raw](neutral.tab)", "[raw](was-wave7.tab)"), ("https://x/neutral", "https://x/was/raw"),
    ("one.gov.uk", "ons.gov.uk"), ("[raw](neutral)", "[raw](was)"),
    ("git lfs pull", "--survey=LFS"), ("git-lfs", "DATA=lfs.csv"),
    ("GIT_LFS_SKIP_SMUDGE=1", "digit-LFS.csv"), ("filter=lfs diff=lfs", "git\nLFS microdata"),
    ("git lfs", "git\nLFS"), ("git-lfs pull", "legit lfs survey"),
    ("git  lfs pull", "git/lfs/source.csv"), ("merge=lfs", "source=LFS2021"),
    ("git lfs", "git LFS2021"), ("git-lfs", "git-lfs.csv"), ("filter=lfs", "filter=lfs.csv"),
    ("diff=lfs", "mydiff=lfs"), ("git-lfs", "digit-LFS"), ("git lfs", "legit lfs"),
    ("git lfs", "git/lfs/"), ("git lfs", "git—lfs"), ("git lfs", "git_lfs"),
    ("git lfs", "git lfs/raw"), ("git-lfs", "/nonexistent/git-lfs"),
    ("GIT_LFS_PATH", "NOTGIT_LFS_PATH"), ("git-lfs", "GIT_LFS_"),
    ("git lfs pull", "git -C repo lfs pull"), ("git lfs", "filter.lfs.smudge"),
    ("xfrs123456789", "frs1"), ("xfrs123456789", "frs12345678"), ("2019xfrs", "frs20192020"),
    ("frsfile", "frs_2019_20"), ("frsfile", "FRS-2019/20"), ("frsfile", "frs-2021v2.csv"),
    ("frsfile", "frs1920"), ("frsfile", "frs19_20"), ("frsfile", "frs2019.csv"),
    ("lcfsfile", "lcfs2021_22.dta"), ("wasp7.tab", "was7.tab"), ("onss", "ons42"),
    ("xhbai2021v222", "hbai2021v2"), ("xfrs2021v2data", "frs2021v2.csv"),
    ("xlfs2021q5", "lfs2021q1"), ("xfrs19q0", "frs19q1"), ("waswave1", "wasW7.tab"),
    ("xwas7abc", "WAS7a"), ("frs²", "frs９９"), ("éfrs", "frs٢٠١٩"),
    ("frsé", "frſ"), ("ｗａｓ", "WAſ"), ("wa\ns", "ſpi"), ("FR\nS", "spı"),
    ("F.R.S.", "e\u0301FRS"), ("F-R-S", "Family\nResources Survey"),
    ("wealth of nations", "wealth and\nassets survey"), ("wealth of nations", "Wealth & Assets Survey"),
    ("wealth of nations", "Wealth&Assets\nSurvey"), ("living expenses", "Living Costs & Food Survey"),
    ("living expenses", "Living Costs and Food Survey"), ("hours", "Annual Survey of Hours & Earnings"),
    ("hours", "Annual Survey of Hours and Earnings"), ("family", "Family Resource Survey"),
    ("APS", "Annual Population Survey"), ("HSE", "Health Survey for England"),
    ("ELSA", "English Longitudinal Study of Ageing"), ("NCDS", "Families and Children Study"),
    ("MCS", "Families & Children Study"), ("CSEW", "QLFS"), ("UK-HL", "UKLFS"),
    ("SRS", "APSP"), ("APPS", "apsp"), ("/dev/spi0", "spi2019"),
    ("spi1", "spi201920"), ("spi0.0", "spi20192020"), ("SPI12345678", "SPI bus"),
    ("java.util.Service", "java.util.spi.ToolProvider"), ("character", "ETB character"),
    ("Amazon store", "Amazon EFS"), ("cache", "SLC cache"), ("NAND", "SLC NAND"),
    ("app.tmp", "app.dwp"), ("data centre", "UK data centre"),
])
def test_prose_pairs(policy, ordinary, evidence):
    policy.check(ordinary, "records", prose=True)
    with pytest.raises(screen.Hold, match="excluded job record"):
        policy.check(evidence, "records", prose=True)


@pytest.mark.parametrize("text,pattern", [
    ("it was fine", "was"), ("three add-ons", "ons"), ("git lfs", "lfs"), ("spi1", "spi"),
])
def test_operator_overrides_every_exception(policy, text, pattern):
    policy.check(text, "records", prose=True)
    policy.path.write_text(json.dumps({"repositories": [], "patterns": [pattern]}))
    with pytest.raises(screen.Hold, match="excluded job record"):
        screen.load(policy.path).check(text, "records", prose=True)


@pytest.mark.parametrize("key", ["prompt", "message", "text", "note", "notes"])
def test_only_free_text_values_allow_prose(policy, key):
    scan = screen._Scan(policy)
    scan.strings({key: "it was fine"}, "records")
    for record in ({key: "was-wave7.tab"}, {"other": "it was fine"}, {"was": "neutral"},
                   {key: {"argv": ["was"]}}, {"command": [{key: "was"}]}, {"push_branch": {key: "was"}},
                   {"arguments": [{key: "was"}]}, {key: ["was"]}):
        with pytest.raises(screen.Hold, match="excluded job record"):
            scan.strings(record, "records")


@pytest.mark.parametrize("field,value", [
    ("workdir", "/project/raw-was-wave7"), ("worktree", "/w/uk-ons-data"), ("cwd", "/repo/uk-ons-data"),
    ("push_branch", "import-was-data"), ("command", "read was-wave7.tab"), ("argv", ["cat", "ons-table.csv"]),
    ("unknown", "was"), ("prompt_path", "was"), ("source", "ons"),
])
def test_structured_rows_are_strict(synthetic, field, value):
    a = synthetic(1, bundle=False)
    rows = a.internal / "rows.json"
    rows.write_text(json.dumps(a.rows(provider={field: "neutral"})))
    assert dry(a)["batch_archives"] == 1
    for datum in (value, ["was"] if field == "argv" else "was"):
        rows.write_text(json.dumps(a.rows(provider={field: datum})))
        held(a, "records")


@pytest.mark.parametrize("leaf", ["launch.json", "stdout", "stream.jsonl", "stream.frozen-nonexistent.jsonl"])
def test_nested_provider_fields(synthetic, leaf):
    a = synthetic(1, bundle=False)
    for key in ("text", "command", "unknown", "cwd", "argv"):
        value = ["was"] if key == "argv" else "it was fine"
        raw = json.dumps({"item": {"notes": [{key: value}]}}).replace("was", r"w\u0061s")
        stored(a, "attempt/" + leaf, raw.encode())
        if key == "text":
            assert dry(a)["batch_archives"] == 1
        else:
            held(a, "records")


@pytest.mark.parametrize("leaf", ["command.txt", "cmd", "argv", "cwd", "workdir", "working-directory", "launch"])
def test_standalone_command_and_directory_records(synthetic, leaf):
    a = synthetic(1, bundle=False)
    for path in ("prompt.md", leaf):
        stored(a, path, b"it was fine")
        if path == leaf:
            held(a, "records")
        else:
            assert dry(a)["batch_archives"] == 1


def test_chunk_boundaries_and_deadline(policy, monkeypatch):
    scan = screen._Scan(policy)
    pad = "x " * (screen._CHUNK // 2 - 1)
    for token in ("frsx", "it was fine", "git lfs", "xfrs123456789"):
        scan.check(pad + token, "records", prose=True)
    for token in ("frs", "WAS", "was_2019", "Family" + "-" * (screen._CHUNK * 2) + "Resources Survey"):
        with pytest.raises(screen.Hold, match="excluded job record"):
            scan.check(pad + token, "records", prose=True)
    edge = "x " * (screen._CHUNK // 2 - 2) + " "
    scan.check(edge + "frsx", "records", prose=True)
    scan.check("x" * (screen._CHUNK - 160) + "frs" + "x" * 157 + " neutral", "records", prose=True)
    for suffix in ("-" * screen._CHUNK, ".csv"):
        with pytest.raises(screen.Hold, match="excluded job record"):
            scan.check(edge + "frs" + suffix, "records", prose=True)
    clock = iter((scan.deadline - 1, scan.deadline + 1))
    monkeypatch.setattr(screen.time, "monotonic", lambda: next(clock))
    with pytest.raises(screen.Hold, match="screening limit"):
        scan.check("-" * screen._CHUNK + "frs", "records", prose=True)


@pytest.mark.parametrize("leaf", ["command.json", "workdir.json", "argv.jsonl"])
def test_standalone_structured_commands_are_strict(synthetic, leaf):
    a = synthetic(1, bundle=False)
    for body in (b'{"text":"it was fine"}', br'{"text":"it w\u0061s fine"}'):
        stored(a, "launch.json", body)
        assert dry(a)["batch_archives"] == 1
        stored(a, leaf, body)
        held(a, "records")


def test_wire_phrases_and_separate_decoded_bodies(synthetic):
    a = synthetic(1, bundle=False)
    stored(a, "stdout", b'{"text":"it was fine"}\n{"text":"git lfs"}')
    assert dry(a)["batch_archives"] == 1
    stored(a, "stdout", b'{"family":"resources survey"}')
    held(a, "records")


def test_referenced_prompt_and_standalone_command_overlap(synthetic):
    a = synthetic(1, bundle=False)
    doc = manifest(a)
    doc["trees"]["job"]["original"] = "/nonexistent-job"
    update(a, doc)
    for leaf in ("notes", "command.txt"):
        (a.internal / "rows.json").write_text(json.dumps(a.rows(prompt_path="/nonexistent-job/" + leaf)))
        stored(a, leaf, b"it was fine")
        if leaf == "notes":
            assert dry(a)["batch_archives"] == 1
        else:
            held(a, "records")


def test_archive_name_and_locked_skips(synthetic, monkeypatch):
    a = synthetic(1, bundle=False)
    assert dry(a)["batch_archives"] == 1
    original = a.internal
    a.name = "nonexistent-add-ons"
    original.rename(a.internal)
    held(a, "name", a.name)
    b = synthetic(1, bundle=False)
    on_lock(monkeypatch, lambda _: monkeypatch.setattr(off, "_offload_skip", lambda *args: ("it was fine", None)))
    result = b.offload()
    assert result["rule"] == "name" and "it was fine" not in json.dumps(result)


def test_skip_after_copy_keeps_strict_names(synthetic, monkeypatch):
    a = synthetic(1, bundle=False)

    def change(step):
        if step == "verified":
            monkeypatch.setattr(off, "_offload_skip", lambda *args: ("it was fine", None))

    monkeypatch.setattr(off, "HOOK", change)
    result = a.offload()
    assert result["rule"] == "name" and "it was fine" not in json.dumps(result)


def test_strict_suffixes_and_context_limits(policy):
    for clear, hold in (("spi0.0", "spi2019"), ("spi1", "spi202021"), ("xfrs123456789", "frs12345678"),
                        ("frsx", "frs1"), ("xfrs19q5", "frs19q4"), ("wasp", "wasW7.tab"),
                        ("xfrs2021v222", "frs2021v2.csv")):
        policy.check(clear, "name")
        with pytest.raises(screen.Hold, match="excluded archive"):
            policy.check(hold, "name")
    for value in ("cd" + " " * 300 + "was", "was" + " " * 300 + "wave", "it was fine\nLFS"):
        with pytest.raises(screen.Hold, match="excluded job record"):
            policy.check(value, "records", prose=True)


@pytest.mark.parametrize("path", [
    "COMMIT_EDITMSG", "MERGE_MSG", "SQUASH_MSG", "TAG_EDITMSG", "EDIT_DESCRIPTION",
    "rebase-apply/message", "rebase-merge/message",
])
def test_exact_admin_messages(policy, path):
    scan = screen._Scan(policy)
    scan.admin(path, "it was fine")
    for strict in ("refs/worktree/" + path, "refs/worktree/other_msg", "HEAD", "refs/heads/nonexistent",
                   "OTHER_EDITMSG", "OTHER_MSG", "commit_editmsg", "other/" + path):
        with pytest.raises(screen.Hold, match="excluded Git"):
            scan.admin(strict, "it was fine")
    with pytest.raises(screen.Hold, match="excluded Git"):
        scan.admin(path, "was-wave7.tab")


@pytest.mark.parametrize("line", [
    "checkout: moving from raw-was-data to main", "checkout: moving from was to main",
    "checkout: moving from main to was", "merge was", "branch: Created from was",
    "Branch: renamed was to main", "rename main to was", "reset: moving to was", "unknown: it was fine",
    "unknown\tcommit: it was fine",
])
def test_reflog_routes(policy, line):
    scan = screen._Scan(policy)
    prefix = "0" * 40 + " " + "a" * 40 + " nonexistent <nonexistent@example.invalid> 0 +0000\t"
    scan.admin("logs/HEAD", prefix + "commit: it was fine\n")
    scan.admin("logs/refs/heads/nonexistent", prefix + "commit (amend): three add-ons\n")
    for bad in (line, prefix + line, prefix + "commit: was-wave7.tab",
                prefix.replace("nonexistent <", "was <") + "commit: OK"):
        with pytest.raises(screen.Hold, match="excluded Git"):
            scan.admin("logs/HEAD", bad)


@pytest.mark.parametrize("line", [
    "# Changes to be committed:\n#   modified:   was", "modified:   raw-was-data.csv",
    "modified:   was", "new file: was", "renamed: was to neutral", "deleted: was",
    "Merge branch 'uk-ons-import'", "Merge branch was", "# Changes to be committed: was",
])
def test_generated_message_lines(policy, line):
    scan = screen._Scan(policy)
    for path, prefix in (("MERGE_MSG", ""), ("logs/HEAD", "commit: ")):
        scan.admin(path, prefix + "it was fine")
        with pytest.raises(screen.Hold, match="excluded Git"):
            scan.admin(path, prefix + line)


@pytest.mark.parametrize("kind,header", [
    ("commit", "author was"), ("commit", "mergetag was"), ("commit", "mergetag object 0\n tag was"),
    ("tag", "tag ons-release"), ("tag", "tag was"), ("tag", "tagger was"),
    ("tag", "object was"), ("tag", "type was"),
])
def test_object_headers_and_messages(policy, kind, header):
    bundle = screen._Bundle(screen._Scan(policy), {})
    target = b"t" * 20
    obj = b"o" * 20
    bundle.objects[target] = b"tree", b""
    first = ("tree " + target.hex() if kind == "commit" else "object " + target.hex() + "\ntype tree")

    def inspect(field, body):
        bundle.objects[obj] = kind.encode(), f"{first}\n{field}\n\n{body}".encode()
        bundle.inspect({obj})

    inspect("tag neutral", "it was fine")
    for field, body in [(header, "neutral"), ("tag neutral", "was-wave7.tab"), ("tag neutral", "modified: was")]:
        with pytest.raises(screen.Hold, match="excluded Git"):
            inspect(field, body)


@pytest.mark.parametrize("pattern", ["v2 git bundle", "alpha " + "a" * 40])
def test_original_bundle_header_operator_check(policy, pattern):
    header = b"# v2 git bundle\n-" + b"b" * 40 + b" it was fine alpha\n" + b"a" * 40 + b" refs/heads/main\n\n"
    # The neutral header reaches the missing repository before any Git call.
    for literal, error in (("absent", FileNotFoundError), (pattern, screen.Hold)):
        policy.path.write_text(json.dumps({"repositories": [], "patterns": [literal]}))
        bundle = screen._Bundle(screen._Scan(screen.load(policy.path)),
                                {"common": "/nonexistent-screen-repo", "bundle_heads": {}})
        with pytest.raises(error) as exc:
            bundle.check(header)
        if error is screen.Hold:
            assert exc.value.rule == "history"


@pytest.mark.parametrize("line", [
    b"@" + b"was", b"a" * 40 + b" was", b"-" + b"b" * 40 + b" modified: was",
    b"-" + b"b" * 40 + b" raw-was.csv",
])
def test_bundle_line_routes(policy, line):
    git = {"common": "/nonexistent-screen-repo", "bundle_heads": {}}
    neutral = b"# v3 git bundle\n@object-format=sha1\n-" + b"b" * 40 + b" it was fine\n"
    head = b"a" * 40 + b" refs/heads/main\n\n"
    with pytest.raises(FileNotFoundError):
        screen._Bundle(screen._Scan(policy), git).check(neutral + head)
    with pytest.raises(screen.Hold, match="excluded Git"):
        screen._Bundle(screen._Scan(policy), git).check(neutral + line + b"\n" + head)


@pytest.mark.parametrize("mode", [b"100644", b"120000"])
def test_tree_name_or_symlink_target_is_strict(policy, mode):
    bundle = screen._Bundle(screen._Scan(policy), {})
    oid = b"x" * 20
    for value in (b"neutral", b"was"):
        name, body = (value, b"neutral") if mode == b"100644" else (b"neutral", value)
        bundle.objects[oid] = b"blob", body
        entry = mode + b" " + name + b"\0" + oid
        if value == b"neutral":
            bundle.tree(entry)
        else:
            with pytest.raises(screen.Hold, match="excluded Git"):
                bundle.tree(entry)


@pytest.mark.parametrize("route", ["zip", "tar", "link", "pax"])
def test_container_metadata_is_strict(policy, route):
    scan = screen._Scan(policy)
    for value in ("neutral", "was"):
        if route == "zip":
            data = nested_zip(value)
        else:
            raw = io.BytesIO()
            with tarfile.open(fileobj=raw, mode="w") as archive:
                item = tarfile.TarInfo(value if route == "tar" else "neutral")
                if route == "link":
                    item.linkname = value
                if route == "pax":
                    item.pax_headers = {"text": value}
                archive.addfile(item)
            data = raw.getvalue()
        if value == "neutral":
            scan.container("nonexistent.tar", data)
        else:
            with pytest.raises(screen.Hold, match="excluded container"):
                scan.container("nonexistent.tar", data)


@pytest.mark.parametrize("route", ["summary", "original", "link", "ref"])
def test_manifest_and_summary_stay_strict(synthetic, route):
    a = synthetic(1, bundle=False)
    assert dry(a)["batch_archives"] == 1
    doc = manifest(a)
    if route == "summary":
        summary = a.internal / "summary.json"
        summary.write_text(json.dumps({**json.loads(summary.read_bytes()), "text": "it was fine"}))
    else:
        if route == "original":
            doc["trees"]["job"]["original"] = "/nonexistent/three add-ons"
        elif route == "link":
            doc["trees"]["job"]["entries"].append({"p": "neutral", "sig": {"t": "l"}, "link": "was"})
        else:
            doc["git"]["bundle_heads"] = {"was": "a" * 40}
        update(a, doc)
    held(a, "name")


@pytest.mark.parametrize("source", ["failure", "log"])
@pytest.mark.parametrize("detail", [
    "files/raw-was-data.csv: refusing an external entry this offload did not create",
    "[Errno 13] Permission denied: 'ons-release'", "nonexistent: it was fine",
])
def test_error_details_are_strict(synthetic, monkeypatch, source, detail):
    a = synthetic(1, bundle=False)
    for message in ("neutral failure", detail):
        def fail(*args):
            raise OSError(message)

        with monkeypatch.context() as patch:
            patch.setattr(off, "_offload_one", fail if source == "failure" else lambda *args: {"outcome": "verified"})
            if source == "log":
                patch.setattr(off, "_log", fail)
            result = a.offload()
        key = "error" if source == "failure" else "log_error"
        assert result[key] == (screen.REASONS["unreadable"] if message == detail else message)
        log = a.internal.parent / off.LOG
        assert detail not in json.dumps(result) + (log.read_text() if log.exists() else "")


def test_skip_reasons_are_strict(synthetic, monkeypatch):
    a = synthetic(1, bundle=False)
    for reason in ("neutral", "it was fine"):
        monkeypatch.setattr(off, "_offload_skip", lambda *args: (reason, None))
        if reason == "neutral":
            assert dry(a)["skipped"][0]["reason"] == reason
        else:
            held(a, "name", reason)


def test_extra_ref_in_header_only(synthetic):
    a = synthetic()
    history(a)
    doc = manifest(a)
    head = doc["git"]["bundle_heads"][REF].encode()
    data = (a.internal / BUNDLE).read_bytes().replace(b"\n\n", b"\n" + head + b" refs/tags/spi-copy\n\n", 1)
    (a.internal / BUNDLE).write_bytes(data)
    doc["git"]["bundle_bytes"] = len(data)
    update(a, doc)
    held(a, "history", "spi-copy")


def test_missing_base_commit(synthetic):
    a = synthetic()
    history(a, missing=True)
    held(a, "git")


def test_missing_repository(synthetic):
    a = synthetic()
    common = Path(manifest(a)["git"]["common"])
    common.rename(common.with_name("nonexistent-gone"))
    held(a, "git")


def test_name_only_in_pack_of_cleared_nested_repository(synthetic):
    source = synthetic()
    pack = history(source, old=b"SPI-2021")
    a = synthetic(1, bundle=False)
    stored(a, "nested/.git/objects/pack/nonexistent.pack", pack)
    doc = manifest(a)
    doc["trees"]["job"]["original"] = "/nonexistent-root"
    update(a, doc)
    a.cleared.write_text(json.dumps({"repositories": [doc["git"]["common"], "/nonexistent-root/nested/.git"]}))
    held(a, "git", "SPI-2021")


@pytest.mark.parametrize("payload,level", [
    (b"tree 0\0", -1),
    (b"blob 5\0hello", 0),
    (b"blob 5\0hello", 1),
    (b"commit 12\0tree 0000000", 6),
    (b"tag 10\0object 000", 9),
    (b"blob 6400\0" + b"".join(hashlib.sha256(str(i).encode()).digest() for i in range(200)), 6),
])
def test_renamed_loose_object(synthetic, payload, level):
    a = synthetic(1, bundle=False)
    compressed = zlib.compress(payload, level)
    if len(payload) > 4096:
        assert len(compressed) > 4096
    stored(a, "neutral", compressed)
    held(a, "git")


def test_padded_loose_object_is_still_held_as_git(synthetic):
    # 15,000 empty non-final stored blocks (>64 KiB) before a valid loose Git object.
    body = b"blob 1\0x"
    raw_final = b"\x01" + struct.pack("<HH", len(body), len(body) ^ 0xFFFF) + body
    padded = b"\x78\x01" + (b"\x00\x00\x00\xff\xff" * 15000) + raw_final + struct.pack(">I", zlib.adler32(body) & 0xFFFFFFFF)
    assert len(padded) > 65536 and zlib.decompress(padded) == body
    a = synthetic(1, bundle=False)
    stored(a, "neutral", padded)
    held(a, "git")


@pytest.mark.parametrize("corrupt", [
    "bad_checksum",
    "missing_checksum",
    "small_post_header_error",
    "text_level6_post_header_error",
    "padded_text_level6_error",
])
def test_corrupt_loose_object_is_still_held_as_git(synthetic, corrupt):
    if corrupt in ("bad_checksum", "missing_checksum"):
        raw = zlib.compress(b"blob 5\0hello")
        data = raw[:-1] + bytes([raw[-1] ^ 1]) if corrupt == "bad_checksum" else raw[:-4]
    elif corrupt == "small_post_header_error":
        # Flipping byte 14 raises zlib.error in the same slice after "blob 5\0" decodes.
        raw = zlib.compress(b"blob 5\0hello", 6)
        data = raw[:14] + bytes([raw[14] ^ 0xFF]) + raw[15:]
        with pytest.raises(zlib.error):
            zlib.decompressobj(-15).decompress(data[2:])
    elif corrupt == "text_level6_post_header_error":
        # Compressible text body so level 6 uses Huffman blocks and byte 41 flip raises zlib.error.
        text = ("line of realistic source code and prose\n" * 400).encode()
        raw = zlib.compress(f"blob {len(text)}\0".encode() + text, 6)
        data = raw[:41] + bytes([raw[41] ^ 0xFF]) + raw[42:]
        with pytest.raises(zlib.error):
            zlib.decompressobj(-15).decompress(data[2:])
    else:
        # >4096 bytes of empty stored blocks before a level-6 loose Git object with a zlib.error flip.
        text = ("line of realistic source code and prose\n" * 400).encode()
        body = f"blob {len(text)}\0".encode() + text
        raw_comp = zlib.compress(body, 6)
        padded = b"\x78\x01" + (b"\x00\x00\x00\xff\xff" * 1000) + raw_comp[2:]
        flip = 2 + 5000 + (41 - 2)
        data = padded[:flip] + bytes([padded[flip] ^ 0xFF]) + padded[flip + 1:]
        with pytest.raises(zlib.error):
            zlib.decompressobj(-15).decompress(data[2:])
    a = synthetic(1, bundle=False)
    stored(a, "neutral", data)
    held(a, "git")


@pytest.mark.parametrize("data", [
    zlib.compress(b"PACK\x00\x00\x00\x02\x00\x00\x00\x00" + b"payload" * 40),
    zlib.compress(b"PACK\x00\x00\x00\x02\x00\x00\x00\x00" + b"payload" * 40)[:-2],
    zlib.compress(b"# v2 git bundle\n0000000000000000000000000000000000000000 HEAD\n\n")[:-3],
])
def test_compressed_pack_or_bundle_is_held_as_git(synthetic, data):
    a = synthetic(1, bundle=False)
    stored(a, "neutral", data)
    held(a, "git")


@pytest.mark.parametrize("data", [
    zlib.compress(b"plain non-git compressed payload"),
    zlib.compress(b"plain non-git compressed payload")[:-2],  # truncated checksum
    zlib.compress(b"plain non-git compressed payload")[:-1] + b"\xfftrailing",  # bad checksum + trailing
    zlib.compress(b"a longer non-git compressed stream " * 20)[:30],  # truncated mid-body
    zlib.compress(b"\0" * (2 << 20)),  # large stream capped at 64 KiB output -> opaque
])
def test_non_git_zlib_stream_is_held_as_opaque(synthetic, data):
    a = synthetic(1, bundle=False)
    stored(a, "neutral", data)
    held(a, "opaque")


def _zdict_compress(payload: bytes, zdict: bytes, *, level: int = 6, wbits: int = 15) -> bytes:
    comp = zlib.compressobj(level=level, wbits=wbits, zdict=zdict)
    out = comp.compress(payload) + comp.flush()
    assert out[1] & 32
    return out


@pytest.mark.parametrize("data", [
    _zdict_compress(b"blob 5\0hello", b"blob 5\0hello"),  # exact dict match (0x78bb, FDICT=1)
    _zdict_compress(b"blob 5\0hello", b"blob 5\0"),  # partial dict match
    _zdict_compress(b"blob 5\0hello", b"blob 5\0hello", level=1, wbits=11),  # b"80..." header (FDICT=1)
    _zdict_compress(b"plain payload with preset dictionary", b"preset dictionary")[:-4],  # truncated checksum
    _zdict_compress(b"blob 5\0hello", b"blob 5\0hello")[:8],  # 8-byte truncated FDICT=1 stream
    _zdict_compress(b"", b"dict"),  # smallest complete FDICT=1 stream (12 bytes)
    b"80a1b2c3d4e5f6789012345678901234567890ab\x00",  # FDICT=1 header + NUL byte stays held
    b"80" + b"a" * 70000 + b"\x00",  # control byte past first 64 KiB chunk stays held
    b"80a1b2c3\xc3",  # truncated trailing UTF-8 sequence stays held
])
def test_preset_dictionary_zlib_stream_is_held_as_opaque(synthetic, data):
    a = synthetic(1, bundle=False)
    stored(a, "neutral", data)
    held(a, "opaque")


@pytest.mark.parametrize("data", [
    b"80a1b2c3d4e5f6789012345678901234567890ab\n",  # 0x3830 % 31 == 0 (FDICT=1)
    b"80" + b"a" * 65533 + "é".encode("utf-8") + b"\n",  # FDICT=1 plain UTF-8 crossing 64 KiB boundary
    b"80",
    b"HKEY_LOCAL_MACHINE\\Software\\Example\\Setting\n",  # 0x484b % 31 == 0 (FDICT=0)
    b"x^ plain text starting with a valid FDICT=0 zlib header\n",  # 0x785e % 31 == 0 (FDICT=0)
    b"hC plain text starting with a valid FDICT=0 zlib header\n",  # 0x6843 % 31 == 0 (FDICT=0)
])
def test_zlib_header_prefix_does_not_false_hold_as_loose_git_object(synthetic, data):
    a = synthetic(1, bundle=False)
    stored(a, "neutral", data)
    assert dry(a)["batch_archives"] == 1


@pytest.mark.parametrize("change", ["policy", "rows"])
def test_recheck_under_lock_before_copy(synthetic, monkeypatch, change):
    a = synthetic(1, bundle=False)
    original = off.plan

    def replace(root, name, **kwargs):
        if (a.internal.parent / f".lock.{name}").exists():
            if change == "policy":
                a.cleared.write_bytes(a.cleared.read_bytes() + b"\n")
            else:
                (a.internal / "rows.json").write_text(json.dumps(a.rows(prompt="FRS")))
        return original(root, name, **kwargs)

    monkeypatch.setattr(off, "plan", replace)
    report = a.report()
    assert report["batch_archives"] == 1
    rule = "changed" if change == "policy" else "records"
    assert report["screen"][rule]["count"] == 1
    assert report["results"][0]["outcome"] == "skipped"
    assert a.name not in json.dumps(report)
    assert not (a.internal.parent / off.LOG).exists()
    assert not a.external.exists() and not (a.internal / off.STUB).exists()


def interrupt_at(a: Archive, monkeypatch, step: str) -> None:
    class Interrupted(BaseException):
        pass

    def interrupt(current):
        if current == step:
            raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(off, "HOOK", interrupt)
        with pytest.raises(Interrupted):
            a.offload()


def observe_writes(monkeypatch):
    # Inspect actual writes, including temporaries removed on failure.
    written = bytearray()
    write = os.write

    def observe(fd, data):
        count = write(fd, data)
        written.extend(data[:count])
        return count

    monkeypatch.setattr(os, "write", observe)
    return written


@pytest.mark.parametrize("resume", [False, True])
def test_rejected_bytes_never_reach_a_staging_write(synthetic, monkeypatch, resume):
    a = synthetic(1, bundle=resume)
    relative = BUNDLE if resume else next(iter(a.payloads))
    changed = b"!" * len(a.payloads[relative])
    source = a.internal / relative
    if resume:
        interrupt_at(a, monkeypatch, "copy-bundle")
        source.write_bytes(changed)
        # Screening can still read and verify the external bundle. A later
        # failed comparison must not stage the rejected internal version.
        digest = off._digest_at
        monkeypatch.setattr(off, "_digest_at", lambda fd, name, size:
                            None if name == BUNDLE else digest(fd, name, size))
    else:
        def change(step):
            if step == "stub-copying":
                source.write_bytes(changed)
        monkeypatch.setattr(off, "HOOK", change)

    written = observe_writes(monkeypatch)
    assert a.offload()["outcome"] == "failed"
    assert changed not in written
    assert source.read_bytes() == changed


def test_interrupted_copy_rescreens_and_refreshes_proof(synthetic, monkeypatch):
    a = synthetic(2, bundle=False)
    interrupt_at(a, monkeypatch, "copy-file")
    before = off.read_stub(a.root, a.name)
    assert before["state"] == "copying"
    assert before["screen"]["cleared_sha256"] == hashlib.sha256(a.cleared.read_bytes()).hexdigest()
    rows = a.internal / "rows.json"
    old = rows.read_bytes()
    rows.write_text(json.dumps(a.rows(prompt="uk-data")))
    assert a.offload(show_holds=True)["rule"] == "records"
    assert off.read_stub(a.root, a.name) == before
    assert len(list((a.internal / "files").iterdir())) == 2
    rows.write_bytes(old)
    a.cleared.write_bytes(a.cleared.read_bytes() + b"\n")
    assert a.offload()["outcome"] == "offloaded"
    stub = off.read_stub(a.root, a.name)
    assert stub["screen"] == {"result": "cleared", "manifest_sha256": stub["manifest_sha256"],
                              "cleared_sha256": hashlib.sha256(a.cleared.read_bytes()).hexdigest()}


def test_repair_screens_the_complete_internal_copy_against_the_current_policy(synthetic, monkeypatch):
    a = synthetic(1, bundle=False)
    stored(a, "prompt.md", b"nonexistent-private-input")
    interrupt_at(a, monkeypatch, "removing")
    before = off.read_stub(a.root, a.name)
    assert off.external_authoritative(before)
    external = next((a.external / "files").iterdir())
    external.write_bytes(b"damaged")
    policy = json.loads(a.cleared.read_bytes())
    a.cleared.write_text(json.dumps({**policy, "patterns": ["nonexistent-private-input"]}))

    result = a.offload(show_holds=True)

    assert result["rule"] == "records" and "private-input" not in json.dumps(result)
    assert off.read_stub(a.root, a.name) == before
    assert external.read_bytes() == b"damaged"
    assert next((a.internal / "files").iterdir()).read_bytes() == b"nonexistent-private-input"


def test_unexpected_error_and_deadline_are_holds(synthetic, monkeypatch):
    a = synthetic(1, bundle=False)
    with monkeypatch.context() as patch:
        patch.setattr(screen, "_SECONDS", 0)
        held(a, "limit")
    def fail(*args):
        raise RuntimeError("nonexistent private content")
    monkeypatch.setattr(screen._Scan, "container", fail)
    held(a, "unreadable", "nonexistent private content")


@settings(max_examples=35, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(st.tuples(st.sampled_from(["neutral", "frs", "prompt.md", "bad.zip"]),
                          st.binary(max_size=100)), min_size=1, max_size=5),
       st.sampled_from(["rows", "store", "container"]))
def test_adding_unreadable_material_never_grants_clearance(synthetic, entries, failure):
    a = synthetic(len(entries), bundle=False)
    doc = manifest(a)
    for entry, (path, data) in zip(doc["trees"]["job"]["entries"], entries):
        entry.update(p=path, size=len(data), sha256=hashlib.sha256(data).hexdigest())
        (a.internal / "files" / entry["store"]).write_bytes(data)
    update(a, doc)
    before = dry(a)["batch_archives"]
    if failure == "rows":
        (a.internal / "rows.json").write_bytes(b"{")
    else:
        extra = {"p": "nonexistent-extra.zip", "store": "nonexistent-extra", "size": 0,
                 "sha256": hashlib.sha256(b"").hexdigest()}
        doc["trees"]["job"]["entries"].append(extra)
        if failure == "container":
            (a.internal / "files" / extra["store"]).write_bytes(b"")
        update(a, doc)
    after = dry(a)["batch_archives"]
    assert after <= before and after == 0


def test_matched_archive_name_is_redacted(synthetic):
    a = synthetic(1, bundle=False)
    original = a.internal
    a.name = "nonexistent-secret-frs-job"
    original.rename(a.internal)
    held(a, "name", a.name)
    assert a.report(dry_run=True, show_holds=True)["skipped"][0]["archive"] == "[withheld]"


def test_missing_or_redirected_records_are_never_followed(synthetic):
    a = synthetic(1, bundle=False)
    rows = a.internal / "rows.json"
    moved = a.root / "nonexistent-alternate"
    rows.rename(moved)
    held(a, "unreadable")
    rows.symlink_to(moved)
    held(a, "unreadable")


def test_referenced_prompt_must_be_readable_even_under_another_name(synthetic):
    a = synthetic(1, bundle=False)
    doc = manifest(a)
    doc["trees"]["job"]["original"] = "/nonexistent-job"
    update(a, doc)
    rows = a.rows(prompt_path="/nonexistent-job/notes")
    (a.internal / "rows.json").write_text(json.dumps(rows))
    held(a, "unreadable")
    stored(a, "notes", b"nonexistent SPI input")
    held(a, "records")


@pytest.mark.parametrize("original", [None, "/nonexistent-elsewhere", "/nonexistent-job"])
def test_prompt_reference_requires_one_matching_job_file(synthetic, original):
    a = synthetic(1, bundle=False)
    stored(a, "notes", b"nonexistent SPI input" if original is None else b"neutral")
    doc = manifest(a)
    job = doc["trees"]["job"]
    if original:
        job["original"] = original
    if original == "/nonexistent-job":
        job["entries"].append(dict(job["entries"][0]))
    update(a, doc)
    (a.internal / "rows.json").write_text(json.dumps(a.rows(prompt_path="/nonexistent-job/notes")))
    held(a, "unreadable")


@pytest.mark.parametrize("gap", ["end", "before-directory", "between-members"])
def test_zip_must_account_for_all_bytes(synthetic, gap):
    a = synthetic(1, bundle=False)
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("nonexistent.txt", b"neutral")
        archive.writestr("nonexistent-two.txt", b"neutral")
        archive.comment = b"neutral"
    data = bytearray(stream.getvalue())
    stored(a, "neutral", data)
    assert dry(a)["batch_archives"] == 1
    extra = b"7z\xbc\xaf\x27\x1c"
    end = data.index(b"PK\x05\x06")
    directory = data.index(b"PK\x01\x02")
    if gap != "end":
        struct.pack_into("<I", data, end + 16, directory + len(extra))
        position = directory
        if gap == "between-members":
            position = data.index(b"PK\x03\x04", 1)
            second = data.index(b"PK\x01\x02", directory + 1)
            struct.pack_into("<I", data, second + 42, position + len(extra))
        data[position:position] = extra
    else:
        data.extend(extra)
    stored(a, "neutral", data)
    held(a, "opaque")


@pytest.mark.parametrize("checksum", [b"000000\0 ", b"broken\0 "])
def test_damaged_old_tar_with_no_magic_is_opaque(synthetic, checksum):
    a = synthetic(1, bundle=False)
    header = bytearray(tarfile.TarInfo("nonexistent.txt").tobuf())
    header[257:] = bytes(512 - 257)
    header[148:156] = checksum
    stored(a, "neutral", header + bytes(1024))
    held(a, "opaque")


@pytest.mark.parametrize("step", ["repairing", "stage-entry"])
def test_clearance_revoked_immediately_before_payload_write(synthetic, monkeypatch, step):
    a = synthetic(1, bundle=False)
    relative, data = next(iter(a.payloads.items()))
    assert a.offload(keep_internal=True)["outcome"] == "verified"
    target = a.external / relative
    target.write_bytes(b"damaged")
    written = observe_writes(monkeypatch)

    def revoke(current):
        if current == step:
            a.cleared.write_text('{"repositories":[]}')

    monkeypatch.setattr(off, "HOOK", revoke)
    report = a.report()
    assert data not in written
    assert report["screen"]["changed"]["count"] == 1
    assert target.read_bytes() == b"damaged"
    assert (a.internal / relative).read_bytes() == data


def test_policy_changes_after_stub_still_stop_before_external_access(synthetic, monkeypatch):
    a = synthetic(1, bundle=False)

    def change(step):
        if step == "stub-copying":
            a.cleared.write_text('{"repositories":[]}')

    monkeypatch.setattr(off, "HOOK", change)
    report = a.report()
    assert report["refused"] == [screen.REASONS["changed"]]
    assert report["results"][0]["rule"] == "changed"
    assert not list(a.target.iterdir())
    assert off.read_stub(a.root, a.name)["state"] == "copying"


def on_lock(monkeypatch, change):
    enter = off.ArchiveLock.__enter__

    def changed(lock):
        result = enter(lock)
        change(lock.name)
        return result

    monkeypatch.setattr(off.ArchiveLock, "__enter__", changed)


@pytest.mark.parametrize("input_name", ["rows.json", BUNDLE])
def test_selected_bytes_must_match_even_when_both_versions_clear(synthetic, monkeypatch, input_name):
    a = synthetic()
    path = a.internal / input_name
    if input_name == BUNDLE:
        doc = manifest(a)
        head = doc["git"]["bundle_heads"][REF].encode()
        raw = path.read_bytes().replace(b"\n\n", b"\n" + head + b" refs/tags/nonexistent-old\n\n", 1)
        doc["git"]["bundle_bytes"] = len(raw)
        update(a, doc)
    else:
        raw = json.dumps(a.rows(prompt="nonexistent-old")).encode()
    path.write_bytes(raw)
    on_lock(monkeypatch, lambda _: path.write_bytes(raw.replace(b"nonexistent-old", b"nonexistent-new")))
    result = a.offload()
    assert result["outcome"] == "failed" and "changed after planning" in result["error"]
    assert not a.external.exists()


@pytest.mark.parametrize("damage", ["rows", "payload", "stub", "uuid"])
def test_selected_unreadable_input_fails_generically(synthetic, monkeypatch, damage):
    a = synthetic(1, bundle=False)

    def change(_):
        if damage == "rows":
            (a.internal / "rows.json").write_bytes(b"{")
        elif damage == "payload":
            next((a.internal / "files").iterdir()).unlink()
        elif damage == "stub":
            (a.internal / off.STUB).write_bytes(b"{")
        else:
            (a.internal / off.STUB).write_text(json.dumps({
                "archive": a.name, "format": off.FORMAT, "state": "copying",
                "volume": {"name": "nonexistent", "uuid": 42}, "path": "nonexistent"}))

    on_lock(monkeypatch, change)
    result = a.offload()
    assert result["outcome"] == "failed" and result["error"] == screen.REASONS["unreadable"]
    assert not a.external.exists()


@pytest.mark.parametrize("source", ["target", "unlisted", "snapshot", "journal"])
def test_locked_report_and_log_redact_unchecked_details(synthetic, monkeypatch, source):
    a = synthetic(1, bundle=False)
    secret = "nonexistent-FRS-path"
    if source == "target":
        stub = {"archive": a.name, "format": off.FORMAT, "state": "copying",
                "volume": {"uuid": "nonexistent", "name": "nonexistent"}, "path": secret}
        on_lock(monkeypatch, lambda _: (a.internal / off.STUB).write_text(json.dumps(stub)))
    elif source == "unlisted":
        (a.internal / "files" / secret).write_bytes(b"neutral")
    else:
        interrupt_at(a, monkeypatch, "copied")
        marker = a.external / off.OWNER
        if source == "snapshot":
            marker.write_bytes(b"{")
        else:
            with marker.open("ab") as stream:
                stream.write(hashlib.sha256(b"{").hexdigest().encode() + b" {\n")

    report = a.report()
    result = report["results"][0]
    if source == "unlisted":
        assert result["outcome"] == "offloaded" and result["left_internal"]
        assert (a.internal / "files" / secret).exists()
    elif source == "target":
        assert result["outcome"] == "skipped"
    else:
        assert result["outcome"] == "failed" and off.OWNER in result["error"]
    log = a.internal.parent / off.LOG
    output = json.dumps(report) + (log.read_text() if log.exists() else "")
    assert secret not in output and "Expecting property" not in output and "line 1 column" not in output


def test_bundle_fallback_charges_both_read_attempts(synthetic, monkeypatch):
    a = synthetic(0)
    interrupt_at(a, monkeypatch, "copy-bundle")
    size = len(a.payloads[BUNDLE])
    (a.internal / BUNDLE).write_bytes(bytes(size))
    assert dry(a)["batch_archives"] == 1
    init = screen._Scan.__init__

    def one_read(scan, policy):
        init(scan, policy)
        scan.remaining = size

    monkeypatch.setattr(screen._Scan, "__init__", one_read)
    report = dry(a)
    assert not report["batch"] and report["screen"]["limit"]["count"] == 1


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("replacement", [None, b"{", b'{"repositories":[]}'])
def test_selection_policy_loss_refuses_the_run(synthetic, monkeypatch, dry_run, replacement):
    a = synthetic(1, bundle=False)
    select = off._select

    def revoke(*args):
        selected = select(*args)
        if replacement is None:
            a.cleared.unlink()
        else:
            a.cleared.write_bytes(replacement)
        return selected

    monkeypatch.setattr(off, "_select", revoke)
    report = a.report(dry_run=dry_run)
    assert report["refused"] == [screen.REASONS["changed"]]
    assert not report["results"] and not a.external.exists()


def test_revocation_after_verification_stops_removal_and_later_archives(synthetic, monkeypatch):
    a = synthetic(2, bundle=False)
    b = synthetic(1, bundle=False, beside=a)

    def revoke(step):
        if step == "verified":
            a.cleared.unlink(missing_ok=True)

    monkeypatch.setattr(off, "HOOK", revoke)
    report = a.report(b)
    assert report["refused"] == [screen.REASONS["changed"]]
    assert len(list((a.internal / "files").iterdir())) == 2
    assert len(report["results"]) == 1 and not b.external.exists()


def test_planning_and_locked_skips_share_one_display_limit(synthetic, monkeypatch):
    a = synthetic(1, bundle=False)
    others = [synthetic(1, bundle=False, beside=a) for _ in range(101)]

    def exclude(name):
        rows = {"schema": manifest(a)["schema"], "job_id": name,
                "rows": {"jobs": [{"job_id": name, "prompt": "nonexistent FRS"}]}}
        (a.internal.parent / name / "rows.json").write_text(json.dumps(rows))

    exclude(a.name)
    on_lock(monkeypatch, exclude)
    report = a.report(*others, show_holds=True)
    assert report["batch_archives"] == 101 and report["screen"]["records"]["count"] == 102
    assert len(report["skipped"]) + len(report["results"]) == 100
    assert report["screen_omitted"] == 2
    assert sum(row["archive"] != "[withheld]" for row in report["batch"]) == 99
    counted = a.report(*others, dry_run=True)
    assert counted["screen"]["records"]["count"] == 102
    assert not counted["skipped"] and counted["screen_omitted"] == 0


def test_truncated_pack_and_object_limit_are_holds(synthetic, monkeypatch):
    a = synthetic()
    payload = a.internal / BUNDLE
    original = payload.read_bytes()
    payload.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    held(a, "git")
    payload.write_bytes(original)
    monkeypatch.setattr(screen, "_FILE_LIMIT", len(original) - 1)
    held(a, "limit")


@pytest.mark.parametrize("by_offset", [True, False])
def test_delta_compressed_tree_is_also_enumerated(synthetic, by_offset):
    a = synthetic()
    blob = _object("blob", b"neutral")
    oid = _oid("blob", b"neutral")
    base = b"100644 abc.csv\0" + oid
    first = _object("tree", base)
    assert len(first) < 128
    reference = bytes([len(first)]) if by_offset else _oid("tree", base)
    for token in (b"def", b"FRS"):
        tree = base.replace(b"abc", token)
        # Copy the mode, insert the name part, then copy the suffix and blob id.
        instructions = bytes([len(base), len(tree), 0x90, 7, 3]) + token + bytes([0x91, 10, len(base) - 10])
        delta = bytes([(0x60 if by_offset else 0x70) | len(instructions)]) + reference + zlib.compress(instructions)
        pack = b"PACK" + struct.pack(">II", 2, 3) + blob + first + delta
        head = _oid("tree", tree).hex()
        data = f"# v2 git bundle\n{head} {REF}\n\n".encode() + pack + hashlib.sha1(pack).digest()
        (a.internal / BUNDLE).write_bytes(data)
        doc = manifest(a)
        doc["git"].update(bundle_bytes=len(data), bundle_heads={REF: head})
        update(a, doc)
        if token == b"def":
            assert dry(a)["batch_archives"] == 1
        else:
            held(a, "history", "FRS.csv")


def test_staged_name_in_worktree_registration(synthetic):
    a = synthetic(1, bundle=False)
    for path in (b"neutral.csv", b"was", b"SPI.csv"):
        entry = bytes(40) + _oid("blob", b"neutral") + struct.pack(">H", len(path)) + path + b"\0"
        index = struct.pack(">4sII", b"DIRC", 2, 1) + entry + bytes(-len(entry) % 8)
        index += hashlib.sha1(index).digest()
        doc = manifest(a)
        if "job" in doc["trees"]:
            doc["trees"]["admin"] = doc["trees"].pop("job")
        stored_index = doc["trees"]["admin"]["entries"][0]
        stored_index.update(p="index", size=len(index), sha256=hashlib.sha256(index).hexdigest())
        (a.internal / "files" / stored_index["store"]).write_bytes(index)
        update(a, doc)
        if path == b"neutral.csv":
            assert dry(a)["batch_archives"] == 1
        else:
            held(a, "history", "SPI.csv")


# The sources below spell a Unicode escape as B + "u...", so no tool that
# rewrites this file can turn the escape into the character it stands for.
B, ESC, BEL = "\\", "\x1b", "\x07"
# Made-up names of three, four and five letters, and one of two words. The
# tests pass them as an operator's own patterns.
NAMES = ["kug", "zorp", "plimb", "glim vorp"]
ROUTES = ({}, {"prose": True}, {"structured": True})


def nest(text: str, depth: int) -> str:
    for _ in range(depth):
        text = json.dumps(text)
    return text


@pytest.fixture
def named(policy):
    """The same policy with the made-up names. `policy` itself stays clear."""
    policy.path.write_text(json.dumps({"repositories": [], "patterns": NAMES}))
    return screen.load(policy.path)


@pytest.fixture
def listed(policy, monkeypatch):
    """The made-up names on the built-in list, with no operator pattern."""
    monkeypatch.setattr(screen, "_NAMES", (*NAMES, "spi", "was"))
    return replace(policy, names=screen._matcher([]), prose=screen._matcher([], prose=True))


@pytest.fixture
def everyday(policy, monkeypatch):
    """`kug` as a listed name that is also an everyday word when it stands alone."""
    monkeypatch.setattr(screen, "_NAMES", ("kug",))
    monkeypatch.setattr(screen, "_EVERYDAY", ("kug",))
    monkeypatch.setattr(screen, "_AMBIGUOUS", screen.re.compile(r"(?<![^\W_])kug(?![^\W_])", screen.re.I))
    monkeypatch.setattr(screen, "_ordinary", lambda text, match: screen._isolated(text, *match.span()))
    return screen.load(policy.path)


def kept(named, text: str) -> None:
    for route in ROUTES:
        with pytest.raises(screen.Hold, match="excluded job record"):
            screen._Scan(named).check(text, "records", **route)


def passes(policy, text: str) -> None:
    for route in ROUTES:
        screen._Scan(policy).check(text, "records", **route)


CODES = (ESC, r"\x1b", r"\x1B", r"\033", r"\e", B + "u001b", B + "u001B")
# A name straight after each kind of escape. At the commit before this branch
# they all passed: the end of the escape made another word of the name, as in
# `nkug`, `31mkug` or `u000akug`.
AFTER = [
    r"x\nNAME", r"x\tNAME", r"x\rNAME", r"x\bNAME", r"x\fNAME", r"x\r\nNAME2019",
    *(nest("x\nNAME", depth) for depth in range(1, 9)),
    # Unicode escapes, doubled, and as a pair. A backslash can be one itself.
    B + "u000aNAME", B * 2 + "u000aNAME", B * 4 + "u000aNAME", B + "ufeffNAME", B + "ud83d" + B + "ude00NAME",
    B + "u005c" + B + "u000aNAME",
    # Colours, raw and in each form a log writes.
    *(code + "[31mNAME" for code in CODES), ESC + "[0;1;38;5;208mNAME",
    nest(ESC + "[31mNAME", 1), nest(ESC + "[31mNAME", 3), ESC + "[01;31m" + ESC + "[KNAME" + ESC + "[m" + ESC + "[K",
    ESC + "[31m" + B + "nNAME", r"\e[33m\nNAME",
    # A raw ESC straight before a JSON escape is not the end of a title.
    ESC + B + "nNAME", ESC + B + "u000aNAME", "x" + ESC + B + "tNAME2019",
    # A cursor move or a cleared line, with no space around it.
    "x" + ESC + "[5GNAME", "x" + ESC + "[1;1HNAME", "x" + ESC + "[2KNAME", r"x\x1b[2JNAME", "x" + ESC + "[?1049hNAME",
    # The written end of a title, and two-character escapes.
    r"\e]0;t\aNAME", r"\033]0;t\007NAME", r"\x1b]0;t\x07NAME",
    ESC + "cNAME", ESC + "7NAME", ESC + "(BNAME", r"\ecNAME", r"\0337NAME",
]


@pytest.mark.parametrize("name", NAMES[:2])
@pytest.mark.parametrize("text", AFTER)
def test_names_written_against_an_escape(policy, named, monkeypatch, text, name):
    text = text.replace("NAME", name)
    passes(policy, text)
    kept(named, text)
    # Each check finds the name with the other one switched off.
    for other in ("_found", "_plain"):
        with monkeypatch.context() as patch:
            patch.setattr(screen._Matcher, other, lambda *args: False)
            kept(named, text)


# A name with an escape inside it. Only the first check can put it together.
@pytest.mark.parametrize("text", [
    B + "u006bug", "ku" + B + "u0067", "ku" + B + "u0067 2019", B * 2 + "u006bug", B * 4 + "u006bug",
    B + "u005c" + B + "u006bug", B + "u005cnkug", "zo" + B + "u0072p",
    *("k" + code + "[1;31mug" for code in CODES), "ku" + ESC + "[0mg", "zo" + ESC + "[0mrp",
    "glim" + ESC + "[0m vorp", r"glim\nvorp", "load" + B + "u004bugFile",
    # An escape that is only whole once the colours are out, and a code that is.
    "k" + B + "u00" + ESC + "[31m75" + ESC + "[0mg", r"k\x1" + ESC + "[0mb[31mug",
    # Written sequences that end or go on with the letters of a JSON escape.
    r"k\enug", r"k\033nug", "k" + ESC + "nug", r"zo\e]8;;path\e\rp", r"zo\e]8;;C:\etc\e\rp",
    "zo" + B + "u001b]8;;path" + B + "u001b" + B * 2 + "rp",
    # Titles and links, with either end.
    "k" + ESC + "]0;t" + BEL + "ug", "k" + ESC + "]8;;u" + ESC + B + "ug", r"k\x1b]8;;u\x1b\\ug",
    nest("k" + ESC + "]8;;u" + ESC + B + "ug", 1), "k" + ESC + "(Bug",
])
def test_names_with_an_escape_inside(policy, named, text):
    passes(policy, text)
    kept(named, text)


# A reader sees one longer word in each, so these passed when only the first
# check ran. The second check does not know that, and holds them.
@pytest.mark.parametrize("text", [
    "b" + ESC + "[31mkug" + ESC + "[0mai", r"b\e[31mkug\e[0mai", B + "ud835" + B + "udc1fkug",
    r"\skug", r"\xakug", r"\buildkug",
])
def test_the_second_check_holds_what_a_reader_would_join(named, monkeypatch, text):
    kept(named, text)
    monkeypatch.setattr(screen._Matcher, "_plain", lambda *args: False)
    passes(named, text)


# The first three forms were held before this branch, as `kug_hh` is a name and
# a word. The others passed, because words were split only at punctuation.
@pytest.mark.parametrize("name", NAMES[:2])
@pytest.mark.parametrize("form", [
    "{0}2019", "{0}_hh", "hh_{0}", "2019{0}", "x2019{0}2019x", "{0}123456789", "{0}2021v2data", "v2{0}X",
    "load{1}File", "load{1}", "{1}File", "{0}File", "x{1}2", "load{1}2019File", "my_load{1}File.csv",
    "{2}File", "{2}file", "{2}wave1", "load{2}", "load{2}File", "load{2}file", "XY{0}", "\u00e9{1}", "{2}\u00e9",
])
def test_names_inside_a_longer_word(policy, named, form, name):
    text = form.format(name, name.title(), name.upper())
    passes(policy, text)
    kept(named, text)
    kept(named, "x " * screen._CHUNK + text + " neutral")


# Random identifiers and signatures hold every short name sooner or later.
@pytest.mark.parametrize("text", ["q7KugX2b9TzR4mWc", "id_a1B2kug3C4d5E6f7G8", "kug".join(["1aB2"] * 40)])
def test_a_short_name_inside_a_random_identifier_passes(named, listed, text):
    passes(listed, text)
    kept(named, text)  # An operator's own pattern has no such exception.


# The same length, but written by a person; and random text beside a whole name.
# Two file names change at exactly two in five positions. The last one changes
# far more often, but a year follows the name.
@pytest.mark.parametrize("text", [
    "loadKugDataFrom2019File", "KUG2019Q1weightsV2final", "getKUGHouseholdWeights2019", "x2019kugHouseholdData",
    "q7KugX2b9TzR4mW", "q7X2b9TzR4mWcA1b kug", "q7X2b9TzR4mWcA1b/kug2019", "q7X2b9PlimbTzR4mWcA1b",
    "q7X2b9Pl" + B + "u0069mbTzR4mWcA1b",
    "Kug2019Q1V2Final.csv", "getKugByIdV2Json", "Kug2019Q1V2W3R2b5T.csv",
])
def test_a_name_in_a_long_compound_word_is_held(policy, named, listed, text):
    passes(policy, text)
    kept(named, text)
    kept(listed, text)


def test_random_text_is_rarely_held():
    letters, chance = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789", random.Random(1222)
    names = screen._matcher([])
    streams = ["\n".join("msg_" + "".join(chance.choices(letters, k=24)) for _ in range(270)) for _ in range(40)]
    assert sum(map(names.search, streams)) <= 4


def test_compound_words_are_not_taken_for_random_ones():
    """Every compound word of 16 letters or digits or more in the Python 3.14
    library and Subfleet, listed on 2026-12-22. Only an alphabet is."""
    words = (Path(__file__).parents[1] / "fixtures" / "compound_words.txt").read_text().split()
    assert len(set(words)) == 1028
    assert [word for word in words if screen._random(word, None)] == ["AaBbCcDdEeFfGgHhIiJj"]


def outcome(policy, text: str, **route) -> str:
    scan = screen._Scan(policy)
    try:
        scan.check(text, "records", **route)
    except screen.Hold:
        return "held"
    return "spared" if scan.spared else "clear"


@pytest.mark.parametrize("route", ROUTES)
def test_the_exception_is_noted_exactly_when_it_decides(listed, everyday, monkeypatch, route):
    letters, chance = "aBcDkugKUG1234", random.Random(1223)
    texts = ["neutral", "q7KugX2b9TzR4mWc", "a q7KugX2b9TzR4mWc and kug2019", "loadKugDataFrom2019File",
             *("".join(chance.choices(letters, k=24)) for _ in range(300))]
    for policy in (listed, everyday):
        found = [outcome(policy, text, **route) for text in texts]
        assert {"spared", "clear", "held"} == set(found)
        with monkeypatch.context() as patch:
            patch.setattr(screen, "_random", lambda word, deadline: False)
            without = [outcome(policy, text, **route) for text in texts]
        assert "spared" not in without
        assert found == ["spared" if one != "held" and other == "held" else one for one, other in zip(found, without)]


def test_the_report_counts_archives_cleared_only_by_the_exception(synthetic, capsys):
    prompts = ["q7FrsX2b9TzR4mWc", "x id_a1B2frs3C4d5E6f7G8 x", "neutral", "q7FrsX2b9TzR4mWc and FRS"]
    a = synthetic(1, bundle=False)
    others = [synthetic(1, bundle=False, beside=a) for _ in prompts[1:]]
    for each, prompt in zip((a, *others), prompts):
        rows = json.loads((each.internal / "rows.json").read_text())
        rows["rows"]["jobs"][0]["prompt"] = prompt
        (each.internal / "rows.json").write_text(json.dumps(rows))
    report = a.report(*others, dry_run=True)
    assert report["batch_archives"] == 3 and report["screen"]["records"]["count"] == 1
    assert report["cleared_by_exception"] == 2
    # A count only: nothing says which archives they are.
    assert "exception" not in json.dumps({key: value for key, value in report.items() if key != "cleared_by_exception"})
    assert a.report(*others)["cleared_by_exception"] == 2


# Five letters or more need no boundary, and nothing between them counts.
@pytest.mark.parametrize("text", [
    "xplimbx", "PLimB", "p-l-i-m-b", "plim\nb", "p l" + " " * screen._CHUNK + "imb", "GLIMvorps", "preglim-vorpal",
    r"\\\xplimb", "p" + "/" * 300 + "limb", "plimb1234567890",
])
def test_long_names_match_among_the_letters_alone(policy, named, monkeypatch, text):
    passes(policy, text)
    kept(named, text)
    monkeypatch.setattr(screen._Matcher, "_found", lambda *args: False)
    kept(named, text)


@pytest.mark.parametrize("text", [
    "kugs", "skug", "Skug", "xkugx", "kuge2019", "zorps", "czorp", "k-u-g", "ku g", "z.orp", "plim", "limb",
    r"\nkugs", r"\nzorps", ESC + "[31mkugs", r"\abcdefkug", r"x\n" + "a" * 9 + "kug", "kug\u00b2x",
])
def test_part_of_another_word_still_passes(named, text):
    passes(named, text)


# All of these passed before this branch and must go on passing.
@pytest.mark.parametrize("text", [
    r"C:\new\table\bin\report.txt", r"C:\repo\.git\refs\heads\main", r"C:\repo\.git\refs\tags\v1",
    nest(r"C:\repo\.git\refs\tags\v1", 2), nest("x\nrefs/heads/main", 2), r"\\server\share\new",
    r"^\s*(?:\d+|\bfoo\b)\t[^\n]+\\$",
    r"\begin{equation}\frac{\beta}{\nu}\rightarrow\tau\epsilon\end{equation}", r"\section{Notes}\label{sec:new}\\",
    r'printf("\x1b[1mready\033[0m\n")', r"PS1='\e]0;\w\a\u@\h\$ '", "s/" + B + "/" + B + B + "/g", B * 255, B + "u00",
    ESC + "]8;;file:///x/refs" + ESC + B + "refs" + ESC + "]8;;" + ESC + B, ESC, ESC + "[", ESC + "]0;neutral",
    nest("x\nneutral", 8), nest(ESC + "[1mneutral" + ESC + "[0m", 4), nest("x \U0001f600 neutral", 3),
    "loadNeutralFile2019", "XMLHttpRequest2", "0123456789abcdef" * 4,
])
def test_ordinary_text_still_passes(policy, named, text):
    passes(policy, text)
    passes(named, text)


# The text as written holds these. Some would be lost if only the new reading
# counted: `\fub` becomes a form feed and `ub`, and a terminal shows no title.
@pytest.mark.parametrize("text", [
    r"C:\data\fub.csv", r"\fub", ESC + B + "fub", ESC + "]0;fub" + BEL + "neutral",
    "fub" + ESC + "[0m", r"fub\n", "fub" + B * 600, r"C:\data\fubFile",
])
def test_escapes_never_lose_a_present_match(policy, text):
    policy.path.write_text(json.dumps({"repositories": [], "patterns": ["fub"]}))
    kept(screen.load(policy.path), text)


@pytest.mark.parametrize("text", [
    B + "ud83d", "x" + B + "ude00 neutral", B + "ud8" + ESC + "[0m00", nest(B + "udcff", 2), "neutral" + chr(0xDCFF),
], ids=ascii)
def test_text_that_could_not_be_decoded_is_held(policy, text):
    for route in ROUTES:
        with pytest.raises(screen.Hold, match="could not be fully checked"):
            screen._Scan(policy).check(text, "records", **route)
    assert policy.names.search(text)


def test_everyday_names_in_prose_are_read_through_escapes(everyday):
    # An operator's pattern is strict everywhere, so the name is a listed one.
    scan = screen._Scan(everyday)
    # Many escapes ahead of the word put its decoded place far from its written one.
    for before in ("it" + B + "n", ("word" + B + "n") * 300, (ESC + "[1m") * 300, "x " * screen._CHUNK + B + "n",
                   "it" + B + "u00a0"):
        for word in ("kug", "Kug"):
            scan.check(before + word + " slow", "records", prose=True)
            scan.check(before + word + " slow", "records", structured=True)
            for text in (word + ".csv", word + "Ready"):
                with pytest.raises(screen.Hold, match="excluded job record"):
                    scan.check(before + text, "records", prose=True)
            with pytest.raises(screen.Hold, match="excluded job record"):
                scan.check(before + word + " slow", "records")
    # A raw ESC straight before a JSON escape gets the same prose rule.
    scan.check(ESC + B + "nkug slow", "records", prose=True)
    with pytest.raises(screen.Hold, match="excluded job record"):
        scan.check(ESC + B + "nkug.csv", "records", prose=True)
    for text in ("kugReady", "isKug", "2019kug"):
        for route in ROUTES:
            with pytest.raises(screen.Hold, match="excluded job record"):
                scan.check("it " + text + " slow", "records", **route)


# The names are listed for the strict check alone. The prose check misses them,
# so only a line that is recognised as generated keeps the text here.
@pytest.mark.parametrize("line", ["modified: NAME", "new file:   NAME.csv", "# NAME", "\tNAME", "Merge branch NAME"])
@pytest.mark.parametrize("name", NAMES[:2])
def test_generated_lines_after_a_written_line_break(policy, named, line, name):
    scan = screen._Scan(replace(policy, names=named.names))
    for depth in (1, 2):
        for path, prefix in (("MERGE_MSG", ""), ("logs/HEAD", "commit: ")):
            scan.admin(path, prefix + nest("fix\nthe NAME".replace("NAME", name), depth))
            with pytest.raises(screen.Hold, match="excluded Git"):
                scan.admin(path, prefix + nest("fix\n" + line.replace("NAME", name) + "\n", depth))


@pytest.mark.parametrize("name", NAMES[:2])
@pytest.mark.parametrize("form,clear", [
    (B + "nNAME", B + "nNAMEs"), (B + "u000aNAME", B + "u000aNAMEs"), (ESC + "[31mNAME", ESC + "[31mNAMEs"),
    (r"\x1b[31mNAME", r"\x1b[31mNAMEs"), ("loadNAMEFile", "loadNAMEsFile"), ("2019NAME2019", "2019NAMEs2019"),
])
def test_names_across_block_boundaries(named, form, clear, name):
    name = name.title() if form.startswith("load") else name
    text, clear = form.replace("NAME", name), clear.replace("NAME", name)
    for back in range(len(text) + 3):
        at = screen._CHUNK - back
        pad = "x " * (at // 2) + " " * (at % 2)
        assert not named.operators.search(pad + clear + " neutral")
        for after in ("", " neutral", "-" * screen._CHUNK):
            assert named.operators.search(pad + text + after)


def test_long_names_across_block_boundaries(named):
    for text in ("xplimbx", "p-l-i-m-b", "xglim.vorpx"):
        for back in range(len(text) + 1):
            pad = "z " * (screen._CHUNK // 2 - back) + "z" * back
            assert not named.operators.search(pad + "neutral")
            assert named.operators.search(pad + text + " neutral")


def test_text_nested_too_deeply_is_held(policy):
    scan = screen._Scan(policy)
    for text in (nest("x\nneutral", 9), B * 512, "neutral " + B * 4096 + "n"):
        for route in ROUTES:
            with pytest.raises(screen.Hold, match="screening limit"):
                scan.check(text, "records", **route)
        # Offload asks this about its own error messages, outside any scan.
        assert policy.names.search(text)


@pytest.mark.parametrize("route,rule", [
    ("rows", "records"), ("prompt", "records"), ("command", "records"), ("stream", "records"),
    ("message", "history"), ("tag", "history"), ("tree", "history"), ("file", "name"), ("member", "container"),
])
def test_every_route_runs_both_checks(synthetic, route, rule):
    a = synthetic()

    def write(text: str) -> None:
        if route == "rows":
            (a.internal / "rows.json").write_text(json.dumps(a.rows(other=text)))
        elif route in ("prompt", "command"):
            stored(a, route + ".md", text.encode())
        elif route == "stream":
            # Provider output is often a JSON document inside a JSON string.
            stored(a, "attempt/stream.jsonl", json.dumps({"text": json.dumps({"output": text})}).encode() + b"\n")
        elif route in ("message", "tag"):
            history(a, **{route: text.encode()})
        elif route == "tree":
            history(a, old=text.encode())
        elif route == "file":
            stored(a, text, b"neutral")
        else:
            stored(a, "outer", nested_zip(text))

    history(a)
    a.cleared.write_text(json.dumps({"repositories": [manifest(a)["git"]["common"]], "patterns": NAMES}))
    for form, name in (("x-" + ESC + "[31m%s", "kug"), ("x-" + ESC + "[31m%s.csv", "zorp"), ("load%sFile", "Kug"),
                       ("x%sx", "plimb")):
        write(form % "neutral")
        assert dry(a)["batch_archives"] == 1
        write(form % name)
        held(a, rule, name)


def test_stream_with_a_document_inside_a_string(synthetic):
    a = synthetic(1, bundle=False)
    a.cleared.write_text(json.dumps({"repositories": [manifest(a)["git"]["common"]], "patterns": NAMES}))
    for word in ("neutral", "kug"):
        document = json.dumps({"output": "first\n" + word})
        stored(a, "stdout", json.dumps({"text": document}).encode())
        if word == "neutral":
            assert dry(a)["batch_archives"] == 1
        else:
            held(a, "records", "kug")


@pytest.mark.parametrize("shape", [
    B + "n", B + "u0066 ", B * 255 + "n", B * 3, ESC, ESC + "[31m", ESC + "[", ESC + "]", ESC + "]0;", ESC + "P" + B,
    ESC + " ", r"\e]0;", r"\e]8;;C:\etc", r"\x1b[", ESC + "[" + "0" * (1 << 20), ESC + "]" + "x" * (1 << 20),
    ESC + "[" + "0;" * (1 << 18) + " " * (1 << 19),
    # Near misses for each new pattern, with and without an escape.
    "kugs ", "Xkugs9", "9kugs", "plim", B + "nkugs ", ESC + "[0;1mzorps", ESC + "]0;kugs", B + "kugskugs",
], ids=lambda shape: ascii(shape[:12]))
def test_large_texts_stay_within_a_time_bound(named, shape):
    text = shape * max(1, (1 << 19) // len(shape))
    scan = screen._Scan(named)
    started = time.monotonic()
    if shape == B * 3:  # One run of half a million never settles.
        with pytest.raises(screen.Hold, match="screening limit"):
            scan.check(text, "records")
    else:
        scan.check(text, "records")
    assert time.monotonic() - started < 10


# Half a million names in one word that looks random. An operator's own pattern
# would be found at the first of them, so the names here are listed ones.
def test_a_repeated_name_in_one_long_word_takes_linear_time(listed):
    scan = screen._Scan(listed)
    started = time.monotonic()
    scan.check("1Kug" * (1 << 19), "records")
    assert time.monotonic() - started < 10


# A letter that an escape can end with is skipped only after a real escape.
@pytest.mark.parametrize("text", ["nKug.csv", r"nKug.csv C:\docs", r"C:\docs rKug.csv", r"u000aKug.csv C:\docs",
                                  r"31mKug.csv C:\docs", r"nKug C:\docs"])
def test_an_unrelated_backslash_does_not_hide_a_file_name(everyday, named, text):
    kept(everyday, text)
    kept(named, text)


@pytest.mark.parametrize("text,strict,prose", [
    ("q7KugX2b9TzR4mWc", False, False), ("spi20191", False, False), ("spi2019", True, True),
    ("neutral kugs skug Kuge9", False, False), (r"xx nKug.csv C:\docs", True, True), ("wasw7.tab", True, True),
    ("load" + B + "u004bugFile was", True, True), ("it was red, k" + ESC + "[31mug", True, True),
    ("glim--\n--vorp", True, True), ("x p-l.i m_b", True, True), ("add" + B + "nWas red", True, False),
    ("it was red. " + ESC + "[1mOK" + ESC + "[0m", True, False), ("it was red; was.csv", True, True),
])
def test_no_split_point_changes_the_answer(listed, monkeypatch, text, strict, prose):
    for size in (screen._CHUNK, *range(1, len(text) + 1)):
        monkeypatch.setattr(screen, "_CHUNK", size)
        assert (listed.names.search(text), listed.prose.search(text)) == (strict, prose), size


# One rule for the case of a text and a name: capital I with a dot, small i
# without one, long s, the Kelvin sign, sharp s and both small sigmas.
@pytest.mark.parametrize("letter", [chr(c) for c in (0x130, 0x131, 0x17F, 0x212A, 0xDF, 0x3A3, 0x3C2)], ids=ascii)
def test_text_and_names_ignore_case_alike(policy, letter):
    for name in ("K" + letter + "G", "PL" + letter + "MB"):
        texts = [name, "load" + name + "File", name.lower() if letter != chr(0x130) else "k-" + name, name + "2019"]
        for text in texts:
            assert not screen._matcher(["zorp"]).search(text)
            assert screen._matcher([name]).search(text), ascii(text)
    for text in (letter, "a" + letter, letter + "b" + letter):
        assert len(screen._fold(text)) == len(text)
        assert screen._fold(text) == "".join(map(screen._fold, text))


@pytest.mark.parametrize("end", ["\n", "\r", "\r\n", r"\n", r"\r", r"\r\n"])
def test_generated_lines_after_any_line_break(policy, named, end):
    scan = screen._Scan(replace(policy, names=named.names))
    scan.admin("MERGE_MSG", "summary" + end + "the kug")
    with pytest.raises(screen.Hold, match="excluded Git"):
        scan.admin("MERGE_MSG", "summary" + end + "modified: kug")


def test_readings_are_distinct_and_bounded(policy, monkeypatch):
    text = "x"
    for _ in range(8):  # A colour at every level of nesting.
        text = json.dumps(ESC + "[1m" + text)
    text = ESC + "[1m" + text
    readings = list(screen._readings(text, None))
    assert readings[0] == text and len(set(readings)) == len(readings)
    assert any(ESC not in r and B not in r for r in readings)
    passes(policy, text)
    monkeypatch.setattr(screen, "_READINGS", len(readings) - 1)
    with pytest.raises(screen.Hold, match="screening limit"):
        screen._Scan(policy).check(text, "records")


def test_deadline_is_checked_while_escapes_are_read(named, monkeypatch):
    deadline = 1000.0
    for text in ((B + "n") * 1000, (ESC + "[1m") * 1000):
        for step in (lambda: list(screen._readings(text, deadline)), lambda: named.names._plain(text, deadline)):
            clock = itertools.count(deadline - 100)
            with monkeypatch.context() as patch:
                patch.setattr(screen.time, "monotonic", lambda: next(clock))
                with pytest.raises(screen.Hold, match="screening limit"):
                    step()


def test_text_without_escapes_is_read_once(named, monkeypatch):
    # No escape pattern may run at all on text with no backslash and no ESC.
    for pattern in ("_ESCAPE", "_TERMINAL", "_MARKS"):
        monkeypatch.setattr(screen, pattern, None)
    assert list(screen._readings("neutral /n text", None)) == ["neutral /n text"]
    passes(named, "neutral /n text")
