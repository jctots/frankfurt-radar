import difflib
import hashlib
import json
import logging
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from models import Alert

log = logging.getLogger(__name__)

DB_PATH = Path(os.getenv("DATA_DIR", ".")) / "radar.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS subscribers (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     INTEGER UNIQUE NOT NULL,
    preferences TEXT NOT NULL DEFAULT '{"rmv":true,"dwd":true,"polizei":true}',
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS processed_alerts (
    alert_id      TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    valid_until   TEXT,
    first_seen_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS alert_cache (
    alert_id       TEXT PRIMARY KEY,
    source         TEXT NOT NULL,
    title_en       TEXT NOT NULL,
    body_en        TEXT NOT NULL,
    url            TEXT,
    valid_until    TEXT,
    service        TEXT,
    lines          TEXT,
    published_at   TEXT,
    valid_from     TEXT,
    severity       INTEGER,
    lat            REAL,
    lon            REAL,
    location_label TEXT,
    image          TEXT,
    cached_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    removed_at     TEXT,
    stale          INTEGER NOT NULL DEFAULT 0,
    icon           TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_usage (
    month           TEXT NOT NULL,
    service         TEXT NOT NULL,
    calls           INTEGER NOT NULL DEFAULT 0,
    tokens_in       INTEGER NOT NULL DEFAULT 0,
    tokens_out      INTEGER NOT NULL DEFAULT 0,
    tokens_thinking INTEGER NOT NULL DEFAULT 0,
    characters      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (month, service)
);

CREATE TABLE IF NOT EXISTS sent_alerts (
    subscriber_id INTEGER NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
    alert_id      TEXT NOT NULL,
    sent_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (subscriber_id, alert_id)
);

CREATE TABLE IF NOT EXISTS quiet_buffer (
    subscriber_id INTEGER NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
    alert_id      TEXT NOT NULL,
    buffered_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (subscriber_id, alert_id)
);

CREATE TABLE IF NOT EXISTS pulse_history (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    generated_at   TEXT NOT NULL,
    title          TEXT NOT NULL DEFAULT '',
    summary        TEXT NOT NULL,
    travel_ok      INTEGER NOT NULL DEFAULT 1,
    categories     TEXT NOT NULL DEFAULT '{}',
    avoid          TEXT NOT NULL DEFAULT '[]',
    crowding       TEXT NOT NULL DEFAULT '[]',
    recommendation TEXT NOT NULL DEFAULT '',
    alert_count    INTEGER NOT NULL DEFAULT 0,
    references_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS pulse_daily_summary (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    date         TEXT NOT NULL UNIQUE,
    summary      TEXT NOT NULL,
    generated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS category_snapshots (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp                TEXT NOT NULL,
    category                 TEXT NOT NULL,
    ongoing_count            INTEGER NOT NULL DEFAULT 0,
    ongoing_score            REAL NOT NULL DEFAULT 0.0,
    projected_count          INTEGER NOT NULL DEFAULT 0,
    projected_score          REAL NOT NULL DEFAULT 0.0,
    upcoming_count           INTEGER NOT NULL DEFAULT 0,
    upcoming_score           REAL NOT NULL DEFAULT 0.0,
    upcoming_near_score      REAL NOT NULL DEFAULT 0.0,
    scheduled_upcoming_score REAL NOT NULL DEFAULT 0.0,
    weights_version          INTEGER NOT NULL DEFAULT 2,
    UNIQUE(timestamp, category)
);

CREATE TABLE IF NOT EXISTS translation_variants (
    alert_id   TEXT NOT NULL,
    text_hash  TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT '',
    title_en   TEXT NOT NULL,
    body_en    TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (alert_id, text_hash)
);

CREATE TABLE IF NOT EXISTS strike_duplicates (
    alert_id     TEXT PRIMARY KEY,
    duplicate_of TEXT NOT NULL,
    resolved_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS strike_rejected (
    alert_id    TEXT PRIMARY KEY,
    resolved_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS system_metrics_history (
    timestamp TEXT NOT NULL PRIMARY KEY,
    cpu_pct   REAL NOT NULL,
    ram_pct   REAL NOT NULL,
    load1     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS event_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    event_type TEXT NOT NULL,
    source     TEXT NOT NULL,
    detail     TEXT NOT NULL DEFAULT ''
);
"""


@contextmanager
def _conn():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with _conn() as conn:
        conn.executescript(_SCHEMA)
        try:
            conn.execute("ALTER TABLE alert_cache ADD COLUMN valid_from TEXT")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE alert_cache ADD COLUMN image TEXT")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE alert_cache ADD COLUMN removed_at TEXT")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE alert_cache ADD COLUMN stale INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE alert_cache ADD COLUMN icon TEXT")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE alert_cache ADD COLUMN geometry TEXT")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE subscribers ADD COLUMN conversation_state TEXT")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE subscribers ADD COLUMN last_briefing_at TEXT")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE subscribers ADD COLUMN last_pulse_at TEXT")
        except Exception:
            pass
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS pulse_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                generated_at TEXT NOT NULL,
                summary TEXT NOT NULL,
                travel_ok INTEGER NOT NULL DEFAULT 1,
                categories TEXT NOT NULL DEFAULT '{}',
                avoid TEXT NOT NULL DEFAULT '[]',
                crowding TEXT NOT NULL DEFAULT '[]',
                recommendation TEXT NOT NULL DEFAULT '',
                alert_count INTEGER NOT NULL DEFAULT 0
            )""")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE pulse_history ADD COLUMN title TEXT NOT NULL DEFAULT ''")
        except Exception:
            pass
        for col in ("avoid", "crowding", "references_json"):
            try:
                conn.execute(f"ALTER TABLE pulse_history ADD COLUMN {col} TEXT NOT NULL DEFAULT '[]'")
            except Exception:
                pass
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS pulse_daily_summary (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL UNIQUE,
                summary TEXT NOT NULL,
                generated_at TEXT NOT NULL
            )""")
        except Exception:
            pass
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS category_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                category TEXT NOT NULL,
                ongoing_count INTEGER NOT NULL DEFAULT 0,
                ongoing_score REAL NOT NULL DEFAULT 0.0,
                projected_count INTEGER NOT NULL DEFAULT 0,
                projected_score REAL NOT NULL DEFAULT 0.0,
                upcoming_count INTEGER NOT NULL DEFAULT 0,
                upcoming_score REAL NOT NULL DEFAULT 0.0,
                upcoming_near_score REAL NOT NULL DEFAULT 0.0,
                UNIQUE(timestamp, category)
            )""")
        except Exception:
            pass
        # v0.9.15: rename upcoming_* → projected_* (SQLite can't rename columns)
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(category_snapshots)")]
            if "upcoming_count" in cols and "projected_count" not in cols:
                conn.execute("DROP TABLE category_snapshots")
                conn.execute("""CREATE TABLE category_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    category TEXT NOT NULL,
                    ongoing_count INTEGER NOT NULL DEFAULT 0,
                    ongoing_score REAL NOT NULL DEFAULT 0.0,
                    projected_count INTEGER NOT NULL DEFAULT 0,
                    projected_score REAL NOT NULL DEFAULT 0.0,
                    upcoming_count INTEGER NOT NULL DEFAULT 0,
                    upcoming_score REAL NOT NULL DEFAULT 0.0,
                    upcoming_near_score REAL NOT NULL DEFAULT 0.0,
                    UNIQUE(timestamp, category)
                )""")
        except Exception:
            pass
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS api_usage (
                month TEXT NOT NULL, service TEXT NOT NULL,
                calls INTEGER NOT NULL DEFAULT 0, tokens_in INTEGER NOT NULL DEFAULT 0,
                tokens_out INTEGER NOT NULL DEFAULT 0, characters INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (month, service))""")
        except Exception:
            pass
        # v0.9.16: add upcoming columns for horizon momentum
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(category_snapshots)")]
            if "upcoming_score" not in cols:
                conn.execute("ALTER TABLE category_snapshots ADD COLUMN upcoming_count INTEGER NOT NULL DEFAULT 0")
                conn.execute("ALTER TABLE category_snapshots ADD COLUMN upcoming_score REAL NOT NULL DEFAULT 0.0")
                conn.execute("ALTER TABLE category_snapshots ADD COLUMN upcoming_near_score REAL NOT NULL DEFAULT 0.0")
        except Exception:
            pass
        # v0.12: scheduled upcoming (pure future starts) + weights versioning.
        # Existing rows are grandfathered as the current version via the column
        # default; when weights change again, bump WEIGHTS_VERSION in
        # pulse_categories.py and old-scale rows drop out of baselines.
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(category_snapshots)")]
            if "scheduled_upcoming_score" not in cols:
                conn.execute("ALTER TABLE category_snapshots ADD COLUMN scheduled_upcoming_score REAL NOT NULL DEFAULT 0.0")
            if "weights_version" not in cols:
                conn.execute("ALTER TABLE category_snapshots ADD COLUMN weights_version INTEGER NOT NULL DEFAULT 2")
        except Exception:
            pass
        for col in ("title_de", "body_de"):
            try:
                conn.execute(f"ALTER TABLE alert_cache ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
            except Exception:
                pass
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS api_usage_hourly (
                hour             TEXT NOT NULL,
                service          TEXT NOT NULL,
                calls            INTEGER NOT NULL DEFAULT 0,
                tokens_in        INTEGER NOT NULL DEFAULT 0,
                tokens_out       INTEGER NOT NULL DEFAULT 0,
                tokens_thinking  INTEGER NOT NULL DEFAULT 0,
                characters       INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (hour, service))""")
        except Exception:
            pass
        for tbl in ("api_usage", "api_usage_hourly"):
            try:
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN tokens_thinking INTEGER NOT NULL DEFAULT 0")
            except Exception:
                pass
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS status_overrides (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                pulse_ts         TEXT NOT NULL,
                category         TEXT NOT NULL,
                computed_status  TEXT NOT NULL,
                override_status  TEXT NOT NULL,
                reason           TEXT NOT NULL,
                created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            )""")
        except Exception:
            pass
        # source column lets a repeat translation be reused across alert_ids (e.g. DWD
        # reissues a new CAP id for the same warning every ~10-30 min) — scoped by
        # source to avoid coincidental cross-source hash matches.
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(translation_variants)")]
            if "source" not in cols:
                conn.execute("ALTER TABLE translation_variants ADD COLUMN source TEXT NOT NULL DEFAULT ''")
        except Exception:
            pass
    log.info("DB ready: %s", DB_PATH)


# ── processed_alerts (replaces seen.json) ────────────────────────────────────

def get_unseen_alerts(alerts: list) -> list:
    if not alerts:
        return []
    ids = [a.id for a in alerts]
    ph = ",".join("?" * len(ids))
    with _conn() as conn:
        seen = {r[0] for r in conn.execute(
            f"SELECT alert_id FROM processed_alerts WHERE alert_id IN ({ph})", ids
        )}
    return [a for a in alerts if a.id not in seen]


def mark_seen(alert: "Alert") -> None:
    with _conn() as conn:
        conn.execute(
            """INSERT INTO processed_alerts (alert_id, source, valid_until) VALUES (?, ?, ?)
               ON CONFLICT(alert_id) DO UPDATE SET valid_until = excluded.valid_until""",
            (alert.id, alert.source, alert.valid_until),
        )


def mark_seen_batch(alerts: list) -> None:
    if not alerts:
        return
    with _conn() as conn:
        conn.executemany(
            """INSERT INTO processed_alerts (alert_id, source, valid_until) VALUES (?, ?, ?)
               ON CONFLICT(alert_id) DO UPDATE SET valid_until = excluded.valid_until""",
            [(a.id, a.source, a.valid_until) for a in alerts],
        )


def expire_processed_alerts() -> None:
    now = datetime.now(timezone.utc)
    exp = (now - timedelta(hours=1)).isoformat()
    ttl = (now - timedelta(days=7)).isoformat()
    pulse_cutoff = (now - timedelta(days=30)).isoformat()
    with _conn() as conn:
        cur = conn.execute(
            """DELETE FROM processed_alerts WHERE
               (valid_until IS NOT NULL AND valid_until < ?)
               OR (valid_until IS NULL AND first_seen_at < ?)""",
            (exp, ttl),
        )
        if cur.rowcount:
            log.info("Expired %d processed_alerts entries", cur.rowcount)
        pulse_cur = conn.execute(
            "DELETE FROM pulse_history WHERE generated_at < ?", (pulse_cutoff,)
        )
        if pulse_cur.rowcount:
            log.info("Expired %d pulse_history entries", pulse_cur.rowcount)
        daily_cutoff = (now - timedelta(days=90)).strftime("%Y-%m-%d")
        daily_cur = conn.execute(
            "DELETE FROM pulse_daily_summary WHERE date < ?", (daily_cutoff,)
        )
        if daily_cur.rowcount:
            log.info("Expired %d pulse_daily_summary entries", daily_cur.rowcount)


# ── status_overrides ─────────────────────────────────────────────────────────

def add_status_override(pulse_ts: str, category: str, computed_status: str, override_status: str, reason: str) -> dict:
    with _conn() as conn:
        conn.execute(
            """INSERT INTO status_overrides (pulse_ts, category, computed_status, override_status, reason)
               VALUES (?, ?, ?, ?, ?)""",
            (pulse_ts, category, computed_status, override_status, reason),
        )
    return get_status_overrides()


def get_status_overrides(limit: int = 50) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            """SELECT id, pulse_ts, category, computed_status, override_status, reason, created_at
               FROM status_overrides ORDER BY created_at DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def delete_status_override(override_id: int) -> None:
    with _conn() as conn:
        conn.execute("DELETE FROM status_overrides WHERE id = ?", (override_id,))


# ── cost_debug ────────────────────────────────────────────────────────────────

_COST_DEBUG_DIR = Path(os.getenv("DATA_DIR", ".")) / "cost_debug"
_COST_DEBUG_RETENTION_DAYS = 30


def write_cost_debug(config: dict) -> None:
    """Append a cost snapshot for the last fully completed hour to its daily JSONL file.

    Snapshots the *previous* hour (not the current, still-in-progress one) so the
    "hourly" figures reflect that hour's full totals rather than whatever had
    accumulated at the moment this happened to first run after the hour rolled over.
    Skips if that hour is already logged.
    """
    now = datetime.now(timezone.utc)
    target = now - timedelta(hours=1)
    hour = target.strftime("%Y-%m-%dT%H")
    today = target.strftime("%Y-%m-%d")
    month = target.strftime("%Y-%m")

    try:
        _COST_DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        path = _COST_DEBUG_DIR / f"{today}.jsonl"

        if path.exists():
            content = path.read_text(encoding="utf-8")
            if f'"hour": "{hour}"' in content:
                return

        hourly = get_hourly_usage(hour)
        daily = get_daily_usage(today)
        total_eur, monthly = get_monthly_cost(month, config)

        entry = {
            "hour": hour,
            "hourly": hourly,
            "daily_cumulative": daily,
            "monthly_cumulative": {
                "total_eur": round(total_eur, 4),
                "services": {s: {"calls": d["calls"], "cost_eur": round(d["cost"], 4)} for s, d in monthly.items()},
            },
        }
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

        cutoff = (now - timedelta(days=_COST_DEBUG_RETENTION_DAYS)).strftime("%Y-%m-%d")
        for old in _COST_DEBUG_DIR.glob("*.jsonl"):
            if old.stem < cutoff:
                old.unlink(missing_ok=True)
    except OSError as e:
        log.warning("Cost debug log write failed: %s", e)


# ── alert_cache (replaces status.json) ───────────────────────────────────────

_TRANSLATE_DEBUG_DIR = Path(os.getenv("DATA_DIR", ".")) / "translate_debug"
_TRANSLATE_DEBUG_RETENTION_DAYS = 7


def _text_hash(title: str, body: str) -> str:
    return hashlib.md5((title + "\0" + body).encode()).hexdigest()


_STAND_RE = re.compile(r'\(Stand[:\s]+[\d.,:\s]+Uhr\)', re.IGNORECASE)


def _meaningful_text_changed(
    new_title: str, new_body: str, cached_title: str, cached_body: str, min_change_ratio: float = 0.10,
) -> bool:
    """Return True only if substantive content changed, ignoring RMV Stand: timestamp in title.

    Body changes below `min_change_ratio` (a difflib similarity ratio, pure CPU — no LLM
    call) are treated as noise, not worth paying for a retranslation.
    """
    title_changed = _STAND_RE.sub('', new_title).strip() != _STAND_RE.sub('', cached_title).strip()
    if new_body == cached_body:
        body_changed = False
    else:
        ratio = difflib.SequenceMatcher(None, cached_body, new_body).ratio()
        body_changed = (1 - ratio) >= min_change_ratio
    return title_changed or body_changed


def _get_cached_variant(conn, alert_id: str, th: str) -> Optional[tuple[str, str]]:
    row = conn.execute(
        "SELECT title_en, body_en FROM translation_variants WHERE alert_id = ? AND text_hash = ?",
        (alert_id, th),
    ).fetchone()
    return (row["title_en"], row["body_en"]) if row else None


def _get_cached_variant_by_hash(conn, source: str, th: str) -> Optional[tuple[str, str]]:
    """Look up a cached translation by content hash alone, ignoring alert_id.

    Catches sources that reissue the same warning text under a brand-new
    alert_id (e.g. DWD/BrightSky mints a new CAP id every reissue even when
    the description is unchanged) — those never reach _get_cached_variant
    since that alert_id has never been seen before.
    """
    row = conn.execute(
        """SELECT title_en, body_en FROM translation_variants
           WHERE source = ? AND text_hash = ? ORDER BY created_at DESC LIMIT 1""",
        (source, th),
    ).fetchone()
    return (row["title_en"], row["body_en"]) if row else None


def _store_variant(conn, alert_id: str, th: str, title_en: str, body_en: str, source: str = "") -> None:
    conn.execute(
        """INSERT OR IGNORE INTO translation_variants (alert_id, text_hash, source, title_en, body_en)
           VALUES (?, ?, ?, ?, ?)""",
        (alert_id, th, source, title_en, body_en),
    )


def _write_translate_debug(debug_data: dict) -> None:
    try:
        _TRANSLATE_DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        path = _TRANSLATE_DEBUG_DIR / f"{today}.jsonl"
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(debug_data, ensure_ascii=False) + "\n")

        cutoff = (datetime.now(timezone.utc) - timedelta(days=_TRANSLATE_DEBUG_RETENTION_DAYS)).strftime("%Y-%m-%d")
        for old in _TRANSLATE_DEBUG_DIR.glob("*.jsonl"):
            if old.stem < cutoff:
                old.unlink(missing_ok=True)
        for old in _TRANSLATE_DEBUG_DIR.glob("*.json"):
            old.unlink(missing_ok=True)
    except OSError as e:
        log.warning("Translate debug log write failed: %s", e)


def sync_alert_cache(alerts: list, config: dict, *, failed_sources: set[str] | None = None,
                     skipped_id_prefixes: tuple[str, ...] = ()) -> None:
    """Translate new alerts and sync the cache to match the current fetch result."""
    from translation import translate_alert, reset_cycle_characters, get_cycle_characters
    reset_cycle_characters()

    retention_days = config.get('cleared_retention_days', 1)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    min_change_ratio = config.get('translator', {}).get('translation_min_change_ratio', 0.10)
    _debug_entries = []

    if not alerts:
        with _conn() as conn:
            conn.execute(
                "UPDATE alert_cache SET removed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE removed_at IS NULL"
            )
            expired = [r[0] for r in conn.execute(
                "SELECT alert_id FROM alert_cache WHERE removed_at IS NOT NULL AND removed_at < ?", (cutoff,)
            ).fetchall()]
            if expired:
                eph = ",".join("?" * len(expired))
                conn.execute(f"DELETE FROM translation_variants WHERE alert_id IN ({eph})", expired)
            conn.execute(
                "DELETE FROM alert_cache WHERE removed_at IS NOT NULL AND removed_at < ?", (cutoff,)
            )
        return

    current_ids = [a.id for a in alerts]
    ph = ",".join("?" * len(current_ids))

    # Determine which alerts already have a cached translation (active only)
    with _conn() as conn:
        cached = {r["alert_id"]: dict(r) for r in conn.execute(
            f"SELECT alert_id, image, stale, valid_until, valid_from, published_at, title_de, body_de, lat, lon, location_label, geometry FROM alert_cache WHERE alert_id IN ({ph}) AND removed_at IS NULL", current_ids
        )}

    # Translate outside the connection — avoids holding a write lock during HTTP calls
    to_insert = []
    to_update_image = []
    to_update_stale = []
    to_update_content = []
    to_update_geometry = []
    to_update_meta = []
    variant_writes = []
    for alert in alerts:
        stale_int = 1 if alert.stale else 0
        if alert.id not in cached:
            th = _text_hash(alert.title or "", alert.body or "")
            with _conn() as vconn:
                cached_variant = _get_cached_variant_by_hash(vconn, alert.source, th)
            if cached_variant:
                # Same source has translated this exact text before, under a different
                # alert_id — e.g. DWD mints a new CAP id on every reissue even when the
                # warning description is unchanged. Reuse instead of paying to retranslate.
                en_title, en_body = cached_variant
                log.info("alert_cache: cross-id variant cache hit for %s", alert.id)
                _debug_entries.append({
                    "alert_id": alert.id, "source": alert.source, "action": "variant_hit",
                    "reason": "duplicate_content_new_id",
                    "title": (alert.title or "")[:80],
                })
            else:
                en_title, en_body = translate_alert(alert, config)
                _debug_entries.append({
                    "alert_id": alert.id, "source": alert.source, "action": "new",
                    "title": (alert.title or "")[:80],
                })
            variant_writes.append((alert.id, th, en_title, en_body, alert.source))
            to_insert.append((
                alert.id, alert.source, en_title, en_body, alert.url,
                alert.valid_until, alert.service,
                json.dumps(alert.lines) if alert.lines else None,
                alert.published_at, alert.valid_from, alert.severity,
                alert.lat, alert.lon, alert.location_label, alert.image, stale_int,
                alert.icon, alert.title or "", alert.body or "",
                json.dumps(alert.geometry) if alert.geometry else None,
            ))
        else:
            c = cached[alert.id]
            geometry_json = json.dumps(alert.geometry) if alert.geometry else None
            if c["geometry"] != geometry_json:
                to_update_geometry.append((geometry_json, alert.id))
            text_changed = _meaningful_text_changed(
                alert.title or "", alert.body or "",
                c["title_de"] or "", c["body_de"] or "",
                min_change_ratio,
            )
            meta_changed = (c["valid_until"] != alert.valid_until
                            or c["valid_from"] != alert.valid_from
                            or (alert.published_at is not None
                                and c["published_at"] != alert.published_at)
                            or c["lat"] != alert.lat
                            or c["lon"] != alert.lon
                            or c["location_label"] != alert.location_label)

            if text_changed:
                th = _text_hash(alert.title or "", alert.body or "")
                with _conn() as vconn:
                    cached_variant = _get_cached_variant(vconn, alert.id, th)
                if cached_variant:
                    en_title, en_body = cached_variant
                    log.info("alert_cache: variant cache hit for %s", alert.id)
                    _debug_entries.append({
                        "alert_id": alert.id, "source": alert.source, "action": "variant_hit",
                        "reason": "text_changed",
                        "cached_title_de": (c["title_de"] or "")[:100],
                        "new_title_de": (alert.title or "")[:100],
                    })
                else:
                    en_title, en_body = translate_alert(alert, config)
                    variant_writes.append((alert.id, th, en_title, en_body, alert.source))
                    log.info("alert_cache: updated %s (text changed)", alert.id)
                    _debug_entries.append({
                        "alert_id": alert.id, "source": alert.source, "action": "retranslate",
                        "reason": "text_changed",
                        "cached_title_de": (c["title_de"] or "")[:100],
                        "new_title_de": (alert.title or "")[:100],
                        "cached_body_de": (c["body_de"] or "")[:200],
                        "new_body_de": (alert.body or "")[:200],
                    })
                effective_published = alert.published_at if alert.published_at is not None else c["published_at"]
                to_update_content.append((
                    en_title, en_body, alert.title or "", alert.body or "",
                    alert.url, alert.valid_until, alert.valid_from,
                    effective_published, alert.lat, alert.lon, alert.location_label,
                    alert.image, stale_int, alert.icon,
                    alert.id,
                ))
            elif meta_changed:
                effective_published = alert.published_at if alert.published_at is not None else c["published_at"]
                to_update_meta.append((
                    alert.url, alert.valid_until, alert.valid_from,
                    effective_published, alert.lat, alert.lon, alert.location_label,
                    alert.image, stale_int, alert.icon,
                    alert.id,
                ))
                log.info("alert_cache: updated %s (metadata changed, no re-translation)", alert.id)
                _debug_entries.append({
                    "alert_id": alert.id, "source": alert.source, "action": "meta_only",
                    "title": (alert.title or "")[:80],
                })
            else:
                if c["image"] != alert.image:
                    to_update_image.append((alert.image, alert.id))
                if c["stale"] != stale_int:
                    to_update_stale.append((stale_int, alert.id))

    # Batch write: insert new + refresh changed content/meta/images/stale + remove gone alerts
    with _conn() as conn:
        if to_insert:
            conn.executemany(
                """INSERT OR REPLACE INTO alert_cache
                   (alert_id, source, title_en, body_en, url, valid_until, service,
                    lines, published_at, valid_from, severity, lat, lon, location_label, image, stale, icon,
                    cached_at, title_de, body_de, geometry)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?,
                           COALESCE(?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                           ?, ?, ?, ?, ?, ?, ?, ?,
                           strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), ?, ?, ?)""",
                to_insert,
            )
        if to_update_geometry:
            conn.executemany(
                "UPDATE alert_cache SET geometry = ? WHERE alert_id = ?",
                to_update_geometry,
            )
        if to_update_image:
            conn.executemany(
                "UPDATE alert_cache SET image = ? WHERE alert_id = ?",
                to_update_image,
            )
        if to_update_content:
            conn.executemany(
                """UPDATE alert_cache SET title_en = ?, body_en = ?, title_de = ?, body_de = ?,
                   url = ?, valid_until = ?, valid_from = ?, published_at = ?,
                   lat = ?, lon = ?, location_label = ?,
                   image = ?, stale = ?, icon = ?,
                   cached_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                   WHERE alert_id = ?""",
                to_update_content,
            )
            updated_ids = [row[-1] for row in to_update_content]
            uph = ",".join("?" * len(updated_ids))
            conn.execute(
                f"DELETE FROM sent_alerts WHERE alert_id IN ({uph})",
                updated_ids,
            )
        if to_update_meta:
            conn.executemany(
                """UPDATE alert_cache SET url = ?, valid_until = ?, valid_from = ?,
                   published_at = ?, lat = ?, lon = ?, location_label = ?,
                   image = ?, stale = ?, icon = ?,
                   cached_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                   WHERE alert_id = ?""",
                to_update_meta,
            )
            meta_ids = [row[-1] for row in to_update_meta]
            mph = ",".join("?" * len(meta_ids))
            conn.execute(
                f"DELETE FROM sent_alerts WHERE alert_id IN ({mph})",
                meta_ids,
            )
        if to_update_stale:
            conn.executemany(
                "UPDATE alert_cache SET stale = ? WHERE alert_id = ?",
                to_update_stale,
            )
        # Mark stale active alerts as removed (keep for rest of day)
        # Skip sources whose poller failed — avoids mass-removing alerts
        # that are still active but whose fetch timed out. Likewise skip
        # alerts from throttled pollers that did not run this cycle (e.g.
        # OpenLigaDB, once a day) — they expire via clear_expired_alerts().
        where = f"alert_id NOT IN ({ph}) AND removed_at IS NULL"
        params = list(current_ids)
        if failed_sources:
            where += f" AND source NOT IN ({','.join('?' * len(failed_sources))})"
            params += list(failed_sources)
        for prefix in skipped_id_prefixes:
            where += " AND alert_id NOT LIKE ?"
            params.append(prefix + "%")
        conn.execute(
            f"UPDATE alert_cache SET removed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE {where}",
            params
        )
        # Delete removed alerts older than cleared_retention_days
        expired = [r[0] for r in conn.execute(
            "SELECT alert_id FROM alert_cache WHERE removed_at IS NOT NULL AND removed_at < ?", (cutoff,)
        ).fetchall()]
        if expired:
            eph = ",".join("?" * len(expired))
            conn.execute(f"DELETE FROM translation_variants WHERE alert_id IN ({eph})", expired)
        conn.execute(
            "DELETE FROM alert_cache WHERE removed_at IS NOT NULL AND removed_at < ?", (cutoff,)
        )
        if variant_writes:
            for aid, th, t_en, b_en, src in variant_writes:
                _store_variant(conn, aid, th, t_en, b_en, src)

    if failed_sources:
        log.warning("alert_cache: skipped removal for failed sources: %s", ", ".join(sorted(failed_sources)))
    log.info("alert_cache: %d total (%d cached, %d translated, %d meta-only, %d updated, %d image updated, %d stale updated)",
             len(alerts), len(cached), len(to_insert), len(to_update_meta), len(to_update_content), len(to_update_image), len(to_update_stale))

    variant_hits = sum(1 for e in _debug_entries if e.get("action") == "variant_hit")
    total_characters = get_cycle_characters()
    if _debug_entries:
        _write_translate_debug({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "total_alerts": len(alerts),
            "cached": len(cached),
            "new_translated": len(to_insert),
            "retranslated": len(to_update_content) - variant_hits,
            "variant_hits": variant_hits,
            "meta_only": len(to_update_meta),
            "skipped": len(cached) - len(to_update_content) - len(to_update_meta) - len(to_update_image) - len(to_update_stale),
            "characters": total_characters,
            "entries": _debug_entries,
        })


def get_status_json() -> dict:
    """Return {updated_at, alerts, removed_alerts, source_health}."""
    with _conn() as conn:
        active_rows = conn.execute(
            "SELECT * FROM alert_cache WHERE removed_at IS NULL ORDER BY cached_at DESC"
        ).fetchall()
        removed_rows = conn.execute(
            "SELECT * FROM alert_cache WHERE removed_at IS NOT NULL ORDER BY published_at DESC"
        ).fetchall()
    updated_at = get_meta("last_polled_at")

    def _to_dict(r, include_removed_at=False):
        d = {
            "id":             r["alert_id"],
            "source":         r["source"],
            "title":          r["title_en"],
            "body":           r["body_en"],
            "url":            r["url"],
            "valid_until":    r["valid_until"],
            "service":        r["service"],
            "lines":          json.loads(r["lines"]) if r["lines"] else [],
            "published_at":   r["published_at"],
            "valid_from":     r["valid_from"],
            "severity":       r["severity"],
            "lat":            r["lat"],
            "lon":            r["lon"],
            "location_label": r["location_label"],
            "image":          r["image"],
            "stale":          bool(r["stale"]),
            "icon":           r["icon"],
            "has_geometry":   bool(r["geometry"]),   # shape itself is fetched on click: get_alert_geometry()
        }
        if include_removed_at:
            d["removed_at"] = r["removed_at"]
        return d

    alerts = [_to_dict(dict(r)) for r in active_rows]
    removed_alerts = [_to_dict(dict(r), include_removed_at=True) for r in removed_rows]

    source_health_raw = get_meta("source_health")
    source_health = json.loads(source_health_raw) if source_health_raw else {}

    return {"updated_at": updated_at, "alerts": alerts, "removed_alerts": removed_alerts, "source_health": source_health, "pulse": get_latest_pulse()}


# ── Cold-start published_at patch ────────────────────────────────────────────

def patch_published_at() -> None:
    """Correct published_at after a cold start.

    During warm operation the poller sets published_at = now() so the Most Recent
    feed is ordered by when we first saw each alert.  On cold start all alerts in
    the first poll get now(), which loses the real event ordering.  This function
    back-fills a better value for autobahn/baustellen (where valid_from is the
    actual event start) and fixes any NULL rows from sources that never supply one.

    Rules (applied to autobahn, baustellen, dwd, and NULL rows):
    - valid_from in the past  → use valid_from
    - valid_from in the future or absent → use today at 00:00 Frankfurt time
    """
    tz = ZoneInfo("Europe/Berlin")
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    frankfurt_today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    start_of_today = frankfurt_today.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    with _conn() as conn:
        rows = conn.execute(
            """SELECT alert_id, valid_from FROM alert_cache
               WHERE published_at IS NULL
                  OR (source IN ('autobahn', 'baustellen', 'dwd') AND valid_from IS NOT NULL)"""
        ).fetchall()
        for row in rows:
            if row["valid_from"] and row["valid_from"] < now_iso:
                pub = row["valid_from"]
            else:
                pub = start_of_today
            conn.execute(
                "UPDATE alert_cache SET published_at = ? WHERE alert_id = ?",
                (pub, row["alert_id"]),
            )
    if rows:
        log.info("patch_published_at: fixed %d rows", len(rows))


# ── meta ─────────────────────────────────────────────────────────────────────

def set_meta(key: str, value: str) -> None:
    with _conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value)
        )


