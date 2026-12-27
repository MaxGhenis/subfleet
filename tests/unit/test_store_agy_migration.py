import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from subfleet import store


@pytest.fixture
def old(tmp_path):
    path = tmp_path / "state.sqlite3"
    schema = Path(store.__file__).with_name("store_schema.sql").read_text()
    with sqlite3.connect(path) as db:
        db.executescript(schema.replace("'claude','agy'", "'claude'"))
        db.executescript("""
            INSERT INTO schema_version VALUES(15,'now');
            INSERT INTO lanes(rowid,lane_id,provider,account_key,credential_ref,credential_kind,created_at,updated_at)
            VALUES(9,'claude-1','claude','fixture','fake','home','now','now');
            INSERT INTO readings(lane_id,scope,window,label,source,observed_at)
            VALUES('claude-1','account','five_hour','unknown','fixture','now');
            INSERT INTO closures(lane_id,scope,until_at,reason,clock_source,created_at)
            VALUES('claude-1','account','later','cooldown','guessed','now');
            INSERT INTO jobs(job_id,request_id,payload_digest,kind,state,workdir,prompt_path,sandbox,created_at)
            VALUES('job','request','digest','dispatch','queued','work','prompt','read-only','now');
            INSERT INTO attempts(attempt_id,job_id,seq,lane_id,model_requested,state,reserved_at)
            VALUES('a','job',1,'claude-1','opus','succeeded','now');
        """)
    db.close()
    return path


def rows(path):
    with sqlite3.connect(path) as db:
        return [db.execute(f"SELECT rowid,* FROM {name}").fetchall()
                for name in ("lanes", "readings", "closures", "jobs", "attempts")]


def test_once(old, monkeypatch):
    before = rows(old)
    with store.Store(old) as migrated, store.Store(old.parent / "fresh") as fresh:
        assert migrated.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert migrated.conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 16
        sql = "SELECT name,sql FROM sqlite_master WHERE tbl_name='lanes' ORDER BY name"
        assert migrated.query(sql) == fresh.query(sql)
    assert not (old.parent / "fresh.before-v16").exists()
    backup = old.with_name(old.name + ".before-v16")
    assert rows(old) == rows(backup) == before
    with sqlite3.connect(backup) as db:
        assert db.execute("SELECT MAX(version) FROM schema_version").fetchone() == (15,)
    monkeypatch.setattr(store, "_rebuild_lanes", lambda db: pytest.fail("repeated rebuild"))
    for _ in range(2):
        with store.Store(old):
            pass


def test_preserve_custom_objects(old):
    with sqlite3.connect(old) as db:
        db.executescript("""
            CREATE INDEX custom ON lanes(plan);
            CREATE TRIGGER keep AFTER INSERT ON lanes BEGIN SELECT 1; END;
        """)
    with store.Store(old) as migrated:
        assert len(migrated.query("SELECT sql FROM sqlite_master WHERE name IN ('custom','keep')")) == 2


