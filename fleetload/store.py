"""SQLite history in .fleetload/fleetload.db. Only the coordinator process ever writes."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA_VERSION = 2
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, started REAL, name TEXT, target TEXT, kind TEXT, env TEXT,
  config_json TEXT, verdict TEXT, summary_json TEXT, report_json TEXT);
CREATE TABLE IF NOT EXISTS windows(
  run_id INTEGER, worker TEXT, seq INTEGER, vus INTEGER, count INTEGER, errors INTEGER,
  cpu REAL, lag_ms REAL, hist_json TEXT);
CREATE INDEX IF NOT EXISTS windows_run ON windows(run_id);
"""


class Store:
    def __init__(self, root="."):
        d = Path(root) / ".fleetload"
        d.mkdir(parents=True, exist_ok=True)
        try:
            d.chmod(0o700)  # results can reveal internal hosts; keep them private (no-op on Windows)
        except OSError:
            pass
        self.db = sqlite3.connect(d / "fleetload.db")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self):
        """PRAGMA user_version: 1 = first release (no report_json), 2 = adds report_json."""
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(runs)")]
        if "report_json" not in cols:
            self.db.execute("ALTER TABLE runs ADD COLUMN report_json TEXT")
        self.db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        self.db.commit()

    def create_run(self, test) -> int:
        cur = self.db.execute(
            "INSERT INTO runs(started,name,target,kind,env,config_json,verdict) "
            "VALUES(?,?,?,?,?,?,'running')",
            (time.time(), test.name, test.safe_target, test.kind, test.environment,
             json.dumps(test.to_dict())))
        self.db.commit()
        return cur.lastrowid

    def add_windows(self, run_id: int, rows: list[tuple[str, dict]]):
        self.db.executemany(
            "INSERT INTO windows VALUES(?,?,?,?,?,?,?,?,?)",
            [(run_id, w, d["seq"], d["vus"], d["count"], d["errors"], d["cpu"], d["lag_ms"],
              json.dumps(d["hist"])) for w, d in rows])
        self.db.commit()

    def finish_run(self, run_id: int, verdict: str, summary: dict, report: dict | None = None):
        self.db.execute("UPDATE runs SET verdict=?, summary_json=?, report_json=? WHERE id=?",
                        (verdict, json.dumps(summary), json.dumps(report) if report else None,
                         run_id))
        self.db.commit()

    def get_report(self, run_id: int) -> dict | None:
        row = self.db.execute("SELECT report_json FROM runs WHERE id=?", (run_id,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def previous(self, name: str, kind: str, before_id: int) -> dict | None:
        row = self.db.execute(
            "SELECT id, summary_json FROM runs WHERE name=? AND kind=? AND id<? "
            "AND summary_json IS NOT NULL ORDER BY id DESC LIMIT 1", (name, kind, before_id)
        ).fetchone()
        return {"id": row[0], **json.loads(row[1])} if row else None

    def get(self, run_id: int) -> dict | None:
        row = self.db.execute(
            "SELECT id,name,kind,env,verdict,summary_json FROM runs WHERE id=?", (run_id,)
        ).fetchone()
        if not row:
            return None
        return {"id": row[0], "name": row[1], "kind": row[2], "env": row[3],
                "verdict": row[4], **(json.loads(row[5]) if row[5] else {})}

    def history(self, limit=20) -> list[dict]:
        rows = self.db.execute(
            "SELECT id,started,name,kind,env,verdict,summary_json FROM runs "
            "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for id_, started, name, kind, env, verdict, sj in rows:
            s = json.loads(sj) if sj else {}
            out.append({"id": id_, "started": started, "name": name, "kind": kind, "env": env,
                        "verdict": verdict, **{k: s.get(k) for k in
                                               ("rps", "p95_ms", "error_rate")}})
        return out

    def close(self):
        self.db.close()