def get_meta(key: str) -> Optional[str]:
    with _conn() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


# ── subscribers ───────────────────────────────────────────────────────────────

def add_subscriber(chat_id: int, preferences: Optional[dict] = None) -> bool:
    """Returns True if newly added, False if already exists."""
    from notifier.preferences import default_preferences
    prefs = json.dumps(preferences or default_preferences())
    with _conn() as conn:
        try:
            conn.execute(
                "INSERT INTO subscribers (chat_id, preferences) VALUES (?, ?)",
                (chat_id, prefs),
            )
            return True
        except sqlite3.IntegrityError:
            return False


def remove_subscriber(chat_id: int) -> bool:
    """Hard delete for GDPR /deletedata. Returns True if a row was removed."""
    with _conn() as conn:
        cur = conn.execute("DELETE FROM subscribers WHERE chat_id = ?", (chat_id,))
        return cur.rowcount > 0


def get_active_subscribers() -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT id, chat_id, preferences, last_briefing_at, last_pulse_at FROM subscribers WHERE active = 1"
        ).fetchall()
    result = []
    for row in rows:
        r = dict(row)
        r["preferences"] = json.loads(r["preferences"])
        result.append(r)
    return result


def update_last_briefing(subscriber_id: int) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE subscribers SET last_briefing_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
            (subscriber_id,),
        )


