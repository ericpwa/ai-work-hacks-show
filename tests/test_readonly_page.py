"""Real Streamlit + cloud query code against a synthetic, read-only SQLite test double.

No network, API credentials, production data, or application SQLite fallback.
This does not test the Supabase service, its SDK transport, or RLS.
"""
import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from streamlit.testing.v1 import AppTest

import data_store
import data_store_sqlite
import data_store_supabase as cloud


class ReadOnly:
    """Narrow subset of the request builder used when the public UI loads."""

    def __init__(self, db, fail_at):
        self.db, self.fail_at = db, fail_at
        self.reads, self.denied = [], []

    def table(self, name):
        assert name in ("classes", "submissions", "votes")
        self.name, self.filters, self.sort, self.cap = name, [], [], None
        return self

    def select(self, fields):
        assert fields in ("*", "class_code", "id,votes", "voter_label")
        self.fields = fields
        return self

    def eq(self, key, value):
        assert key in ("class_code", "hidden", "day")
        self.filters.append((key, value))
        return self

    def order(self, key, desc=False):
        assert key in ("votes", "created_at", "id")
        self.sort.append(key + (" DESC" if desc else " ASC"))
        return self

    def limit(self, n):
        self.cap = int(n)
        return self

    def __getattr__(self, method):
        self.denied.append(method)
        raise AssertionError("unexpected operation: " + method)

    def execute(self):
        self.reads.append(self.name)
        if len(self.reads) == self.fail_at:
            raise ConnectionError("ISOLATION_CANARY")
        sql = f"SELECT {self.fields} FROM {self.name}"
        if self.filters:
            sql += " WHERE " + " AND ".join(key + "=?" for key, _ in self.filters)
        if self.sort:
            sql += " ORDER BY " + ", ".join(self.sort)
        if self.cap is not None:
            sql += " LIMIT " + str(self.cap)
        rows = self.db.execute(sql, [v for _, v in self.filters])
        return SimpleNamespace(data=[dict(row) for row in rows])


@pytest.fixture
def readonly(tmp_path):
    path = tmp_path / "synthetic.db"
    seed = sqlite3.connect(path)
    seed.executescript("""
        CREATE TABLE classes(class_code, class_title, phase);
        CREATE TABLE submissions(id, class_code, hidden, votes, created_at,
                                 day, name, role, work_title, summary, link);
        CREATE TABLE votes(class_code, voter_label);
        INSERT INTO classes VALUES ('DDTEST','Synthetic','collecting');
        INSERT INTO submissions VALUES
          (1,'DDTEST',0,3,'2026-01-01','A','A','R','VISIBLE_Q7','S','https://example.invalid/a'),
          (2,'DDTEST',1,9,'2026-01-01','A','B','R','HIDDEN_Q7','S','https://example.invalid/b'),
          (3,'OTHER',0,8,'2026-01-01','A','C','R','OTHER_Q7','S','https://example.invalid/c');
        INSERT INTO votes VALUES ('DDTEST','SYN-A'),('OTHER','SYN-B');
    """)
    seed.close()
    digest = hashlib.sha256(path.read_bytes()).digest()
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        db.execute("INSERT INTO classes VALUES ('NEGATIVE', '', '')")
    try:
        yield db
    finally:
        db.close()
        assert hashlib.sha256(path.read_bytes()).digest() == digest


@pytest.mark.parametrize("failure", [None, *range(1, 9)])
def test_cloud_page_read_boundary(readonly, failure):
    client = ReadOnly(readonly, failure)
    data_store._backend.cache_clear()
    try:
        with patch.object(data_store, "active_backend_name", return_value="supabase"), \
             patch.object(cloud, "client", return_value=client), \
             patch.object(cloud, "purge_old_data", side_effect=AssertionError) as purge, \
             patch.object(cloud, "ensure_class", side_effect=AssertionError) as ensure, \
             patch.object(data_store_sqlite, "init_db", side_effect=AssertionError) as fallback, \
             patch("socket.socket.connect", side_effect=AssertionError) as network:
            app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"))
            app.session_state["class_code"] = "DDTEST"
            app.run(timeout=15)
            assert not app.exception
            if failure:
                assert len(client.reads) == failure
                assert any("資料服務暫時無法使用" in err.value for err in app.error)
                assert "ISOLATION_CANARY" not in str(app)
                client.fail_at = None
                client.reads.clear()
                app.run(timeout=15)
            for n in (1, 2):
                assert not app.exception and not app.error
                assert len(client.reads) == n * 8
                assert [m.value for m in app.metric[:4]] == ["DDTEST", "1", "3", "1"]
                visible = " ".join(m.value for m in app.markdown)
                assert "VISIBLE_Q7" in visible
                assert "HIDDEN_Q7" not in visible and "OTHER_Q7" not in visible
                if n == 1:
                    app.run(timeout=15)
            assert not client.denied
            assert readonly.total_changes == 0
            for guard in (purge, ensure, fallback, network):
                guard.assert_not_called()
    finally:
        data_store._backend.cache_clear()
