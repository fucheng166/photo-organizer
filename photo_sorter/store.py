"""SQLite 存储：照片清单、识别结果缓存、API 调用账本。"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (
    dataset TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    abs_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER,
    width INTEGER, height INTEGER,
    exif_time TEXT, device TEXT,
    split TEXT,                -- dev / holdout
    label_folder TEXT,         -- 人工分类的原始文件夹名
    label_category TEXT,       -- 对齐后的标准分类
    label_line TEXT, label_tower TEXT, label_date TEXT, label_project TEXT,
    note TEXT,
    PRIMARY KEY (dataset, rel_path)
);
CREATE INDEX IF NOT EXISTS idx_photos_sha ON photos(sha256);

CREATE TABLE IF NOT EXISTS results (
    sha256 TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    max_side INTEGER NOT NULL,
    status TEXT NOT NULL,      -- ok / parse_error / api_error
    raw TEXT,                  -- 模型原始输出
    result_json TEXT,          -- 标准化结果
    error TEXT,
    input_tokens INTEGER, output_tokens INTEGER,
    cost REAL, latency_s REAL,
    created_at TEXT,
    PRIMARY KEY (sha256, model, prompt_version, max_side)
);

CREATE TABLE IF NOT EXISTS api_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    month TEXT NOT NULL,
    task_id TEXT,
    model TEXT,
    sha256 TEXT,
    input_tokens INTEGER, output_tokens INTEGER,
    cost REAL,
    ok INTEGER,
    mock INTEGER DEFAULT 0
);
"""


class Store:
    def __init__(self, db_path: Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self):
        self.conn.close()

    # ---- photos ----
    def upsert_photo(self, rec: dict):
        cols = list(rec)
        sql = (f"INSERT INTO photos ({','.join(cols)}) VALUES ({','.join('?' * len(cols))}) "
               f"ON CONFLICT(dataset, rel_path) DO UPDATE SET "
               + ",".join(f"{c}=excluded.{c}" for c in cols if c not in ("dataset", "rel_path")))
        with self._lock:
            self.conn.execute(sql, [rec[c] for c in cols])
            self.conn.commit()

    def photos(self, dataset: str, split: str | None = None) -> list[sqlite3.Row]:
        q = "SELECT * FROM photos WHERE dataset=?"
        args: list = [dataset]
        if split:
            q += " AND split=?"
            args.append(split)
        return self.conn.execute(q + " ORDER BY rel_path", args).fetchall()

    def update_labels(self, dataset: str, rel_path: str, **labels):
        sets = ",".join(f"{k}=?" for k in labels)
        with self._lock:
            self.conn.execute(f"UPDATE photos SET {sets} WHERE dataset=? AND rel_path=?",
                              [*labels.values(), dataset, rel_path])
            self.conn.commit()

    # ---- results cache ----
    def get_result(self, sha256: str, model: str, prompt_version: str, max_side: int):
        return self.conn.execute(
            "SELECT * FROM results WHERE sha256=? AND model=? AND prompt_version=? AND max_side=?",
            (sha256, model, prompt_version, max_side)).fetchone()

    def save_result(self, sha256, model, prompt_version, max_side, status, raw, result,
                    error, input_tokens, output_tokens, cost, latency_s):
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO results VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sha256, model, prompt_version, max_side, status, raw,
                 json.dumps(result, ensure_ascii=False) if result is not None else None,
                 error, input_tokens, output_tokens, cost, latency_s,
                 datetime.now().isoformat(timespec="seconds")))
            self.conn.commit()

    def reparse(self, prompt_version: str, parse) -> int:
        """用当前的解析程序重新解析已缓存的模型原始输出（不重新调用 API，不花钱）。
        用于修复解析缺陷后让已付费的结果直接生效。返回结果有变化的条数。"""
        rows = self.conn.execute(
            "SELECT sha256, model, max_side, status, raw, result_json, error FROM results "
            "WHERE prompt_version=? AND raw IS NOT NULL AND status IN ('ok', 'parse_error')",
            (prompt_version,)).fetchall()
        changed = []
        for r in rows:
            try:
                res, status, err = parse(r["raw"]), "ok", None
            except Exception as e:  # noqa: BLE001
                head = " ".join((r["raw"] or "").split())[:200]
                res, status, err = (None, "parse_error",
                                    f"{type(e).__name__}: {e}；模型原始输出开头：{head}")
            js = json.dumps(res, ensure_ascii=False) if res is not None else None
            if status != r["status"] or js != r["result_json"] or (
                    status == "parse_error" and err != r["error"]):
                changed.append((status, js, err, r["sha256"], r["model"], prompt_version,
                                r["max_side"]))
        if changed:
            with self._lock:
                self.conn.executemany(
                    "UPDATE results SET status=?, result_json=?, error=? WHERE sha256=? AND "
                    "model=? AND prompt_version=? AND max_side=?", changed)
                self.conn.commit()
        return len(changed)

    # ---- ledger ----
    def log_call(self, task_id, model, sha256, in_tok, out_tok, cost, ok, mock=False):
        now = datetime.now()
        with self._lock:
            self.conn.execute(
                "INSERT INTO api_calls (ts, month, task_id, model, sha256, input_tokens,"
                " output_tokens, cost, ok, mock) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (now.isoformat(timespec="seconds"), now.strftime("%Y-%m"), task_id, model,
                 sha256, in_tok, out_tok, cost, int(ok), int(mock)))
            self.conn.commit()

    def avg_output_tokens(self, model: str, last: int = 200, min_n: int = 5) -> float | None:
        """该模型最近成功调用的平均输出 Token；样本不足返回 None。"""
        rows = self.conn.execute(
            "SELECT output_tokens FROM api_calls WHERE model=? AND ok=1 AND mock=0"
            " AND output_tokens>0 ORDER BY id DESC LIMIT ?", (model, last)).fetchall()
        if len(rows) < min_n:
            return None
        return sum(r[0] for r in rows) / len(rows)

    def month_spent(self, month: str | None = None) -> float:
        month = month or datetime.now().strftime("%Y-%m")
        r = self.conn.execute(
            "SELECT COALESCE(SUM(cost),0) FROM api_calls WHERE month=? AND mock=0",
            (month,)).fetchone()
        return float(r[0])

    def task_stats(self, task_id: str) -> dict:
        r = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0),"
            " COALESCE(SUM(cost),0) FROM api_calls WHERE task_id=?", (task_id,)).fetchone()
        return {"calls": r[0], "input_tokens": r[1], "output_tokens": r[2], "cost": r[3]}