def update_last_pulse(subscriber_id: int) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE subscribers SET last_pulse_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
            (subscriber_id,),
        )


def clear_expired_alerts() -> None:
    """Mark any alert with valid_until in the past as removed."""
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as conn:
        cur = conn.execute(
            """UPDATE alert_cache SET removed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
               WHERE removed_at IS NULL
                 AND valid_until IS NOT NULL AND valid_until < ?""",
            (now,),
        )
        if cur.rowcount:
            log.info("Cleared %d expired alerts", cur.rowcount)

        # Drop duplicate markers whose target row has been purged from
        # alert_cache entirely. Deliberately NOT filtered on removed_at:
        # get_active_strikes() (what StrikePoller checks a marker's target
        # against) doesn't filter removed_at either, so a target that's
        # merely soft-removed (e.g. orphaned by an alert_id scheme change,
        # not actually expired) must still count as valid here too — using
        # a stricter definition in this cleanup than in the check that
        # trusts the marker caused every marker to be deleted the moment
        # it was created (2026-07-03: strike_duplicates rows for a target
        # with removed_at set were purged within the same poll cycle they
        # were written, so the extraction/dedup cost never actually stopped).
        cur = conn.execute(
            """DELETE FROM strike_duplicates
               WHERE duplicate_of NOT IN (
                   SELECT alert_id FROM alert_cache
               )"""
        )
        if cur.rowcount:
            log.info("Cleared %d stale strike duplicate markers", cur.rowcount)


