"""C-8.8 screening on synthetic archived bytes. Job commands are inert text."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import struct
import tarfile
import zipfile
import zlib
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from subfleet import retention_cli
from subfleet import retention_offload as off
from subfleet import retention_screen as screen
from tests.unit.test_retention_offload_r4 import Archive, BUNDLE, REF, synthetic


def dry(a: Archive) -> dict:
    return off.offload(a.root, a.target, cleared=a.cleared, dry_run=True)


def held(a: Archive, rule: str, secret: str | None = None) -> None:
    report = dry(a)
    assert not report["batch"] and not report["refused"]
    assert report["screen"][rule]["count"] == 1
    assert report["skipped"][0]["reason"] == report["screen"][rule]["reason"]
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
    assert off.offload(a.root, a.target, dry_run=dry_run)["refused"] == [screen.REASONS["policy"]]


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
    args = parser.parse_args(["retention", "offload", "--dry-run", "--to", str(a.target), "--cleared", str(a.cleared)])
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
    (a.internal / "rows.json").write_text(json.dumps(a.rows(other=text)))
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


def test_renamed_loose_object(synthetic):
    a = synthetic(1, bundle=False)
    stored(a, "neutral", zlib.compress(b"tree 0\0"))
    held(a, "git")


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
    report = off.offload(a.root, a.target, cleared=a.cleared)
    assert report["batch_archives"] == 1
    rule = "changed" if change == "policy" else "records"
    assert report["screen"][rule]["count"] == 1
    assert report["results"][0]["outcome"] == "skipped"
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
    assert a.offload()["rule"] == "records"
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

    result = a.offload()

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
    report = off.offload(a.root, a.target, cleared=a.cleared)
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
    report = off.offload(a.root, a.target, cleared=a.cleared)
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

    report = off.offload(a.root, a.target, cleared=a.cleared)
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
    report = off.offload(a.root, a.target, cleared=a.cleared, dry_run=dry_run)
    assert report["refused"] == [screen.REASONS["changed"]]
    assert not report["results"] and not a.external.exists()


def test_revocation_after_verification_stops_removal_and_later_archives(synthetic, monkeypatch):
    a = synthetic(2, bundle=False)
    b = synthetic(1, bundle=False, beside=a)

    def revoke(step):
        if step == "verified":
            a.cleared.unlink(missing_ok=True)

    monkeypatch.setattr(off, "HOOK", revoke)
    report = off.offload(a.root, a.target, cleared=a.cleared)
    assert report["refused"] == [screen.REASONS["changed"]]
    assert len(list((a.internal / "files").iterdir())) == 2
    assert len(report["results"]) == 1 and not b.external.exists()


def test_planning_and_locked_skips_share_one_display_limit(synthetic, monkeypatch):
    a = synthetic(1, bundle=False)
    for _ in range(101):
        synthetic(1, bundle=False, beside=a)

    def exclude(name):
        rows = {"schema": manifest(a)["schema"], "job_id": name,
                "rows": {"jobs": [{"job_id": name, "prompt": "nonexistent FRS"}]}}
        (a.internal.parent / name / "rows.json").write_text(json.dumps(rows))

    exclude(a.name)
    on_lock(monkeypatch, exclude)
    report = off.offload(a.root, a.target, cleared=a.cleared)
    assert report["batch_archives"] == 101 and report["screen"]["records"]["count"] == 102
    assert len(report["skipped"]) + len(report["results"]) == 100
    assert report["screen_omitted"] == 2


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
    for path in (b"neutral.csv", b"SPI.csv"):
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