@pytest.mark.parametrize("fault", ["orphan", "crash", "space", "existing"])
def test_rollback(old, monkeypatch, fault):
    backup = old.with_name(old.name + ".before-v16")
    if fault == "orphan":
        with sqlite3.connect(old) as db:
            db.execute("UPDATE readings SET lane_id='missing'")
    elif fault == "crash":
        def crash(db):
            db.execute("DROP TABLE lanes")
            raise RuntimeError("crash")
        monkeypatch.setattr(store, "_rebuild_lanes", crash)
    elif fault == "space":
        monkeypatch.setattr(store.sys, "platform", "linux")
        monkeypatch.setattr(store.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    else:
        with backup.open("xb") as f:
            f.write(b"invalid")
    before = rows(old)
    with pytest.raises(RuntimeError, match="Foreign key|crash|5 GB|pre-v16"):
        store.Store(old)
    assert rows(old) == before
    with sqlite3.connect(old) as db:
        assert db.execute("SELECT MAX(version) FROM schema_version").fetchone() == (15,)
    if fault == "existing":
        assert backup.read_bytes() == b"invalid"


def test_writer_excluded_until_rebuild(old, monkeypatch):
    rebuild = store._rebuild_lanes
    def guarded(db):
        assert old.with_name(old.name + ".before-v16").exists()
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 0
        with sqlite3.connect(old, timeout=0) as other, pytest.raises(sqlite3.OperationalError, match="locked"):
            other.execute("BEGIN IMMEDIATE")
        rebuild(db)
    monkeypatch.setattr(store, "_rebuild_lanes", guarded)
    with store.Store(old) as upgraded:
        upgraded.conn.execute("UPDATE lanes SET provider='agy'")
        with pytest.raises(sqlite3.IntegrityError):
            upgraded.conn.execute("UPDATE lanes SET provider='other'")


def test_wrong_counts(old):
    backup = old.with_name(old.name + ".before-v16")
    with sqlite3.connect(old) as source, sqlite3.connect(backup) as copy:
        source.backup(copy)
        copy.execute("DELETE FROM jobs")
    with pytest.raises(store.SchemaVersionError, match="count") as error:
        store.Store(old)
    assert str(backup) in str(error.value) and "earlier try" in str(error.value)
    assert "Move it aside" in str(error.value)
    assert not rows(backup)[3]


def test_partial_copy(old, monkeypatch):
    def interrupted(source, destination):
        destination.write_bytes(b"partial")
        raise OSError("interrupted")

    monkeypatch.setattr(store, "_copy_store", interrupted)
    with pytest.raises(store.SchemaVersionError, match="interrupted"):
        store.Store(old)
    assert not list(old.parent.glob("*.before-v16*"))


def test_only_lane_children(old):
    with sqlite3.connect(old) as db:
        db.executescript("""
            CREATE TABLE unrelated(id REFERENCES jobs(job_id));
            INSERT INTO unrelated VALUES ('missing');
            CREATE TABLE custom_child(id REFERENCES lanes(lane_id));
        """)
        db.execute("PRAGMA journal_mode=WAL")
    db.close()
    with store.Store(old):
        pass
    assert not list(old.parent.glob("*.before-v16-*"))


def test_retry_leaves_no_sidecars(old):
    backup = old.with_name(old.name + ".before-v16")
    with sqlite3.connect(old) as source, sqlite3.connect(backup) as copy:
        source.backup(copy)
        copy.execute("PRAGMA journal_mode=WAL")
    source.close()
    copy.close()
    with store.Store(old):
        pass
    assert not list(old.parent.glob("*.before-v16-*"))


def test_custom_reference(old):
    with sqlite3.connect(old) as db:
        db.executescript("""
            CREATE TABLE extra(id REFERENCES lanes(lane_id));
            INSERT INTO extra VALUES ('missing');
        """)
    with pytest.raises(store.SchemaVersionError, match="Foreign key"):
        store.Store(old)


@pytest.mark.parametrize("extra", [False, True])
def test_interrupted_copy(old, extra):
    stage = old.with_name(old.name + ".before-v16-staging")
    stage.mkdir()
    candidate = stage / (old.name + ".before-v16")
    candidate.write_bytes(b"unfinished")
    if extra:
        (stage / "other").touch()
        with pytest.raises(store.SchemaVersionError, match=stage.name):
            store.Store(old)
        assert candidate.read_bytes() == b"unfinished"
    else:
        with store.Store(old):
            assert not stage.exists()


def test_alternate_check(old):
    with sqlite3.connect(old) as db:
        db.execute("PRAGMA writable_schema=ON")
        db.execute("""UPDATE sqlite_master SET sql=replace(sql, "'codex','claude'", "'claude','codex'")
                      WHERE name='lanes'""")
    with pytest.raises(store.SchemaVersionError, match="provider"):
        store.Store(old)
    assert not old.with_name(old.name + ".before-v16").exists()
    with sqlite3.connect(old) as db:
        assert db.execute("SELECT MAX(version) FROM schema_version").fetchone() == (15,)


def test_copy_verified_before_publication(old, monkeypatch):
    copy = store._copy_store
    backup = old.with_name(old.name + ".before-v16")

    def corrupt(source, destination):
        copy(source, destination)
        assert not backup.exists()
        with sqlite3.connect(destination) as db:
            db.execute("DELETE FROM jobs")
        db.close()

    monkeypatch.setattr(store, "_copy_store", corrupt)
    with pytest.raises(store.SchemaVersionError, match="count"):
        store.Store(old)
    assert not backup.exists()
    monkeypatch.setattr(store, "_copy_store", copy)
    before = rows(old)
    with store.Store(old):
        assert backup.is_file() and rows(backup) == before


@pytest.mark.parametrize("busy", [True, False])
def test_checkpoint_fence(old, monkeypatch, busy):
    connect = sqlite3.connect

    class Connection(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == "PRAGMA wal_checkpoint(TRUNCATE)":
                if busy:
                    return super().execute("SELECT 1, 1, 0")
                result = super().execute(sql).fetchone()
                assert result[0] == 0
                with connect(old) as writer:
                    writer.execute("UPDATE lanes SET plan='changed'")
                writer.close()
                return super().execute("SELECT 0, 0, 0")
            return super().execute(sql, *args)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Connection, **kw))
    with pytest.raises(store.SchemaVersionError, match="checkpoint" if busy else "changed"):
        store.Store(old)
    assert not old.with_name(old.name + ".before-v16").exists()


def test_reserve_before_copy(old, monkeypatch):
    monkeypatch.setattr(store.sys, "platform", "linux")
    monkeypatch.setattr(store.shutil, "disk_usage", lambda path: SimpleNamespace(free=5 * 1024**3))
    monkeypatch.setattr(store.shutil, "copyfileobj", lambda *a: pytest.fail("copy started"))
    with pytest.raises(store.SchemaVersionError, match="5 GB"):
        store.Store(old)


def test_double_check(old):
    with sqlite3.connect(old) as db:
        db.execute("PRAGMA writable_schema=ON")
        check = "CHECK (provider IN ('codex','claude'))"
        db.execute("UPDATE sqlite_master SET sql=replace(sql, ?, ?) WHERE name='lanes'",
                   (check, check + " " + check))
    with pytest.raises(store.SchemaVersionError, match="provider"):
        store.Store(old)
    assert not old.with_name(old.name + ".before-v16").exists()


def test_interrupted_upgrade_files(old):
    stage = old.with_name(old.name + ".before-v16-staging")
    stage.mkdir()
    for suffix in ("", "-wal", "-shm"):
        (stage / (old.name + ".before-v16" + suffix)).touch()
    with store.Store(old):
        assert not stage.exists()