def get_strike_duplicate(alert_id: str) -> dict | None:
    """Return the persisted duplicate verdict for alert_id, if any.

    Callers must still confirm `duplicate_of` is currently an active cached
    strike before skipping — this table isn't cleared until the next
    clear_expired_alerts() run, so a marker can briefly outlive its target.
    """
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM strike_duplicates WHERE alert_id = ?", (alert_id,)
        ).fetchone()
    return dict(row) if row else None


def mark_strike_duplicate(alert_id: str, duplicate_of: str) -> None:
    """Persist that alert_id is a confirmed duplicate of duplicate_of.

    Lets StrikePoller skip re-extracting and re-asking the dedup LLM for the
    same feed entry every poll once the verdict is known (July 3 cost leak:
    a strike article judged a duplicate of an already-active strike was
    never cached, so it re-paid for extraction + dedup every 10 minutes).
    """
    with _conn() as conn:
        conn.execute(
            """INSERT INTO strike_duplicates (alert_id, duplicate_of, resolved_at)
               VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
               ON CONFLICT(alert_id) DO UPDATE SET
                   duplicate_of = excluded.duplicate_of,
                   resolved_at = excluded.resolved_at""",
            (alert_id, duplicate_of),
        )


def is_strike_rejected(alert_id: str) -> bool:
    """Whether alert_id was previously extracted and classified not_a_strike."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM strike_rejected WHERE alert_id = ?", (alert_id,)
        ).fetchone()
    return row is not None


def mark_strike_rejected(alert_id: str) -> None:
    """Persist that alert_id was extracted and classified not_a_strike.

    Same rationale as mark_strike_duplicate (July 3 cost leak) but for the
    not_a_strike verdict, which had no memory at all — a press release
    correctly classified as not being a strike (e.g. a "Tarifkonflikt"
    article that never announces a walkout) was re-extracted every poll
    forever, since it can never become a cached_match or dup_marker hit.
    """
    with _conn() as conn:
        conn.execute(
            """INSERT INTO strike_rejected (alert_id, resolved_at)
               VALUES (?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
               ON CONFLICT(alert_id) DO NOTHING""",
            (alert_id,),
        )


def get_cached_alert(alert_id: str) -> dict | None:
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM alert_cache WHERE alert_id = ?", (alert_id,)
        ).fetchone()
    return dict(row) if row else None


def get_alert_geometry(alert_id: str) -> dict | None:
    """GeoJSON geometry for one alert, or None — kept out of get_status_json() to keep the feed light."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT geometry FROM alert_cache WHERE alert_id = ?", (alert_id,)
        ).fetchone()
    return json.loads(row["geometry"]) if row and row["geometry"] else None


