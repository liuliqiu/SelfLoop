"""SQLite persistence for tech radar runs, items and observations."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import SOURCE_KEYS, ClassifiedItem
from .timeutil import to_utc_iso
from .urls import canonicalize_url

SCHEMA_VERSION = "1"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    week TEXT NOT NULL,
    status TEXT NOT NULL,
    item_count INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    raw_paths TEXT NOT NULL DEFAULT '[]',
    markdown_path TEXT,
    taxonomy_sha256 TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_runs_week ON runs(week);
CREATE INDEX IF NOT EXISTS idx_runs_source_started ON runs(source, started_at DESC);

CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    url TEXT NOT NULL,
    canonical_url TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    author TEXT,
    language TEXT,
    tags TEXT NOT NULL DEFAULT '[]',
    score INTEGER,
    score_label TEXT NOT NULL DEFAULT '',
    published_at TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    category TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    extra TEXT NOT NULL DEFAULT '{}',
    UNIQUE(source, external_id)
);
CREATE INDEX IF NOT EXISTS idx_items_canonical ON items(canonical_url);
CREATE INDEX IF NOT EXISTS idx_items_category ON items(category);

CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    week TEXT NOT NULL,
    rank INTEGER NOT NULL,
    score INTEGER,
    fetched_at TEXT NOT NULL,
    UNIQUE(item_id, run_id)
);
CREATE INDEX IF NOT EXISTS idx_obs_week ON observations(week);
CREATE INDEX IF NOT EXISTS idx_obs_item ON observations(item_id);
"""


class StorageError(RuntimeError):
    """Raised when the local radar database cannot be used."""


