"""An offload never loses the last good copy to a read error or a swapped drive (C-8.8)."""
from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from subfleet import retention_fs as rfs
from subfleet import retention_offload as rof
from tests.unit.test_retention_offload import (
    EXT_UUID,
    RICH,
    Crash,
    archives,
    crash_at,
    env,
    install,
    offload,
    outcomes,
    quick_flushes,
    sha,
    volumes,
)

pytestmark = pytest.mark.retention_catch_up


def _identity(found: os.stat_result) -> tuple[int, int]:
    return found.st_dev, found.st_ino


@pytest.mark.parametrize("nth", [1, 2, 3])
@pytest.mark.parametrize("when", ["before", "after"])      # the screening that reads the internal copy
@pytest.mark.parametrize("part", ["file", "bundle"])
@pytest.mark.parametrize("step", ["copied", "verified"])
def test_a_good_external_copy_survives_a_read_error_and_a_damaged_internal_one(
        archives, env, monkeypatch, step, part, when, nth):
    name = install(archives.build(RICH), env)
    found = rof.plan(env.root, name)
    monkeypatch.setattr(rof, "HOOK", crash_at(step, 1))
    with pytest.raises(Crash):
        offload(env)
    monkeypatch.setattr(rof, "HOOK", None)
    store = max(found.stores, key=lambda s: found.stores[s][0])
    leaf = found.bundle if part == "bundle" else f"files/{store}"
    inside = env.archive(name) / leaf
    outside = env.volume.mount / rof.read_stub(env.root, name)["path"] / leaf
    good, kept = sha(outside), _identity(outside.stat())
    data = bytearray(inside.read_bytes())
    data[-1] ^= 0xFF                      # the size stays
    screen, damaged = rof._screen, []

    def damage() -> None:
        inside.chmod(0o600)
        inside.write_bytes(bytes(data))
        damaged.append(sha(inside))

    def screened(*args, **kwargs):
        result = screen(*args, **kwargs)
        screens.append(name)
        if len(screens) == 2 and not damaged:      # once to plan, once under the lock
            damage()
        return result
    if when == "before":
        damage()
    screens: list[str] = []
    monkeypatch.setattr(rof, "_screen", screened)

    real, reads = rfs.read_hashes, []

    def failing(fd, *args, **kwargs):
        if damaged and _identity(os.fstat(fd)) == kept:
            reads.append(fd)
            if len(reads) == nth:
                raise OSError(errno.EIO, "the drive did not answer")
        return real(fd, *args, **kwargs)
    monkeypatch.setattr(rfs, "read_hashes", failing)
    offload(env)
    monkeypatch.setattr(rfs, "read_hashes", real)

    assert sha(outside) == good and _identity(outside.stat()) == kept
    assert damaged and damaged[0] != good
    assert sha(inside) == damaged[0]      # the damaged copy is left for a person
    if when == "after" and nth == 1:
        assert reads, "the read error was never reached"
    offload(env)
    assert sha(outside) == good


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="the volume is looked up once per run, not again for each archive")
def test_a_drive_swapped_between_two_archives_gets_nothing(archives, env, volumes, monkeypatch):
    names = [install(archives.build(RICH), env, f"job-{n}") for n in (901, 902)]
    mount = Path(env.volume.mount)
    swapped = []

    def swap(step: str) -> None:
        if step == "offloaded" and not swapped:
            os.rename(mount, mount.with_name("first-drive"))
            (mount / env.target.relative_to(mount)).mkdir(parents=True)
            volumes.unmount(EXT_UUID)
            volumes.mount(mount, uuid="0D9C0A44-6E21-4C44-8F5B-4B1C2B0B6E11", encrypted=False)
            swapped.append(step)
    monkeypatch.setattr(rof, "HOOK", swap)
    report = offload(env)
    monkeypatch.setattr(rof, "HOOK", None)

    assert swapped and sorted(outcomes(report)) == names
    assert [p for p in mount.rglob("*") if p.is_file()] == [], "files went to a drive nobody checked"
    assert sorted(outcomes(report).values()) == ["failed", "offloaded"]