def get_active_strikes() -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            """SELECT alert_id, valid_from, valid_until, service, title_en, body_en, location_label, lat, lon
               FROM alert_cache
               WHERE source = 'strike'"""
        ).fetchall()
    return [dict(r) for r in rows]


def get_future_alerts() -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            """SELECT * FROM alert_cache
               WHERE removed_at IS NULL
                 AND valid_from IS NOT NULL
                 AND valid_from > strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
               ORDER BY valid_from""",
        ).fetchall()
    return [dict(r) for r in rows]


def get_subscriber_counts() -> dict:
    with _conn() as conn:
        total = conn.execute("SELECT COUNT(*) FROM subscribers").fetchone()[0]
        active = conn.execute("SELECT COUNT(*) FROM subscribers WHERE active = 1").fetchone()[0]
    return {"total": total, "active": active}


def deactivate_subscriber(chat_id: int) -> None:
    """Called when Telegram returns 403 Forbidden — user blocked the bot."""
    with _conn() as conn:
        conn.execute("UPDATE subscribers SET active = 0 WHERE chat_id = ?", (chat_id,))


def get_subscriber_by_chat_id(chat_id: int) -> Optional[dict]:
    with _conn() as conn:
        row = conn.execute(
            "SELECT id, chat_id, preferences, active, conversation_state, last_briefing_at FROM subscribers WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
    if not row:
        return None
    r = dict(row)
    r["preferences"] = json.loads(r["preferences"])
    if r["conversation_state"]:
        r["conversation_state"] = json.loads(r["conversation_state"])
    return r


def update_subscriber_preferences(chat_id: int, preferences: dict) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE subscribers SET preferences = ? WHERE chat_id = ?",
            (json.dumps(preferences), chat_id),
        )


