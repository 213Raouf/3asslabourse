"""Base des trades démo (séparée) et lecture seule de la base du bot."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from catalyst.timeutil import iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id           INTEGER PRIMARY KEY,
    alert_key    TEXT NOT NULL UNIQUE,
    score_id     INTEGER,
    symbol       TEXT NOT NULL,        -- titre tradé (cotation américaine)
    title        TEXT NOT NULL,
    tier         TEXT,
    event_type   TEXT,
    t_alert      TEXT NOT NULL,
    status       TEXT NOT NULL,        -- voir trader.py
    note         TEXT,                 -- pourquoi aucun trade, ou dernier incident
    enter_from   TEXT,
    enter_until  TEXT,
    race_from    TEXT,                 -- nouvelle lue en séance : le délai maximum de décision part d'ici
    attempts     INTEGER NOT NULL DEFAULT 0,
    decided_at   TEXT,
    action       TEXT,
    quality      INTEGER,
    duration     TEXT,
    reason       TEXT,
    client_id    TEXT,
    qty          REAL,
    limit_price  REAL,
    stop         REAL,
    target       REAL,
    submitted_at TEXT,
    entry_price  REAL,
    entry_at     TEXT,
    exit_due     TEXT,
    close_id     TEXT,
    exit_price   REAL,
    exit_at      TEXT,
    exit_reason  TEXT,
    pnl_usd      REAL,
    pnl_pct      REAL
);
CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
"""


class TradeStore:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        if "race_from" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(trades)")}:  # base d'une version antérieure
            self.conn.execute("ALTER TABLE trades ADD COLUMN race_from TEXT")

    def add(self, **fields: Any) -> None:
        """Sans effet si l'alerte est déjà connue."""
        marks = ",".join("?" * len(fields))
        self.conn.execute(f"INSERT OR IGNORE INTO trades ({','.join(fields)}) VALUES ({marks})", tuple(fields.values()))
        self.conn.commit()

    def update(self, trade_id: int, **fields: Any) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE trades SET {cols} WHERE id = ?", (*fields.values(), trade_id))
        self.conn.commit()

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return list(self.conn.execute(sql, params))

    def with_status(self, *statuses: str) -> list[sqlite3.Row]:
        return self.query(f"SELECT * FROM trades WHERE status IN ({','.join('?' * len(statuses))}) ORDER BY id", statuses)

    def close(self) -> None:
        self.conn.close()


class BotReader:
    """`mode=ro` : SQLite refuse toute écriture dans la base du bot par cette connexion."""

    def __init__(self, path: str | Path):
        self.conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
        self.conn.row_factory = sqlite3.Row

    def newest(self) -> int:
        """Numéro de la dernière alerte : assez léger pour être lu chaque seconde."""
        return self.conn.execute("SELECT MAX(id) FROM alerts WHERE kind = 'catalyst'").fetchone()[0] or 0

    def alerts_since(self, since: datetime, after: int = 0) -> list[sqlite3.Row]:
        """Alertes de nouvelles réellement envoyées (les essais `catalyst inject` sont exclus), à partir du numéro `after` exclu."""
        return list(self.conn.execute(
            "SELECT a.id, a.t_alert, a.score_id, s.tier, s.data AS score, c.data AS catalyst, c.event_type, sn.data AS snapshot, "
            "n.title, n.summary, n.body, n.source, n.url, n.t_published, n.t_seen "
            "FROM alerts a JOIN scores s ON s.id = a.score_id JOIN catalysts c ON c.id = s.catalyst_id "
            "JOIN snapshots sn ON sn.id = s.snapshot_id JOIN news n ON n.id = a.news_id "
            "WHERE a.kind = 'catalyst' AND a.delivered = 1 AND a.id > ? AND a.t_alert >= ? AND COALESCE(n.external_id, '') NOT LIKE 'inject:%' ORDER BY a.id",
            (after, iso(since)),
        ))  # fmt: skip

    def decision(self, score_id: int) -> sqlite3.Row | None:
        """Décision déjà prise par la voie rapide, avec le cours montré à l'IA."""
        return self.conn.execute("SELECT data, price, at FROM decisions WHERE score_id = ?", (score_id,)).fetchone()

    def outcome(self, score_id: int, horizon: str) -> float | None:
        """Variation du titre après l'alerte, déjà mesurée par le bot (`outcomes`)."""
        row = self.conn.execute(
            "SELECT ret_entry FROM outcomes WHERE score_id = ? AND horizon = ? AND status = 'DONE'", (score_id, horizon)
        ).fetchone()
        return row["ret_entry"] if row else None

    def close(self) -> None:
        self.conn.close()
