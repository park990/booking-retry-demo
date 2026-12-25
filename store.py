"""SQLite 표. 중복을 막는 일은 코드의 확인이 아니라 여기의 유니크 제약이 한다."""
from __future__ import annotations

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals(
  approval_id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  hospital_id TEXT NOT NULL,
  dept TEXT NOT NULL,
  slot TEXT NOT NULL,
  slot_at REAL NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('OPEN','USED','CLOSED')),
  created_at REAL NOT NULL
);
-- 같은 사용자, 병원, 진료과, 시간에 열려 있는 승인은 하나뿐이다.
CREATE UNIQUE INDEX IF NOT EXISTS one_open_approval
  ON approvals(user_id, hospital_id, dept, slot) WHERE status = 'OPEN';

CREATE TABLE IF NOT EXISTS bookings(
  id INTEGER PRIMARY KEY,
  approval_id TEXT NOT NULL UNIQUE REFERENCES approvals(approval_id),  -- 승인 하나에 요청 하나
  request_key TEXT NOT NULL UNIQUE,                                    -- 병원에 보내는 요청 번호
  user_id TEXT NOT NULL,
  hospital_id TEXT NOT NULL,
  dept TEXT NOT NULL,
  slot TEXT NOT NULL,
  slot_at REAL NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('APPROVED','SENDING','UNKNOWN','CONFIRMED','REJECTED','EXPIRED')),
  hospital_ref TEXT,
  send_count INTEGER NOT NULL DEFAULT 0,
  first_sent_at REAL,
  last_sent_at REAL,
  unknown_since REAL,
  user_report TEXT,
  updated_at REAL NOT NULL
);
-- 끝나지 않은 요청이나 확정된 예약이 있으면 같은 시간의 새 요청을 만들 수 없다.
CREATE UNIQUE INDEX IF NOT EXISTS one_live_booking
  ON bookings(user_id, hospital_id, dept, slot) WHERE state NOT IN ('REJECTED','EXPIRED');

CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY,
  booking_id INTEGER NOT NULL,
  at REAL NOT NULL,
  kind TEXT NOT NULL,
  detail TEXT
);
CREATE TABLE IF NOT EXISTS operator_tasks(
  id INTEGER PRIMARY KEY,
  booking_id INTEGER NOT NULL,
  kind TEXT NOT NULL,
  created_at REAL NOT NULL,
  done INTEGER NOT NULL DEFAULT 0,
  UNIQUE(booking_id, kind)
);
"""


def connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=10, isolation_level=None)  # 트랜잭션은 직접 연다
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=10000")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    return con