def set_conversation_state(chat_id: int, state: Optional[dict]) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE subscribers SET conversation_state = ? WHERE chat_id = ?",
            (json.dumps(state) if state else None, chat_id),
        )


def reactivate_subscriber(chat_id: int) -> None:
    with _conn() as conn:
        conn.execute("UPDATE subscribers SET active = 1 WHERE chat_id = ?", (chat_id,))


def record_sent_alert(subscriber_id: int, alert_id: str) -> None:
    with _conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO sent_alerts (subscriber_id, alert_id) VALUES (?, ?)",
            (subscriber_id, alert_id),
        )


def get_unsent_for_subscriber(subscriber_id: int, alert_ids: list[str]) -> list[str]:
    if not alert_ids:
        return []
    ph = ",".join("?" * len(alert_ids))
    with _conn() as conn:
        sent = {r[0] for r in conn.execute(
            f"SELECT alert_id FROM sent_alerts WHERE subscriber_id = ? AND alert_id IN ({ph})",
            [subscriber_id] + alert_ids,
        )}
    return [aid for aid in alert_ids if aid not in sent]


def buffer_quiet_alert(subscriber_id: int, alert_id: str) -> None:
    with _conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO quiet_buffer (subscriber_id, alert_id) VALUES (?, ?)",
            (subscriber_id, alert_id),
        )


