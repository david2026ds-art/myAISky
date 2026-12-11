"""SQLite 적재 허브 — backend/weather_logs.db 자동 생성 및 CRUD."""

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import List, Optional

DB_PATH = Path(__file__).resolve().parent / "weather_logs.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS weather_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    temperature REAL    NOT NULL,
    condition   TEXT    NOT NULL,
    timestamp   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_weather_logs_timestamp ON weather_logs (timestamp);
"""


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """DB 파일과 테이블이 없으면 생성 (서버 시작 시 호출)."""
    with closing(get_connection()) as conn, conn:
        conn.executescript(SCHEMA)


def find_by_timestamp(timestamp: str) -> Optional[dict]:
    with closing(get_connection()) as conn:
        row = conn.execute("SELECT * FROM weather_logs WHERE timestamp = ?", (timestamp,)).fetchone()
    return dict(row) if row else None


def find_latest_observation() -> Optional[dict]:
    """가장 최근의 기상청 실측 적재분(정시 관측 시각 'YYYY-MM-DDTHH:00:00+09:00')을 읽기 전용으로 조회."""
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT * FROM weather_logs WHERE timestamp LIKE '____-__-__T__:00:00+09:00' "
            "ORDER BY timestamp DESC LIMIT 1"
        ).fetchone()
    return dict(row) if row else None


def insert_weather_log(temperature: float, condition: str, timestamp: datetime) -> dict:
    """기상 데이터 1건 적재. 값은 파라미터 바인딩(?)으로 전달해 SQL 인젝션을 방지."""
    with closing(get_connection()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO weather_logs (temperature, condition, timestamp) VALUES (?, ?, ?)",
            (float(temperature), str(condition), timestamp.isoformat(timespec="seconds")),
        )
        row = conn.execute("SELECT * FROM weather_logs WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


def list_weather_logs(limit: int = 20, offset: int = 0) -> List[dict]:
    with closing(get_connection()) as conn:
        rows = conn.execute(
            "SELECT * FROM weather_logs ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset)
        ).fetchall()
    return [dict(r) for r in rows]


def get_weather_log(log_id: int) -> Optional[dict]:
    with closing(get_connection()) as conn:
        row = conn.execute("SELECT * FROM weather_logs WHERE id = ?", (log_id,)).fetchone()
    return dict(row) if row else None


def count_weather_logs() -> int:
    with closing(get_connection()) as conn:
        return conn.execute("SELECT COUNT(*) FROM weather_logs").fetchone()[0]