class RadarStore:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._conn = sqlite3.connect(self.database_path, timeout=10.0)
        except sqlite3.Error as exc:
            raise StorageError(f"无法打开数据库 {database_path}: {exc}") from exc
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")

    def __enter__(self) -> RadarStore:
        self.initialize()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        self._conn.close()

    def initialize(self) -> None:
        try:
            self._conn.executescript(_SCHEMA)
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO meta(key, value) VALUES ('schema_version', ?)",
                    (SCHEMA_VERSION,),
                )
                self._conn.commit()
            elif str(row[0]) != SCHEMA_VERSION:
                raise StorageError(
                    f"数据库 schema 版本 {row[0]} 与当前版本 {SCHEMA_VERSION} 不一致；"
                    "请删除技术雷达数据目录后重建"
                )
        except sqlite3.Error as exc:
            raise StorageError(f"初始化数据库失败: {exc}") from exc

    def start_run(
        self,
        *,
        run_id: str,
        source: str,
        started_at: datetime,
        week: str,
        taxonomy_sha256: str,
    ) -> None:
        try:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO runs(
                        id, source, started_at, week, status, taxonomy_sha256
                    ) VALUES (?, ?, ?, ?, 'running', ?)
                    """,
                    (run_id, source, to_utc_iso(started_at), week, taxonomy_sha256),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"创建运行记录失败: {exc}") from exc

    def finish_run(
        self,
        *,
        run_id: str,
        finished_at: datetime,
        status: str,
        item_count: int,
        error: str,
        raw_paths: Sequence[Path],
        markdown_path: Path | None,
    ) -> None:
        try:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE runs SET
                        finished_at = ?, status = ?, item_count = ?, error = ?,
                        raw_paths = ?, markdown_path = ?
                    WHERE id = ?
                    """,
                    (
                        to_utc_iso(finished_at),
                        status,
                        item_count,
                        error,
                        json.dumps([str(path) for path in raw_paths], ensure_ascii=False),
                        str(markdown_path) if markdown_path is not None else None,
                        run_id,
                    ),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"更新运行记录失败: {exc}") from exc

    def save_items(
        self,
        *,
        run_id: str,
        source: str,
        week: str,
        fetched_at: datetime,
        items: Sequence[ClassifiedItem],
    ) -> None:
        stamp = to_utc_iso(fetched_at)
        try:
            with self._conn:
                for rank, classified in enumerate(items, start=1):
                    item = classified.item
                    classification = classified.classification
                    canonical = canonicalize_url(item.url)
                    self._conn.execute(
                        """
                        INSERT INTO items(
                            source, external_id, url, canonical_url, title, summary,
                            author, language, tags, score, score_label, published_at,
                            first_seen_at, last_seen_at, category, confidence, reason, extra
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(source, external_id) DO UPDATE SET
                            url = excluded.url,
                            canonical_url = excluded.canonical_url,
                            title = excluded.title,
                            summary = excluded.summary,
                            author = excluded.author,
                            language = excluded.language,
                            tags = excluded.tags,
                            score = COALESCE(excluded.score, items.score),
                            score_label = CASE
                                WHEN excluded.score_label <> '' THEN excluded.score_label
                                ELSE items.score_label
                            END,
                            published_at = COALESCE(excluded.published_at, items.published_at),
                            last_seen_at = excluded.last_seen_at,
                            category = excluded.category,
                            confidence = excluded.confidence,
                            reason = excluded.reason,
                            extra = excluded.extra
                        """,
                        (
                            item.source,
                            item.external_id,
                            item.url,
                            canonical,
                            item.title,
                            item.summary,
                            item.author,
                            item.language,
                            json.dumps(list(item.tags), ensure_ascii=False),
                            item.score,
                            item.score_label,
                            to_utc_iso(item.published_at) if item.published_at else None,
                            stamp,
                            stamp,
                            classification.category,
                            classification.confidence,
                            classification.reason,
                            json.dumps(dict(item.extra), ensure_ascii=False, default=str),
                        ),
                    )
                    row = self._conn.execute(
                        "SELECT id FROM items WHERE source = ? AND external_id = ?",
                        (item.source, item.external_id),
                    ).fetchone()
                    if row is None:
                        raise StorageError(
                            f"写入条目后无法读取 id: {item.source}/{item.external_id}"
                        )
                    self._conn.execute(
                        """
                        INSERT INTO observations(
                            item_id, run_id, source, week, rank, score, fetched_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(item_id, run_id) DO UPDATE SET
                            rank = excluded.rank,
                            score = excluded.score,
                            fetched_at = excluded.fetched_at
                        """,
                        (int(row[0]), run_id, source, week, rank, item.score, stamp),
                    )
        except sqlite3.Error as exc:
            raise StorageError(f"写入条失败: {exc}") from exc

    def weekly_items(self, week: str) -> list[dict[str, Any]]:
        try:
            rows = self._conn.execute(
                """
                SELECT i.*, agg.best_rank, agg.best_score, agg.seen_count,
                       agg.first_seen_week, agg.last_seen_week
                FROM items i
                JOIN (
                    SELECT item_id, MIN(rank) AS best_rank, MAX(score) AS best_score,
                           COUNT(DISTINCT run_id) AS seen_count,
                           MIN(fetched_at) AS first_seen_week,
                           MAX(fetched_at) AS last_seen_week
                    FROM observations
                    WHERE week = ?
                    GROUP BY item_id
                ) agg ON agg.item_id = i.id
                """,
                (week,),
            ).fetchall()
        except sqlite3.Error as exc:
            raise StorageError(f"查询周数据失败: {exc}") from exc
        result: list[dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            data["tags"] = _json_list(data.get("tags"))
            data["extra"] = _json_object(data.get("extra"))
            result.append(data)
        return result

    def observation_runs(self, week: str) -> list[dict[str, Any]]:
        try:
            rows = self._conn.execute(
                "SELECT item_id, run_id FROM observations WHERE week = ?", (week,)
            ).fetchall()
        except sqlite3.Error as exc:
            raise StorageError(f"查询观察记录失败: {exc}") from exc
        return [dict(row) for row in rows]

    def runs_for_week(self, week: str) -> list[dict[str, Any]]:
        try:
            rows = self._conn.execute(
                "SELECT * FROM runs WHERE week = ? ORDER BY started_at", (week,)
            ).fetchall()
        except sqlite3.Error as exc:
            raise StorageError(f"查询运行记录失败: {exc}") from exc
        result: list[dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            data["raw_paths"] = _json_list(data.get("raw_paths"))
            result.append(data)
        return result

    def all_runs(self) -> list[dict[str, Any]]:
        try:
            rows = self._conn.execute("SELECT * FROM runs ORDER BY started_at").fetchall()
        except sqlite3.Error as exc:
            raise StorageError(f"查询运行记录失败: {exc}") from exc
        result: list[dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            data["raw_paths"] = _json_list(data.get("raw_paths"))
            result.append(data)
        return result

    def items_for_run(self, run_id: str) -> list[dict[str, Any]]:
        try:
            rows = self._conn.execute(
                """
                SELECT i.*, o.rank, o.score AS observation_score, o.fetched_at
                FROM observations o
                JOIN items i ON i.id = o.item_id
                WHERE o.run_id = ?
                ORDER BY o.rank
                """,
                (run_id,),
            ).fetchall()
        except sqlite3.Error as exc:
            raise StorageError(f"查询运行条目失败: {exc}") from exc
        result: list[dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            data["tags"] = _json_list(data.get("tags"))
            data["extra"] = _json_object(data.get("extra"))
            result.append(data)
        return result

    def last_runs(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for source in SOURCE_KEYS:
            try:
                row = self._conn.execute(
                    "SELECT * FROM runs WHERE source = ? ORDER BY started_at DESC LIMIT 1",
                    (source,),
                ).fetchone()
            except sqlite3.Error as exc:
                raise StorageError(f"查询运行状态失败: {exc}") from exc
            if row is not None:
                data = dict(row)
                data["raw_paths"] = _json_list(data.get("raw_paths"))
                result.append(data)
        return result

    def counts(self) -> dict[str, int]:
        try:
            items = self._conn.execute("SELECT COUNT(*) FROM items").fetchone()
            observations = self._conn.execute("SELECT COUNT(*) FROM observations").fetchone()
            runs = self._conn.execute("SELECT COUNT(*) FROM runs").fetchone()
        except sqlite3.Error as exc:
            raise StorageError(f"统计数据库失败: {exc}") from exc
        return {
            "items": int(items[0]) if items is not None else 0,
            "observations": int(observations[0]) if observations is not None else 0,
            "runs": int(runs[0]) if runs is not None else 0,
        }

    def count_observations(self, week: str) -> int:
        try:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM observations WHERE week = ?", (week,)
            ).fetchone()
        except sqlite3.Error as exc:
            raise StorageError(f"统计观察记录失败: {exc}") from exc
        return int(row[0]) if row is not None else 0


def _json_list(value: object) -> list[Any]:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _json_object(value: object) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _iter_rows(rows: Iterable[sqlite3.Row]) -> Iterable[dict[str, Any]]:
    for row in rows:
        yield dict(row)