def flush_quiet_buffer(subscriber_id: int) -> list[tuple[str, str]]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT alert_id, buffered_at FROM quiet_buffer WHERE subscriber_id = ? ORDER BY buffered_at",
            (subscriber_id,),
        ).fetchall()
        if rows:
            conn.execute(
                "DELETE FROM quiet_buffer WHERE subscriber_id = ?",
                (subscriber_id,),
            )
    return [(r[0], r[1]) for r in rows]


# ── alert_cache queries (notifier) ──────────────────────────────────────────

def get_alerts_since(since_ts: Optional[str]) -> list[dict]:
    """Return active, non-stale alert_cache rows cached after *since_ts*."""
    with _conn() as conn:
        if since_ts:
            rows = conn.execute(
                "SELECT * FROM alert_cache WHERE cached_at > ? AND removed_at IS NULL AND stale = 0 ORDER BY cached_at",
                (since_ts,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM alert_cache WHERE removed_at IS NULL AND stale = 0 ORDER BY cached_at"
            ).fetchall()
    return [dict(r) for r in rows]


def get_all_active_alerts() -> list[dict]:
    """Return all active (non-removed) alert_cache rows for daily summary."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM alert_cache WHERE removed_at IS NULL ORDER BY cached_at"
        ).fetchall()
    return [dict(r) for r in rows]


def store_pulse(pulse: dict) -> None:
    hour_prefix = pulse["generated_at"][:13]
    with _conn() as conn:
        conn.execute(
            "DELETE FROM pulse_history WHERE generated_at LIKE ?",
            (hour_prefix + "%",),
        )
        conn.execute(
            """INSERT INTO pulse_history
               (generated_at, title, summary, travel_ok, categories, avoid, crowding, recommendation, alert_count, references_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                pulse["generated_at"],
                pulse.get("title", ""),
                pulse["summary"],
                1,
                json.dumps(pulse.get("categories", {})),
                json.dumps(pulse.get("avoid", [])),
                json.dumps(pulse.get("crowding", [])),
                pulse.get("recommendation", ""),
                pulse.get("alert_count", 0),
                json.dumps(pulse.get("references", [])),
            ),
        )


def _parse_pulse_row(row) -> dict:
    d = dict(row)
    d.pop("travel_ok", None)
    d["categories"] = json.loads(d["categories"])
    d["avoid"] = json.loads(d.get("avoid") or "[]")
    d["crowding"] = json.loads(d.get("crowding") or "[]")
    d["references"] = json.loads(d.get("references_json") or "[]")
    d.pop("references_json", None)
    return d


def get_latest_pulse() -> Optional[dict]:
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM pulse_history ORDER BY generated_at DESC LIMIT 1"
        ).fetchone()
    if not row:
        return None
    return _parse_pulse_row(row)


def get_recent_pulses(limit: int = 3) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM pulse_history ORDER BY generated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_parse_pulse_row(row) for row in rows]


def get_pulses_since(since: str) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM pulse_history WHERE generated_at >= ? ORDER BY generated_at",
            (since,),
        ).fetchall()
    return [_parse_pulse_row(row) for row in rows]


def store_daily_summary(date: str, summary: str, generated_at: str) -> None:
    with _conn() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO pulse_daily_summary (date, summary, generated_at)
               VALUES (?, ?, ?)""",
            (date, summary, generated_at),
        )


def get_recent_daily_summaries(limit: int = 3) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM pulse_daily_summary ORDER BY date DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_pulses_for_date(date: str) -> list[dict]:
    start = f"{date}T00:00:00Z"
    end = f"{date}T23:59:59Z"
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM pulse_history WHERE generated_at >= ? AND generated_at <= ? ORDER BY generated_at",
            (start, end),
        ).fetchall()
    return [_parse_pulse_row(row) for row in rows]


def store_category_snapshots(timestamp: str, snapshots: dict, weights_version: int = 2) -> None:
    with _conn() as conn:
        for category, data in snapshots.items():
            conn.execute(
                """INSERT OR REPLACE INTO category_snapshots
                   (timestamp, category, ongoing_count, ongoing_score,
                    projected_count, projected_score,
                    upcoming_count, upcoming_score, upcoming_near_score,
                    scheduled_upcoming_score, weights_version)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    timestamp,
                    category,
                    data.get("ongoing_count", 0),
                    data.get("ongoing_score", 0.0),
                    data.get("projected_count", 0),
                    data.get("projected_score", 0.0),
                    data.get("upcoming_count", 0),
                    data.get("upcoming_score", 0.0),
                    data.get("upcoming_near_score", 0.0),
                    data.get("scheduled_upcoming_score", 0.0),
                    weights_version,
                ),
            )


def get_category_snapshots(category: str, since: str, weights_version: int | None = None) -> list[dict]:
    """Snapshots for a category since a timestamp. When `weights_version` is
    given, only same-version rows are returned — scores from different weight
    calibrations are not comparable and would poison baselines and history."""
    with _conn() as conn:
        if weights_version is not None:
            rows = conn.execute(
                "SELECT * FROM category_snapshots WHERE category = ? AND timestamp >= ?"
                " AND weights_version = ? ORDER BY timestamp",
                (category, since, weights_version),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM category_snapshots WHERE category = ? AND timestamp >= ? ORDER BY timestamp",
                (category, since),
            ).fetchall()
    return [dict(r) for r in rows]


