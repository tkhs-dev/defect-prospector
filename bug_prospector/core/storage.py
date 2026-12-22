from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from .models.record import BugRecord
from .process import DiskFullError

logger = logging.getLogger(__name__)

# 別プロセス（複数プロジェクトの同時実行）が書き込み中でロックが取れないときの待ち時間・再試行
_BUSY_TIMEOUT = 60.0
_SAVE_RETRIES = 3

_DDL = """
CREATE TABLE IF NOT EXISTS bug_records (
    id           TEXT PRIMARY KEY,
    tracker_type TEXT,
    language     TEXT,
    severity     TEXT,
    collected_at TEXT NOT NULL,
    record_json  TEXT NOT NULL
)
"""


class Storage:

    def __init__(self, dataset_dir: Path) -> None:
        dataset_dir.mkdir(parents=True, exist_ok=True)
        self._db = dataset_dir / "dataset.db"
        with self._connect() as conn:
            conn.execute(_DDL)

    def save(self, record: BugRecord) -> None:
        """
        レコードを保存する。ディスク不足（SQLITE_FULL）なら DiskFullError で実行全体を止める（以降の
        レコードも保存できないため）。ロック待ちで失敗したら間をおいて再試行し、それでも失敗したら送出する。
        """
        data = json.dumps(asdict(record), default=_serialize)
        row = (
            record.id,
            record.source.tracker_type,
            record.reproduction.environment.language,
            record.source.severity,
            record.metadata.collected_at.isoformat(),
            data,
        )
        for attempt in range(1, _SAVE_RETRIES + 1):
            try:
                with self._connect() as conn:
                    conn.execute("INSERT OR REPLACE INTO bug_records VALUES (?,?,?,?,?,?)", row)
                return
            except sqlite3.OperationalError as e:
                message = str(e)
                if "disk is full" in message:
                    raise DiskFullError(f"could not save {record.id}: {message}") from e
                if "locked" not in message and "busy" not in message or attempt == _SAVE_RETRIES:
                    raise
                logger.warning(f"  [{record.id}] database busy ({message}); retrying save ({attempt}/{_SAVE_RETRIES})")
                time.sleep(5 * attempt)

    def exists(self, bug_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM bug_records WHERE id = ?", (bug_id,)
            ).fetchone()
            return row is not None

    def get(self, bug_id: str) -> BugRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT record_json FROM bug_records WHERE id = ?", (bug_id,)
            ).fetchone()
        if row is None:
            return None
        return BugRecord.from_dict(json.loads(row[0]))

    def list_all(self) -> list[BugRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT record_json FROM bug_records ORDER BY collected_at DESC"
            ).fetchall()
        return [BugRecord.from_dict(json.loads(r[0])) for r in rows]

    def list_by_tracker(self, prefix: str) -> list[BugRecord]:
        """
        source.tracker_url が prefix で始まるレコードだけを読む（list_all と同じ順）。データベース全体を
        メモリに載せないので、プロジェクトごとの処理を並べて実行できる。
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT record_json FROM bug_records"
                " WHERE substr(json_extract(record_json, '$.source.tracker_url'), 1, length(?1)) = ?1"
                " ORDER BY collected_at DESC",
                (prefix,),
            ).fetchall()
        return [BugRecord.from_dict(json.loads(r[0])) for r in rows]

    def count(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM bug_records").fetchone()[0]

    def delete(self, bug_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM bug_records WHERE id = ?", (bug_id,))

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db, timeout=_BUSY_TIMEOUT)
        conn.isolation_level = None  # autocommit
        return conn


def _serialize(obj):
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"Cannot serialize {type(obj)}")
