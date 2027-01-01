"""Journal SQLite : TOUT est enregistré (mode « shadow »), y compris ce qui n'est pas alerté.

C'est la matière première de la calibration : sans historique, impossible d'ajuster les seuils.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

from catalyst.models import Catalyst, MarketFeatures, NewsItem, ScoreResult
from catalyst.timeutil import iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS news (
    id            INTEGER PRIMARY KEY,
    source        TEXT NOT NULL,
    source_tier   TEXT,
    external_id   TEXT,
    url           TEXT,
    title         TEXT NOT NULL,
    summary       TEXT,
    body          TEXT,
    title_hash    TEXT NOT NULL,
    t_published   TEXT,
    t_seen        TEXT NOT NULL,
    status        TEXT NOT NULL,
    duplicate_of  INTEGER REFERENCES news(id),
    keyword_hits  TEXT,
    error         TEXT
);
CREATE INDEX IF NOT EXISTS idx_news_hash ON news(title_hash);
CREATE INDEX IF NOT EXISTS idx_news_seen ON news(t_seen);
CREATE INDEX IF NOT EXISTS idx_news_ext ON news(source, external_id);
CREATE INDEX IF NOT EXISTS idx_news_url ON news(url);

CREATE TABLE IF NOT EXISTS catalysts (
    id             INTEGER PRIMARY KEY,
    news_id        INTEGER NOT NULL REFERENCES news(id),
    symbol         TEXT,
    exchange       TEXT,
    event_type     TEXT,
    value_usd      REAL,
    firmness       TEXT,
    extractor      TEXT,
    rejected       INTEGER NOT NULL DEFAULT 0,
    reject_reason  TEXT,
    data           TEXT NOT NULL,
    raw            TEXT,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_catalysts_news ON catalysts(news_id);
CREATE INDEX IF NOT EXISTS idx_catalysts_symbol ON catalysts(symbol);

CREATE TABLE IF NOT EXISTS snapshots (
    id           INTEGER PRIMARY KEY,
    catalyst_id  INTEGER NOT NULL REFERENCES catalysts(id),
    symbol       TEXT NOT NULL,
    provider     TEXT,
    computed_at  TEXT NOT NULL,
    data         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scores (
    id           INTEGER PRIMARY KEY,
    catalyst_id  INTEGER NOT NULL REFERENCES catalysts(id),
    snapshot_id  INTEGER REFERENCES snapshots(id),
    tier         TEXT NOT NULL,
    materiality  REAL,
    total        REAL,
    priced_in    TEXT,
    origin       TEXT NOT NULL DEFAULT 'live',
    data         TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scores_tier ON scores(tier);
CREATE INDEX IF NOT EXISTS idx_scores_catalyst ON scores(catalyst_id);

CREATE TABLE IF NOT EXISTS alerts (
    id               INTEGER PRIMARY KEY,
    score_id         INTEGER REFERENCES scores(id),
    news_id          INTEGER REFERENCES news(id),
    kind             TEXT NOT NULL DEFAULT 'catalyst',
    tier             TEXT,
    channel          TEXT NOT NULL,
    t_alert          TEXT NOT NULL,
    latency_seconds  REAL,
    delivered        INTEGER NOT NULL DEFAULT 0,
    error            TEXT,
    payload          TEXT
);
CREATE INDEX IF NOT EXISTS idx_alerts_kind ON alerts(kind, t_alert);
CREATE INDEX IF NOT EXISTS idx_alerts_news ON alerts(news_id);

-- Chronomètre : heure de fin de chaque étape (voir outcomes/speed.py)
CREATE TABLE IF NOT EXISTS timings (
    news_id  INTEGER NOT NULL REFERENCES news(id),
    stage    TEXT NOT NULL,       -- NOTEE | VALIDEE | VALIDEE_RAPIDE | ALERTEE
    at       TEXT NOT NULL,
    PRIMARY KEY (news_id, stage)
);

-- Titres Benzinga reçus en direct : à part, car ce ne sont pas des annonces officielles
CREATE TABLE IF NOT EXISTS headlines (
    id          INTEGER NOT NULL,   -- numéro Benzinga
    symbol      TEXT NOT NULL,      -- une ligne par société citée
    title       TEXT NOT NULL,
    url         TEXT,
    created_at  TEXT NOT NULL,
    t_seen      TEXT NOT NULL,
    PRIMARY KEY (symbol, id)
);

-- Voie rapide : décision prise dans le même appel IA que la validation, reprise telle quelle par le trade démo
CREATE TABLE IF NOT EXISTS decisions (
    score_id  INTEGER PRIMARY KEY REFERENCES scores(id),
    data      TEXT NOT NULL,
    price     REAL,               -- cours montré à l'IA
    at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outcomes (
    id            INTEGER PRIMARY KEY,
    score_id      INTEGER NOT NULL REFERENCES scores(id),
    symbol        TEXT NOT NULL,
    horizon       TEXT NOT NULL,
    entry_time    TEXT NOT NULL,
    entry_price   REAL,
    ref_price     REAL,
    due_at        TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'PENDING',
    measured_at   TEXT,
    price         REAL,
    ret_entry     REAL,
    ret_ref       REAL,
    mfe           REAL,
    mae           REAL,
    note          TEXT,
    UNIQUE(score_id, horizon)
);
CREATE INDEX IF NOT EXISTS idx_outcomes_status ON outcomes(status, due_at);

CREATE TABLE IF NOT EXISTS halts (
    symbol      TEXT NOT NULL,
    market      TEXT NOT NULL,
    status      TEXT NOT NULL,
    at          TEXT NOT NULL,
    source      TEXT,
    reason      TEXT,
    PRIMARY KEY (symbol, market)
);

-- Scanner de marché : une ligne par titre et par jour (fortes hausses, avec ou sans nouvelle qui les explique)
CREATE TABLE IF NOT EXISTS movers (
    id            INTEGER PRIMARY KEY,
    day           TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    region        TEXT NOT NULL,
    name          TEXT,
    t_seen        TEXT NOT NULL,
    change_pct    REAL,
    price         REAL,
    dollar_volume REAL,
    rvol          REAL,
    market_cap    REAL,
    news_id       INTEGER REFERENCES news(id),
    explanation   TEXT,
    alerted       INTEGER NOT NULL DEFAULT 0,
    UNIQUE(day, symbol)
);

-- Événements à venir (voir events/radar.py) et messages déjà envoyés pour chacun
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY,
    symbol  TEXT NOT NULL,
    day     TEXT NOT NULL,
    kind    TEXT NOT NULL,
    by      INTEGER NOT NULL DEFAULT 0,
    title   TEXT NOT NULL,
    quote   TEXT,
    url     TEXT,
    source  TEXT,
    amount_usd REAL,
    published TEXT,             -- date du document source
    context TEXT,               -- passage autour de la phrase, lu par l'IA
    ai      TEXT,               -- avis de l'IA (JSON)
    level   TEXT,               -- NULL = pas encore jugé, MAJOR = alerte, MINOR = enregistré seulement
    t_seen  TEXT NOT NULL,
    UNIQUE(symbol, day, kind)
);
-- Validation de chaque information montrée (voir verify.py) ; item = news:ID ou event:ID
CREATE TABLE IF NOT EXISTS verifications (item TEXT PRIMARY KEY, data TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS event_docs (url TEXT PRIMARY KEY);  -- dépôts SEC déjà lus
CREATE TABLE IF NOT EXISTS event_notices (
    event_id  INTEGER NOT NULL REFERENCES events(id),
    stage     TEXT NOT NULL,
    channel   TEXT NOT NULL,
    at        TEXT NOT NULL,
    PRIMARY KEY (event_id, stage, channel)
);
"""


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")
            # Plus d'attente du disque à chaque écriture. Coupure de courant : les dernières secondes se perdent, la base reste saine.
            self.conn.execute("PRAGMA synchronous = NORMAL")
        self.conn.executescript(SCHEMA)
        known = {r["name"] for r in self.conn.execute("PRAGMA table_info(events)")}
        for column in ("context", "ai"):  # base créée par une version antérieure du radar
            if column not in known:
                self.conn.execute(f"ALTER TABLE events ADD COLUMN {column} TEXT")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------ utils
    def _insert(self, sql: str, params: Iterable[Any]) -> int:
        cur = self.conn.execute(sql, tuple(params))
        self.conn.commit()
        return int(cur.lastrowid)

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return list(self.conn.execute(sql, tuple(params)))

    # ------------------------------------------------------------------- news
    def news_seen(self, source: str, external_id: str | None, url: str | None) -> bool:
        if external_id:
            row = self.conn.execute(
                "SELECT 1 FROM news WHERE source = ? AND external_id = ? LIMIT 1", (source, external_id)
            ).fetchone()
            if row:
                return True
        if url:
            row = self.conn.execute("SELECT 1 FROM news WHERE source = ? AND url = ? LIMIT 1", (source, url)).fetchone()
            if row:
                return True
        return False

    def find_news_by_hash(self, title_hash: str, since: datetime) -> int | None:
        row = self.conn.execute(
            "SELECT id FROM news WHERE title_hash = ? AND t_seen >= ? AND status != 'DUPLICATE' "
            "ORDER BY id LIMIT 1",
            (title_hash, iso(since)),
        ).fetchone()
        return int(row["id"]) if row else None

    def find_news_by_url(self, url: str, since: datetime) -> int | None:
        row = self.conn.execute(
            "SELECT id FROM news WHERE url = ? AND t_seen >= ? AND status != 'DUPLICATE' ORDER BY id LIMIT 1",
            (url, iso(since)),
        ).fetchone()
        return int(row["id"]) if row else None

    def titles_after(self, news_id: int, since: datetime) -> list[tuple[int, str]]:
        rows = self.conn.execute(
            "SELECT id, title FROM news WHERE id > ? AND t_seen >= ? AND status != 'DUPLICATE' ORDER BY id", (news_id, iso(since))
        )
        return [(int(r["id"]), r["title"]) for r in rows]

    def first_news_id_since(self, since: datetime) -> int | None:
        row = self.conn.execute("SELECT id FROM news WHERE t_seen >= ? ORDER BY t_seen LIMIT 1", (iso(since),)).fetchone()
        return int(row["id"]) if row else None

    def insert_news(
        self,
        item: NewsItem,
        title_hash: str,
        status: str,
        keyword_hits: list[str] | None = None,
        duplicate_of: int | None = None,
    ) -> int:
        return self._insert(
            "INSERT INTO news (source, source_tier, external_id, url, title, summary, body, title_hash, "
            "t_published, t_seen, status, duplicate_of, keyword_hits) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                item.source,
                item.source_tier.value,
                item.external_id,
                item.url,
                item.title,
                item.summary,
                item.body,
                title_hash,
                iso(item.t_published),
                iso(item.t_seen),
                status,
                duplicate_of,
                json.dumps(keyword_hits or [], ensure_ascii=False),
            ),
        )

    def update_news(self, news_id: int, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE news SET {cols} WHERE id = ?", (*fields.values(), news_id))
        self.conn.commit()

    def get_news(self, news_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM news WHERE id = ?", (news_id,)).fetchone()

    def recent_news_for_symbol(self, yahoo_symbol: str, since: datetime) -> list[sqlite3.Row]:
        """Nouvelles déjà analysées (non doublons) d'un même émetteur depuis `since`."""
        return self.query(
            "SELECT DISTINCT n.id, n.title, n.source, n.t_published, n.t_seen FROM catalysts c JOIN news n ON n.id = c.news_id "
            "WHERE c.symbol = ? AND n.status != 'DUPLICATE' AND COALESCE(n.t_published, n.t_seen) >= ? ORDER BY n.id",
            (yahoo_symbol, iso(since)),
        )

    # -------------------------------------------------------------- catalysts
    def insert_catalyst(self, news_id: int, catalyst: Catalyst, raw: dict | None, created_at: datetime) -> int:
        listing = catalyst.listing
        return self._insert(
            "INSERT INTO catalysts (news_id, symbol, exchange, event_type, value_usd, firmness, extractor, "
            "rejected, reject_reason, data, raw, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                news_id,
                listing.yahoo_symbol if listing else None,
                listing.exchange if listing else None,
                catalyst.event_type.value,
                catalyst.value_usd,
                catalyst.firmness.value,
                catalyst.extractor,
                int(catalyst.rejected),
                catalyst.reject_reason,
                catalyst.model_dump_json(),
                json.dumps(raw, ensure_ascii=False, default=str) if raw else None,
                iso(created_at),
            ),
        )

    def update_catalyst(self, catalyst_id: int, catalyst: Catalyst) -> None:
        self.conn.execute(
            "UPDATE catalysts SET value_usd = ?, rejected = ?, reject_reason = ?, data = ? WHERE id = ?",
            (
                catalyst.value_usd,
                int(catalyst.rejected),
                catalyst.reject_reason,
                catalyst.model_dump_json(),
                catalyst_id,
            ),
        )
        self.conn.commit()

    def insert_snapshot(self, catalyst_id: int, features: MarketFeatures) -> int:
        return self._insert(
            "INSERT INTO snapshots (catalyst_id, symbol, provider, computed_at, data) VALUES (?,?,?,?,?)",
            (catalyst_id, features.symbol, features.provider, iso(features.computed_at), features.model_dump_json()),
        )

    def insert_score(
        self,
        catalyst_id: int,
        snapshot_id: int | None,
        score: ScoreResult,
        created_at: datetime,
        origin: str = "live",
    ) -> int:
        return self._insert(
            "INSERT INTO scores (catalyst_id, snapshot_id, tier, materiality, total, priced_in, origin, data, "
            "created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                catalyst_id,
                snapshot_id,
                score.tier.value,
                score.materiality,
                score.total,
                score.priced_in.value,
                origin,
                score.model_dump_json(),
                iso(created_at),
            ),
        )

    # ----------------------------------------------------------------- alerts
    def insert_alert(
        self,
        *,
        score_id: int | None,
        news_id: int | None,
        kind: str,
        tier: str | None,
        channel: str,
        t_alert: datetime,
        latency_seconds: float | None,
        delivered: bool,
        error: str | None,
        payload: dict | None,
    ) -> int:
        return self._insert(
            "INSERT INTO alerts (score_id, news_id, kind, tier, channel, t_alert, latency_seconds, delivered, "
            "error, payload) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                score_id,
                news_id,
                kind,
                tier,
                channel,
                iso(t_alert),
                latency_seconds,
                int(delivered),
                error,
                json.dumps(payload, ensure_ascii=False) if payload else None,
            ),
        )

    def mark_time(self, news_id: int | None, stage: str, at: datetime) -> None:
        """Première fois seulement : un suivi ne réécrit pas le chronomètre de l'alerte."""
        if news_id is not None:
            self._insert("INSERT OR IGNORE INTO timings (news_id, stage, at) VALUES (?,?,?)", (news_id, stage, iso(at)))

    def insert_headline(self, headline_id: int, symbols: list[str], title: str, url: str | None, created_at: str, t_seen: datetime) -> bool:
        """Faux si le titre est déjà connu (Benzinga renvoie un article à chaque modification : la première heure compte)."""
        cur = self.conn.executemany(
            "INSERT OR IGNORE INTO headlines (id, symbol, title, url, created_at, t_seen) VALUES (?,?,?,?,?,?)",
            [(headline_id, symbol.upper(), title, url, created_at, iso(t_seen)) for symbol in symbols],
        )
        self.conn.commit()
        return cur.rowcount > 0

    def save_decision(self, score_id: int, data: str, price: float | None, at: datetime) -> None:
        self._insert("INSERT OR REPLACE INTO decisions (score_id, data, price, at) VALUES (?,?,?,?)", (score_id, data, price, iso(at)))

    # --------------------------------------------------------------- outcomes
    def insert_outcome_targets(
        self,
        score_id: int,
        symbol: str,
        entry_time: datetime,
        entry_price: float | None,
        ref_price: float | None,
        targets: list[tuple[str, datetime]],
    ) -> None:
        self.conn.executemany(
            "INSERT OR IGNORE INTO outcomes (score_id, symbol, horizon, entry_time, entry_price, ref_price, due_at) "
            "VALUES (?,?,?,?,?,?,?)",
            [(score_id, symbol, h, iso(entry_time), entry_price, ref_price, iso(due)) for h, due in targets],
        )
        self.conn.commit()

    def pending_outcomes(self, now: datetime) -> list[sqlite3.Row]:
        return self.query(
            "SELECT * FROM outcomes WHERE status = 'PENDING' AND due_at <= ? ORDER BY symbol, due_at", (iso(now),)
        )

    def update_outcome(self, outcome_id: int, **fields: Any) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE outcomes SET {cols} WHERE id = ?", (*fields.values(), outcome_id))
        self.conn.commit()

    def save_verification(self, item: str, data: str, at: datetime) -> None:
        self.conn.execute("INSERT OR REPLACE INTO verifications (item, data, at) VALUES (?,?,?)", (item, data, iso(at)))
        self.conn.commit()

    # ------------------------------------------------------- événements à venir
    def insert_event(
        self, *, symbol: str, day: str, kind: str, by: bool, title: str, quote: str, url: str | None, source: str, level: str | None,
        amount_usd: float | None, t_seen: datetime, published: datetime | None = None,
        context: str | None = None,
    ) -> int:  # fmt: skip
        """1 si l'événement est nouveau, 0 si (titre, date, type) est déjà connu."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO events (symbol, day, kind, by, title, quote, url, source, level, amount_usd, t_seen, published, context) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (symbol, day, kind, int(by), title, quote, url, source, level, amount_usd, iso(t_seen), iso(published), context),
        )
        self.conn.commit()
        return cur.rowcount

    def upcoming_events(self, since: date, until: date | None = None) -> list[sqlite3.Row]:
        return self.query(
            "SELECT * FROM events WHERE day >= ? AND day <= ? ORDER BY day, symbol",
            (since.isoformat(), until.isoformat() if until else "9999"),
        )

    def supersede_events(self, symbol: str, kind: str, new_day: str, published: datetime) -> None:
        """Date reportée : les dates annoncées dans des documents plus anciens n'alertent plus."""
        self.conn.execute(
            "UPDATE events SET level = 'MINOR' WHERE symbol = ? AND kind = ? AND day != ? AND published < ?", (symbol, kind, new_day, iso(published))
        )
        self.conn.commit()

    def set_event_level(self, event_id: int, level: str, ai: str | None = None) -> None:
        self.conn.execute("UPDATE events SET level = ?, ai = COALESCE(?, ai) WHERE id = ?", (level, ai, event_id))
        self.conn.commit()

    def event_doc_read(self, url: str) -> bool:
        return bool(self.query("SELECT 1 FROM event_docs WHERE url = ?", (url,)))

    def mark_event_doc(self, url: str) -> None:
        self._insert("INSERT OR IGNORE INTO event_docs (url) VALUES (?)", (url,))

    def event_stages(self, event_id: int, channel: str) -> set[str]:
        return {r["stage"] for r in self.query("SELECT stage FROM event_notices WHERE event_id = ? AND channel = ?", (event_id, channel))}

    def mark_event_stage(self, event_id: int, stage: str, channel: str, at: datetime) -> None:
        self._insert("INSERT OR IGNORE INTO event_notices (event_id, stage, channel, at) VALUES (?,?,?,?)", (event_id, stage, channel, iso(at)))

    # ------------------------------------------------------------------ halts
    def mover_seen(self, day: str, symbol: str) -> bool:
        return self.conn.execute("SELECT 1 FROM movers WHERE day = ? AND symbol = ? LIMIT 1", (day, symbol)).fetchone() is not None

    def insert_mover(self, day: str, mover: Any, t_seen: datetime, news_id: int | None, explanation: str | None, alerted: bool) -> int:
        return self._insert(
            "INSERT OR IGNORE INTO movers (day, symbol, region, name, t_seen, change_pct, price, dollar_volume, rvol, "
            "market_cap, news_id, explanation, alerted) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (day, mover.symbol, mover.region, mover.name, iso(t_seen), mover.change_pct, mover.price, mover.dollar_volume,
             mover.rvol, mover.market_cap, news_id, explanation, int(alerted)),
        )  # fmt: skip

    def news_since(self, since: datetime) -> list[sqlite3.Row]:
        return self.query(
            "SELECT id, source, title, summary, body, status, keyword_hits, t_published, t_seen FROM news "
            "WHERE t_seen >= ? AND status != 'DUPLICATE' AND status != 'HALT_NOTICE' ORDER BY id",
            (iso(since),),
        )

    def catalyst_symbols_since(self, since: datetime) -> dict[int, str]:
        rows = self.query(
            "SELECT c.news_id, c.symbol FROM catalysts c JOIN news n ON n.id = c.news_id WHERE n.t_seen >= ? AND c.symbol IS NOT NULL",
            (iso(since),),
        )
        return {int(r["news_id"]): r["symbol"] for r in rows}

    def upsert_halt(
        self, symbol: str, market: str, status: str, at: datetime, source: str, reason: str | None = None
    ) -> None:
        self.conn.execute(
            "INSERT INTO halts (symbol, market, status, at, source, reason) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(symbol, market) DO UPDATE SET status = excluded.status, at = excluded.at, "
            "source = excluded.source, reason = excluded.reason",
            (symbol.upper(), market, status, iso(at), source, reason),
        )
        self.conn.commit()

    def get_halt(self, symbol: str, market: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM halts WHERE symbol = ? AND market = ?", (symbol.upper(), market)
        ).fetchone()

    # ---------------------------------------------------------- rapport/replay
    def scored_events(self, since: datetime | None = None, origin: str = "live") -> list[sqlite3.Row]:
        sql = (
            "SELECT s.id AS score_id, s.tier, s.materiality, s.total, s.priced_in, s.data AS score_data, "
            "s.created_at AS scored_at, s.snapshot_id, c.id AS catalyst_id, c.data AS catalyst_data, "
            "c.symbol, c.event_type, n.id AS news_id, n.source, n.title, n.url, n.t_published, n.t_seen, "
            "sn.data AS snapshot_data "
            "FROM scores s JOIN catalysts c ON c.id = s.catalyst_id JOIN news n ON n.id = c.news_id "
            "LEFT JOIN snapshots sn ON sn.id = s.snapshot_id WHERE s.origin = ?"
        )
        params: list[Any] = [origin]
        if since:
            sql += " AND s.created_at >= ?"
            params.append(iso(since))
        return self.query(sql + " ORDER BY s.id", params)

    def outcomes_for(self, score_ids: list[int]) -> dict[int, dict[str, sqlite3.Row]]:
        result: dict[int, dict[str, sqlite3.Row]] = {}
        if not score_ids:
            return result
        for chunk_start in range(0, len(score_ids), 500):
            chunk = score_ids[chunk_start : chunk_start + 500]
            marks = ",".join("?" * len(chunk))
            for row in self.query(f"SELECT * FROM outcomes WHERE score_id IN ({marks})", chunk):
                result.setdefault(int(row["score_id"]), {})[row["horizon"]] = row
        return result