def search_active_alerts(query: str) -> list[dict]:
    """Token-based search across active alerts — matches title_en, body_en, service, location_label."""
    tokens = query.lower().split()
    if not tokens:
        return []
    all_alerts = get_all_active_alerts()
    results = []
    for row in all_alerts:
        hay = " ".join(
            (row.get("title_en") or "", row.get("body_en") or "",
             row.get("service") or "", row.get("location_label") or "")
        ).lower()
        if all(t in hay for t in tokens):
            results.append(row)
    sev_order = {4: 0, 3: 1, 2: 2, 1: 3}
    results.sort(key=lambda r: (sev_order.get(r.get("severity") or 0, 4), r.get("cached_at") or ""), reverse=False)
    return results


# ── api_usage ────────────────────────────────────────────────────────────────

def record_api_usage(
    service: str,
    *,
    tokens_in: int = 0,
    tokens_out: int = 0,
    tokens_thinking: int = 0,
    characters: int = 0,
) -> None:
    now = datetime.now(timezone.utc)
    month = now.strftime("%Y-%m")
    hour = now.strftime("%Y-%m-%dT%H")
    with _conn() as conn:
        conn.execute(
            """INSERT INTO api_usage (month, service, calls, tokens_in, tokens_out, tokens_thinking, characters)
               VALUES (?, ?, 1, ?, ?, ?, ?)
               ON CONFLICT(month, service) DO UPDATE SET
                 calls = calls + 1,
                 tokens_in = tokens_in + excluded.tokens_in,
                 tokens_out = tokens_out + excluded.tokens_out,
                 tokens_thinking = tokens_thinking + excluded.tokens_thinking,
                 characters = characters + excluded.characters""",
            (month, service, tokens_in, tokens_out, tokens_thinking, characters),
        )
        conn.execute(
            """INSERT INTO api_usage_hourly (hour, service, calls, tokens_in, tokens_out, tokens_thinking, characters)
               VALUES (?, ?, 1, ?, ?, ?, ?)
               ON CONFLICT(hour, service) DO UPDATE SET
                 calls = calls + 1,
                 tokens_in = tokens_in + excluded.tokens_in,
                 tokens_out = tokens_out + excluded.tokens_out,
                 tokens_thinking = tokens_thinking + excluded.tokens_thinking,
                 characters = characters + excluded.characters""",
            (hour, service, tokens_in, tokens_out, tokens_thinking, characters),
        )


def get_api_usage(month: str) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT service, calls, tokens_in, tokens_out, tokens_thinking, characters FROM api_usage WHERE month = ?",
            (month,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_hourly_usage(hour: str) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT service, calls, tokens_in, tokens_out, tokens_thinking, characters FROM api_usage_hourly WHERE hour = ?",
            (hour,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_daily_usage(date: str) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            """SELECT service, SUM(calls) as calls, SUM(tokens_in) as tokens_in,
               SUM(tokens_out) as tokens_out, SUM(tokens_thinking) as tokens_thinking,
               SUM(characters) as characters
               FROM api_usage_hourly WHERE hour LIKE ? GROUP BY service""",
            (date + "T%",),
        ).fetchall()
    return [dict(r) for r in rows]


def get_hours_with_usage(date: str) -> int:
    with _conn() as conn:
        row = conn.execute(
            "SELECT COUNT(DISTINCT hour) as cnt FROM api_usage_hourly WHERE hour LIKE ?",
            (date + "T%",),
        ).fetchone()
    return row["cnt"] if row else 0


def get_days_with_usage(month: str) -> int:
    with _conn() as conn:
        row = conn.execute(
            "SELECT COUNT(DISTINCT substr(hour, 1, 10)) as cnt FROM api_usage_hourly WHERE hour LIKE ?",
            (month + "-%",),
        ).fetchone()
    return row["cnt"] if row else 0


# ── system health history ────────────────────────────────────────────────────

_METRICS_RETENTION_DAYS = 7


def record_metrics_sample(cpu_pct: float, ram_pct: float, load1: float) -> None:
    with _conn() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO system_metrics_history (timestamp, cpu_pct, ram_pct, load1)
               VALUES (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), ?, ?, ?)""",
            (cpu_pct, ram_pct, load1),
        )
        cutoff = (datetime.now(timezone.utc) - timedelta(days=_METRICS_RETENTION_DAYS)).isoformat()
        conn.execute("DELETE FROM system_metrics_history WHERE timestamp < ?", (cutoff,))


def record_event(event_type: str, source: str, detail: str = "") -> None:
    with _conn() as conn:
        conn.execute(
            "INSERT INTO event_log (event_type, source, detail) VALUES (?, ?, ?)",
            (event_type, source, detail),
        )
        cutoff = (datetime.now(timezone.utc) - timedelta(days=_METRICS_RETENTION_DAYS)).isoformat()
        conn.execute("DELETE FROM event_log WHERE timestamp < ?", (cutoff,))


def get_metrics_history(since: str) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT timestamp, cpu_pct, ram_pct, load1 FROM system_metrics_history WHERE timestamp >= ? ORDER BY timestamp",
            (since,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_events_since(since: str) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT timestamp, event_type, source, detail FROM event_log WHERE timestamp >= ? ORDER BY timestamp",
            (since,),
        ).fetchall()
    return [dict(r) for r in rows]


def cost_pricing(config: dict) -> dict[str, dict]:
    """Per-service pricing table, shared by get_monthly_cost, the bot's /cost
    report, the review reducer and the admin page. Each Gemini service is
    priced at the model it runs on (llm_models.service_models), so switching
    pulse.model_tier also switches how pulse/daily-summary usage is costed."""
    import llm_models

    cost_cfg = config.get("cost", {})
    table = {
        svc: llm_models.model_price(config, model)
        for svc, model in llm_models.service_models(config).items()
    }
    table["google_translate"] = {
        "chars_per_m": cost_cfg.get("google_translate", {}).get("chars_per_million", 20.0)
    }
    return table


def get_monthly_cost(month: str, config: dict) -> tuple[float, dict[str, dict]]:
    """Return (total_eur, {service: {calls, tokens_in, tokens_out, tokens_thinking, characters, cost}})."""
    usd_to_eur = config.get("cost", {}).get("usd_to_eur", 0.92)
    PRICING = cost_pricing(config)

    rows = get_api_usage(month)
    breakdown: dict[str, dict] = {}
    total = 0.0
    for row in rows:
        svc = row["service"]
        pricing = PRICING.get(svc, {})
        cost_usd = 0.0
        if "input_per_m" in pricing:
            cost_usd += row["tokens_in"] / 1_000_000 * pricing["input_per_m"]
            cost_usd += row["tokens_out"] / 1_000_000 * pricing["output_per_m"]
            cost_usd += row["tokens_thinking"] / 1_000_000 * pricing["thinking_per_m"]
        if "chars_per_m" in pricing:
            cost_usd += row["characters"] / 1_000_000 * pricing["chars_per_m"]
        cost_eur = cost_usd * usd_to_eur
        total += cost_eur
        breakdown[svc] = {**row, "cost": cost_eur}
    return total, breakdown
