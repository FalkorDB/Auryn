"""Graph portability via RDB (core.portability): export = SAVE + copy the RDB; import = validate +
copy it into a backend's db path. The full round-trip (copy a store.db into a fresh AURYN_HOME
and see every graph via `auryn list`) is the design's whole point -- these lock the file mechanics."""

from __future__ import annotations

import pytest

from auryn.core import portability


def test_export_produces_a_loadable_rdb(falkordb_connection, graph, tmp_path):
    graph.query("CREATE (:Function {id: 'f1', name: 'connect'})")
    dest = tmp_path / "shared.rdb"
    try:
        out = portability.export_graph(falkordb_connection, dest)
    except FileNotFoundError:
        pytest.skip("backend RDB not on this filesystem (remote server) -- export needs a local RDB")
    assert out == dest and dest.exists()
    assert dest.read_bytes()[:5] in (b"REDIS", b"VALKE")
    assert dest.stat().st_size > 0


def test_export_waits_for_a_background_save_the_server_is_running(tmp_path):
    """The server refuses SAVE while its own background save runs: the export waits it out."""
    class Conn:
        def __init__(self):
            self.calls = 0

        def execute_command(self, *args):
            if args[0] == "SAVE":
                self.calls += 1
                if self.calls < 3:
                    raise Exception("Background save already in progress")
                return "OK"
            return [args[2], str(tmp_path) if args[2] == "dir" else "dump.rdb"]

    conn = Conn()
    (tmp_path / "dump.rdb").write_bytes(b"VALKE0011")
    client = type("C", (), {"connection": conn})()
    out = portability.export_graph(client, tmp_path / "out.rdb")
    assert conn.calls == 3 and out.read_bytes() == b"VALKE0011"


def test_export_gives_up_when_the_background_save_outlasts_the_wait():
    class Conn:
        calls = 0

        def execute_command(self, *args):
            Conn.calls += 1
            raise Exception("Background save already in progress")

    with pytest.raises(Exception, match="Background save already in progress"):
        portability._save(Conn(), wait=0.25)
    assert 1 < Conn.calls < 10  # it retried, then stopped at the deadline (0.1 s apart)


def test_export_raises_other_save_errors(tmp_path):
    class Conn:
        def execute_command(self, *args):
            raise Exception("MISCONF Errors writing to the RDB")

    with pytest.raises(Exception, match="MISCONF"):
        portability.export_graph(type("C", (), {"connection": Conn()})(), tmp_path / "out.rdb")


def test_import_copies_a_valid_rdb_into_the_target_db_path(tmp_path):
    src = tmp_path / "src.rdb"
    src.write_bytes(b"VALKE0011" + b"\x00" * 32)
    dst = tmp_path / "home" / "store.db"  # parent doesn't exist yet -- import must create it
    out = portability.import_graph(src, dst)
    assert out == dst and dst.read_bytes() == src.read_bytes()


def test_import_rejects_a_non_rdb_file(tmp_path):
    bad = tmp_path / "graph.json"
    bad.write_text('{"nodes": [], "edges": []}')
    with pytest.raises(ValueError, match="not a Redis or Valkey RDB"):
        portability.import_graph(bad, tmp_path / "store.db")


def test_import_accepts_a_redis_rdb(tmp_path):
    src = tmp_path / "legacy.rdb"
    src.write_bytes(b"REDIS0011" + b"\x00" * 32)
    dst = tmp_path / "store.db"
    assert portability.import_graph(src, dst).read_bytes() == src.read_bytes()


def test_import_missing_source_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        portability.import_graph(tmp_path / "nope.rdb", tmp_path / "store.db")


def test_embedded_store_upgrade_backs_up_redis_store(tmp_path):
    from auryn.core import graph_client

    db = tmp_path / "store.db"
    db.write_bytes(b"REDIS0011")
    backup = tmp_path / "store.db.pre-falkordblite-1.0.0.backup"
    assert graph_client._backup_embedded_store(str(db)) == str(backup)
    assert backup.read_bytes() == db.read_bytes() == b"REDIS0011"
    # a restart before the backend saved (still Redis-format): the backup of these bytes is kept
    assert graph_client._backup_embedded_store(str(db)) == str(backup)
    assert backup.read_bytes() == b"REDIS0011"
    # a backup of other bytes is never overwritten
    db.write_bytes(b"REDIS0012")
    with pytest.raises(FileExistsError, match="already exists"):
        graph_client._backup_embedded_store(str(db))
    assert backup.read_bytes() == b"REDIS0011"


def test_failed_backup_is_not_published(tmp_path, monkeypatch):
    import shutil

    from auryn.core import graph_client

    db = tmp_path / "store.db"
    db.write_bytes(b"REDIS0011")

    def failed_copy(src, dst):
        open(dst, "wb").write(b"RED")
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copy2", failed_copy)
    with pytest.raises(OSError, match="disk full"):
        graph_client._backup_embedded_store(str(db))
    assert list(tmp_path.iterdir()) == [db]
