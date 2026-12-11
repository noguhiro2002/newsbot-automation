from __future__ import annotations

import os
import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from .config import PROJECT_ROOT, resolve_project_path
from .models import ArticleDraft, NewsItem, canonicalize_url, normalize_title, sha256_text, stable_json, title_similarity


DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "newsbot.sqlite"
SCHEMA_VERSION = 4
AUTO_APPROVE_WEEKLY_ACTION = "auto_approve_weekly"
EDITORIAL_REASON_CODES = {
    "high_impact", "technical_novelty", "commercial_signal", "research_infrastructure",
    "safety_or_reliability", "editorial_balance", "event_value", "out_of_scope",
    "low_importance", "duplicate", "stale_or_wrong_date", "insufficient_evidence",
    "event_only_low_value", "source_quality", "too_generic", "already_covered",
    "needs_more_verification", "defer", "timing_unclear", "search_miss", "politics", "company_news", "other",
}
EDITORIAL_DECISIONS = {"accepted", "excluded", "delivery_cancelled", "missed"}

APPROVAL_REASONS = (
    "high_impact", "technical_novelty", "research_infrastructure",
    "safety_or_reliability", "editorial_balance", "event_value", "other",
)
REJECTION_REASONS = (
    "out_of_scope", "low_importance", "duplicate", "already_covered",
    "commercial_signal", "stale_or_wrong_date", "insufficient_evidence",
    "event_only_low_value", "source_quality", "too_generic", "other",
)
HOLD_REASONS = ("needs_more_verification", "defer", "timing_unclear", "insufficient_evidence", "source_quality", "other")


def editorial_reasons_for_action(action: str) -> tuple[str, ...]:
    if action == "weekly":
        return APPROVAL_REASONS[:-1] + ("politics", "company_news", "other")
    if action in {"ready_go", "breaking"}:
        return APPROVAL_REASONS
    if action == "reject":
        return REJECTION_REASONS
    if action == "hold":
        return HOLD_REASONS
    if action in {"cancel_weekly", "cancel_publish"}:
        return REJECTION_REASONS[:-1] + ("defer", "timing_unclear", "other")
    raise ValueError(f"Unsupported editorial action: {action}")


def validate_editorial_reasons(
    reason_codes: list[str] | tuple[str, ...], note: str = "", *, action: str | None = None,
) -> tuple[str, ...]:
    if isinstance(reason_codes, str) or not reason_codes:
        raise ValueError("Select at least one editorial reason")
    codes = tuple(dict.fromkeys(reason_codes))
    for code in codes:
        validate_editorial_reason(code, note)
    if action is not None:
        allowed = editorial_reasons_for_action(action)
        if any(code not in allowed for code in codes):
            raise ValueError("Selected reason is not applicable to this action")
        codes = tuple(code for code in allowed if code in codes)
    return codes


def validate_editorial_reason(reason_code: str, note: str = "") -> None:
    if reason_code not in EDITORIAL_REASON_CODES:
        raise ValueError("Unsupported editorial reason code. Allowed: " + ", ".join(sorted(EDITORIAL_REASON_CODES)))
    if reason_code == "other" and not note.strip():
        raise ValueError("A note is required when reason_code is other")


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _normalize_json(value: str | dict[str, Any] | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return stable_json(value)


def _event_hash_for_url_or_title(url: str, title: str) -> str:
    return sha256_text(canonicalize_url(url) or normalize_title(title))


class NewsbotStore:
    def __init__(self, path: str | Path = DEFAULT_DB_PATH):
        self.path = resolve_project_path(path)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.path.parent.chmod(0o700)
        except OSError:
            pass
        conn = sqlite3.connect(self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            conn.close()
            raise
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def init(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS notification_runs (
                    id TEXT PRIMARY KEY,
                    topic TEXT NOT NULL,
                    cadence TEXT NOT NULL,
                    destination TEXT NOT NULL,
                    status TEXT NOT NULL,
                    input_hash TEXT NOT NULL,
                    item_count INTEGER NOT NULL,
                    sent_count INTEGER NOT NULL DEFAULT 0,
                    skipped_count INTEGER NOT NULL DEFAULT 0,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT
                );

                CREATE TABLE IF NOT EXISTS notified_items (
                    id TEXT PRIMARY KEY,
                    topic TEXT NOT NULL,
                    canonical_url TEXT NOT NULL,
                    event_hash TEXT NOT NULL,
                    title TEXT NOT NULL,
                    source TEXT,
                    first_seen_at TEXT NOT NULL,
                    last_notified_at TEXT NOT NULL,
                    last_run_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    UNIQUE(topic, canonical_url),
                    UNIQUE(topic, event_hash),
                    FOREIGN KEY(last_run_id) REFERENCES notification_runs(id)
                );

                CREATE TABLE IF NOT EXISTS notification_messages (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    item_id TEXT,
                    topic TEXT NOT NULL,
                    destination TEXT NOT NULL,
                    status TEXT NOT NULL,
                    response_code INTEGER,
                    response_body TEXT,
                    message_text TEXT NOT NULL,
                    error_message TEXT,
                    sent_at TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES notification_runs(id),
                    FOREIGN KEY(item_id) REFERENCES notified_items(id)
                );

                CREATE TABLE IF NOT EXISTS article_drafts (
                    id TEXT PRIMARY KEY,
                    topic TEXT NOT NULL,
                    cadence TEXT NOT NULL,
                    source_name TEXT,
                    source_url TEXT NOT NULL,
                    canonical_url TEXT NOT NULL,
                    event_hash TEXT NOT NULL,
                    title_original TEXT NOT NULL,
                    body_original TEXT NOT NULL,
                    title_edited TEXT NOT NULL,
                    body_edited TEXT NOT NULL,
                    category_primary TEXT,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    importance_score REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    publish_type TEXT,
                    priority TEXT NOT NULL DEFAULT 'normal',
                    review_channel_id TEXT,
                    review_message_id TEXT,
                    published_channel_id TEXT,
                    published_message_id TEXT,
                    source_payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    scheduled_at TEXT,
                    published_at TEXT,
                    UNIQUE(topic, canonical_url),
                    UNIQUE(topic, event_hash)
                );

                CREATE TABLE IF NOT EXISTS review_actions (
                    id TEXT PRIMARY KEY,
                    article_id TEXT NOT NULL,
                    reviewer_user_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    before_json TEXT,
                    after_json TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(article_id) REFERENCES article_drafts(id)
                );

                CREATE TABLE IF NOT EXISTS feedback_events (
                    id TEXT PRIMARY KEY,
                    article_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    weight INTEGER NOT NULL DEFAULT 1,
                    discord_channel_id TEXT,
                    discord_message_id TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(article_id) REFERENCES article_drafts(id),
                    UNIQUE(article_id, user_id, action_type)
                );

                CREATE TABLE IF NOT EXISTS delivery_events (
                    id TEXT PRIMARY KEY,
                    article_id TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    cadence TEXT NOT NULL,
                    publish_type TEXT NOT NULL,
                    destination TEXT NOT NULL,
                    status TEXT NOT NULL,
                    discord_channel_id TEXT,
                    discord_message_id TEXT,
                    message_text TEXT NOT NULL,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(article_id) REFERENCES article_drafts(id)
                );

                CREATE TABLE IF NOT EXISTS pipeline_runs (
                    id TEXT PRIMARY KEY,
                    topic TEXT NOT NULL,
                    cadence TEXT NOT NULL,
                    period TEXT NOT NULL,
                    status TEXT NOT NULL,
                    feedback_lookback_weeks INTEGER NOT NULL,
                    feedback_window_start TEXT NOT NULL,
                    feedback_window_end TEXT NOT NULL,
                    feedback_profile_hash TEXT NOT NULL,
                    audit_json TEXT NOT NULL DEFAULT '{}',
                    started_at TEXT NOT NULL,
                    finished_at TEXT
                );

                CREATE TABLE IF NOT EXISTS pipeline_candidates (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    canonical_url TEXT NOT NULL,
                    event_hash TEXT NOT NULL,
                    title TEXT NOT NULL,
                    discovery_modes_json TEXT NOT NULL DEFAULT '[]',
                    payload_json TEXT NOT NULL,
                    master_selected INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    UNIQUE(run_id, phase, event_hash),
                    FOREIGN KEY(run_id) REFERENCES pipeline_runs(id)
                );

                CREATE TABLE IF NOT EXISTS editorial_judgments (
                    id TEXT PRIMARY KEY,
                    article_id TEXT,
                    candidate_id TEXT,
                    topic TEXT NOT NULL,
                    cadence TEXT NOT NULL,
                    canonical_url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    phase TEXT,
                    decision TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    note TEXT,
                    organization TEXT,
                    domain TEXT,
                    reviewer_user_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(article_id) REFERENCES article_drafts(id) ON DELETE SET NULL,
                    FOREIGN KEY(candidate_id) REFERENCES pipeline_candidates(id) ON DELETE SET NULL
                );

                CREATE INDEX IF NOT EXISTS idx_notified_items_topic_seen
                    ON notified_items(topic, last_notified_at);
                CREATE INDEX IF NOT EXISTS idx_messages_run
                    ON notification_messages(run_id);
                CREATE INDEX IF NOT EXISTS idx_article_drafts_status
                    ON article_drafts(status, topic, cadence, created_at);
                CREATE INDEX IF NOT EXISTS idx_review_actions_article
                    ON review_actions(article_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_feedback_article
                    ON feedback_events(article_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_delivery_article
                    ON delivery_events(article_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_pipeline_candidates_run
                    ON pipeline_candidates(run_id, phase, master_selected);
                CREATE INDEX IF NOT EXISTS idx_editorial_judgments_window
                    ON editorial_judgments(topic, cadence, created_at);
                """
            )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(editorial_judgments)")}
            if "reason_codes_json" not in columns:
                conn.execute("ALTER TABLE editorial_judgments ADD COLUMN reason_codes_json TEXT NOT NULL DEFAULT '[]'")
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES(?, ?)",
                (SCHEMA_VERSION, utc_now()),
            )

    def _row_to_draft(self, row: sqlite3.Row) -> ArticleDraft:
        return ArticleDraft(
            id=str(row["id"]),
            topic=str(row["topic"]),
            cadence=str(row["cadence"]),
            source_name=str(row["source_name"] or ""),
            source_url=str(row["source_url"]),
            canonical_url=str(row["canonical_url"]),
            event_hash=str(row["event_hash"]),
            title_original=str(row["title_original"]),
            body_original=str(row["body_original"]),
            title_edited=str(row["title_edited"]),
            body_edited=str(row["body_edited"]),
            category_primary=str(row["category_primary"] or ""),
            tags_json=str(row["tags_json"] or "[]"),
            importance_score=float(row["importance_score"] or 0),
            status=str(row["status"]),
            publish_type=str(row["publish_type"] or ""),
            priority=str(row["priority"] or "normal"),
            review_channel_id=str(row["review_channel_id"] or ""),
            review_message_id=str(row["review_message_id"] or ""),
            published_channel_id=str(row["published_channel_id"] or ""),
            published_message_id=str(row["published_message_id"] or ""),
            source_payload_json=str(row["source_payload_json"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            scheduled_at=str(row["scheduled_at"] or ""),
            published_at=str(row["published_at"] or ""),
        )

    def _draft_for_item(self, topic: str, item: NewsItem) -> ArticleDraft | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM article_drafts
                WHERE topic = ? AND (canonical_url = ? OR event_hash = ?)
                LIMIT 1
                """,
                (topic, item.canonical_url, item.event_hash),
            ).fetchone()
        return self._row_to_draft(row) if row else None

    def create_or_update_draft_from_item(self, topic: str, cadence: str, item: NewsItem) -> tuple[ArticleDraft, bool]:
        now = utc_now()
        source_name = item.source
        body_original = item.draft_body
        tags_json = stable_json(list(item.tags))
        source_payload_json = stable_json(item.raw or {})

        existing = self._draft_for_item(topic, item)
        if not existing:
            article_id = str(uuid.uuid4())
            with self.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO article_drafts(
                        id, topic, cadence, source_name, source_url, canonical_url, event_hash,
                        title_original, body_original, title_edited, body_edited,
                        category_primary, tags_json, importance_score, status, publish_type,
                        priority, source_payload_json, created_at, updated_at
                    )
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, ?, ?, ?, ?)
                    """,
                    (
                        article_id,
                        topic,
                        cadence,
                        source_name,
                        item.url,
                        item.canonical_url,
                        item.event_hash,
                        item.title,
                        body_original,
                        item.title,
                        body_original,
                        item.category_primary or None,
                        tags_json,
                        item.importance_score,
                        item.priority or "normal",
                        source_payload_json,
                        now,
                        now,
                    ),
                )
            draft = self.get_draft(article_id)
            if draft is None:
                raise RuntimeError("Failed to create article draft")
            return draft, True

        preserve_title = existing.title_edited if existing.title_edited != existing.title_original else item.title
        preserve_body = existing.body_edited if existing.body_edited != existing.body_original else body_original
        preserve_category = existing.category_primary or item.category_primary or None
        preserve_tags_json = existing.tags_json if existing.tags_json != "[]" else tags_json
        preserve_importance = existing.importance_score or item.importance_score
        preserve_priority = existing.priority if existing.priority != "normal" else item.priority or "normal"

        with self.connect() as conn:
            conn.execute(
                """
                UPDATE article_drafts
                SET cadence = ?,
                    source_name = ?,
                    source_url = ?,
                    canonical_url = ?,
                    event_hash = ?,
                    title_original = ?,
                    body_original = ?,
                    title_edited = ?,
                    body_edited = ?,
                    category_primary = ?,
                    tags_json = ?,
                    importance_score = ?,
                    priority = ?,
                    source_payload_json = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    cadence,
                    source_name,
                    item.url,
                    item.canonical_url,
                    item.event_hash,
                    item.title,
                    body_original,
                    preserve_title,
                    preserve_body,
                    preserve_category,
                    preserve_tags_json,
                    preserve_importance,
                    preserve_priority,
                    source_payload_json,
                    now,
                    existing.id,
                ),
            )
        draft = self.get_draft(existing.id)
        if draft is None:
            raise RuntimeError("Failed to update article draft")
        return draft, False

    def list_pending_drafts(self, topic: str | None = None, cadence: str | None = None, limit: int | None = None) -> list[ArticleDraft]:
        clauses = ["status = 'pending'"]
        params: list[Any] = []
        if topic:
            clauses.append("topic = ?")
            params.append(topic)
        if cadence:
            clauses.append("cadence = ?")
            params.append(cadence)
        sql = f"""
            SELECT * FROM article_drafts
            WHERE {' AND '.join(clauses)}
            ORDER BY importance_score DESC, created_at ASC
        """
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_draft(row) for row in rows]

    def list_review_message_drafts(self) -> list[ArticleDraft]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM article_drafts
                WHERE review_message_id IS NOT NULL
                ORDER BY created_at ASC
                """
            ).fetchall()
        return [self._row_to_draft(row) for row in rows]

    def list_published_message_drafts(self) -> list[ArticleDraft]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM article_drafts
                WHERE status = 'published' AND published_message_id IS NOT NULL
                ORDER BY published_at DESC, created_at DESC
                """
            ).fetchall()
        return [self._row_to_draft(row) for row in rows]

    def get_draft(self, article_id: str) -> ArticleDraft | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM article_drafts WHERE id = ?", (article_id,)).fetchone()
        return self._row_to_draft(row) if row else None

    def update_draft_text(
        self,
        article_id: str,
        title_edited: str,
        body_edited: str,
        reviewer_user_id: str,
        *,
        category_primary: str | None = None,
        tags: list[str] | tuple[str, ...] | None = None,
        reviewer_note: str | None = None,
        source_url: str | None = None,
        expected_draft: ArticleDraft | None = None,
    ) -> ArticleDraft:
        before = self.get_draft(article_id)
        if before is None:
            raise KeyError(f"Draft not found: {article_id}")

        after_tags_json = before.tags_json if tags is None else stable_json(list(tags))
        after_category = before.category_primary if category_primary is None else category_primary
        after_source_url = before.source_url if source_url is None else source_url.strip()
        after_canonical_url = canonicalize_url(after_source_url)
        after_event_hash = _event_hash_for_url_or_title(after_source_url, title_edited or before.title_original)
        now = utc_now()
        with self.connect() as conn:
            if expected_draft is not None:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM article_drafts WHERE id = ?", (article_id,)).fetchone()
                if row is None:
                    raise KeyError(f"Draft not found: {article_id}")
                current = self._row_to_draft(row)
                if current.status == "published" or current.to_dict() != expected_draft.to_dict():
                    raise ValueError("Draft changed since generation started. Generate new options before applying.")
            conn.execute(
                """
                UPDATE article_drafts
                SET title_edited = ?,
                    body_edited = ?,
                    category_primary = ?,
                    tags_json = ?,
                    source_url = ?,
                    canonical_url = ?,
                    event_hash = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    title_edited,
                    body_edited,
                    after_category,
                    after_tags_json,
                    after_source_url,
                    after_canonical_url,
                    after_event_hash,
                    now,
                    article_id,
                ),
            )
        after = self.get_draft(article_id)
        if after is None:
            raise RuntimeError("Failed to update draft text")
        after_payload: dict[str, Any] = after.to_dict()
        if reviewer_note:
            after_payload["reviewer_note"] = reviewer_note
        self.record_review_action(
            article_id,
            reviewer_user_id,
            "edit",
            before_json=before.to_dict(),
            after_json=after_payload,
        )
        return after

    def update_draft_source_url(
        self,
        article_id: str,
        source_url: str,
        reviewer_user_id: str,
        *,
        reason: str | None = None,
    ) -> ArticleDraft:
        before = self.get_draft(article_id)
        if before is None:
            raise KeyError(f"Draft not found: {article_id}")

        next_source_url = source_url.strip()
        if not next_source_url:
            raise ValueError("Source URL is required")
        next_canonical_url = canonicalize_url(next_source_url)
        next_event_hash = _event_hash_for_url_or_title(next_source_url, before.title_edited or before.title_original)
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE article_drafts
                SET source_url = ?, canonical_url = ?, event_hash = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_source_url, next_canonical_url, next_event_hash, utc_now(), article_id),
            )
        after = self.get_draft(article_id)
        if after is None:
            raise RuntimeError("Failed to update draft source URL")
        after_payload = after.to_dict()
        if reason:
            after_payload["source_check_reason"] = reason
        self.record_review_action(
            article_id,
            reviewer_user_id,
            "check_source",
            before_json=before.to_dict(),
            after_json=after_payload,
        )
        return after

    def set_draft_status(
        self,
        article_id: str,
        status: str,
        reviewer_user_id: str,
        publish_type: str | None = None,
        scheduled_at: str | None = None,
    ) -> ArticleDraft:
        before = self.get_draft(article_id)
        if before is None:
            raise KeyError(f"Draft not found: {article_id}")

        next_publish_type = before.publish_type
        if publish_type is not None:
            next_publish_type = publish_type
        elif status in {"ready_weekly", "final_ready"}:
            next_publish_type = publish_type or before.publish_type or "weekly"
        elif status in {"held", "rejected", "pending"}:
            next_publish_type = ""

        published_at = before.published_at
        if status == "published":
            published_at = utc_now()

        next_scheduled_at = before.scheduled_at
        if scheduled_at is not None:
            next_scheduled_at = scheduled_at
        elif status in {"held", "pending", "rejected", "published"}:
            next_scheduled_at = ""

        with self.connect() as conn:
            conn.execute(
                """
                UPDATE article_drafts
                SET status = ?, publish_type = ?, published_at = ?, scheduled_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    next_publish_type or None,
                    published_at or None,
                    next_scheduled_at or None,
                    utc_now(),
                    article_id,
                ),
            )
        after = self.get_draft(article_id)
        if after is None:
            raise RuntimeError("Failed to update draft status")

        action_type = {
            "approved_weekly": "approve_weekly",
            "ready_weekly": "prepare_weekly_publish",
            "final_ready": "ready_go",
            "held": "hold",
            "rejected": "reject",
        }.get(status)
        if status == "published":
            action_type = "publish_breaking" if after.publish_type == "breaking" else "publish_weekly"
        if action_type:
            self.record_review_action(
                article_id,
                reviewer_user_id,
                action_type,
                before_json=before.to_dict(),
                after_json=after.to_dict(),
            )
        return after

    @staticmethod
    def _unreviewed_weekly_rows(conn: sqlite3.Connection, article_ids: list[str]) -> list[sqlite3.Row]:
        if not article_ids:
            return []
        placeholders = ", ".join("?" for _ in article_ids)
        return conn.execute(
            f"""
            SELECT draft.*
            FROM article_drafts AS draft
            WHERE draft.id IN ({placeholders}) AND draft.cadence = 'weekly'
              AND draft.status = 'pending' AND COALESCE(draft.review_message_id, '') = ''
              AND NOT EXISTS (
                  SELECT 1 FROM review_actions
                  WHERE article_id = draft.id AND action_type <> 'submit_review'
              )
              AND NOT EXISTS (SELECT 1 FROM editorial_judgments WHERE article_id = draft.id)
            """,
            article_ids,
        ).fetchall()

    def unreviewed_weekly_drafts(self, article_ids: list[str]) -> list[ArticleDraft]:
        with self.connect() as conn:
            rows = self._unreviewed_weekly_rows(conn, article_ids)
        return [self._row_to_draft(row) for row in rows]

    def approve_weekly_automatically(
        self, draft: ArticleDraft, *, single_stage: bool, scheduled_at: str,
        example_id: str, reason_codes: tuple[str, ...],
    ) -> bool:
        codes = validate_editorial_reasons(reason_codes, action="weekly")
        status = "final_ready" if single_stage else "approved_weekly"
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = self._unreviewed_weekly_rows(conn, [draft.id])
            if not rows or self._row_to_draft(rows[0]) != draft:
                return False
            now = utc_now()
            conn.execute(
                """
                UPDATE article_drafts
                SET status = ?, publish_type = 'weekly', scheduled_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, scheduled_at, now, draft.id),
            )
            after = replace(draft, status=status, publish_type="weekly", scheduled_at=scheduled_at, updated_at=now)
            self._insert_review_action(
                conn, draft.id, "system", AUTO_APPROVE_WEEKLY_ACTION, draft.to_dict(),
                {**after.to_dict(), "auto_approval": {"example_id": example_id, "reason_codes": list(codes)}},
            )
        return True

    def auto_approved_weekly_ids(self, article_ids: list[str]) -> set[str]:
        if not article_ids:
            return set()
        placeholders = ", ".join("?" for _ in article_ids)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT article_id FROM (
                    SELECT article_id, action_type,
                           ROW_NUMBER() OVER (PARTITION BY article_id ORDER BY rowid DESC) AS newest
                    FROM review_actions
                    WHERE article_id IN ({placeholders})
                      AND action_type IN (
                          ?, 'approve_weekly', 'ready_go', 'cancel_weekly', 'cancel_publish',
                          'hold', 'reject', 'publish_breaking', 'publish_weekly'
                      )
                )
                WHERE newest = 1 AND action_type = ?
                """,
                (*article_ids, AUTO_APPROVE_WEEKLY_ACTION, AUTO_APPROVE_WEEKLY_ACTION),
            ).fetchall()
        return {str(row["article_id"]) for row in rows}

    def adjust_draft_priority(
        self,
        article_id: str,
        reviewer_user_id: str,
        action_type: str,
    ) -> ArticleDraft:
        if action_type not in {"priority_top", "priority_up", "priority_down"}:
            raise ValueError(f"Unsupported priority action: {action_type}")
        before = self.get_draft(article_id)
        if before is None:
            raise KeyError(f"Draft not found: {article_id}")

        with self.connect() as conn:
            if action_type == "priority_top":
                row = conn.execute(
                    """
                    SELECT MAX(importance_score) AS max_score
                    FROM article_drafts
                    WHERE topic = ? AND cadence = ? AND status IN ('approved_weekly', 'ready_weekly', 'final_ready')
                    """,
                    (before.topic, before.cadence),
                ).fetchone()
                next_score = float(row["max_score"] or before.importance_score or 0) + 0.05
            elif action_type == "priority_up":
                next_score = float(before.importance_score or 0) + 0.05
            else:
                next_score = max(0.0, float(before.importance_score or 0) - 0.05)
            conn.execute(
                """
                UPDATE article_drafts
                SET importance_score = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_score, utc_now(), article_id),
            )
        after = self.get_draft(article_id)
        if after is None:
            raise RuntimeError("Failed to update draft priority")
        self.record_review_action(
            article_id,
            reviewer_user_id,
            action_type,
            before_json=before.to_dict(),
            after_json=after.to_dict(),
        )
        return after

    def reorder_final_ready_weekly(
        self,
        topic: str,
        cadence: str,
        ordered_article_ids: list[str],
        reviewer_user_id: str,
        scheduled_at: str | None = None,
        *,
        expected_drafts: list[ArticleDraft] | None = None,
    ) -> list[ArticleDraft]:
        """Reorder and audit atomically, optionally checking the editor's snapshot.

        Snapshots use the store's order, before the UI groups News and Events.
        Text edits may coexist with reordering; membership, priority and content
        kind changes invalidate an open editor.
        """
        sql = "SELECT * FROM article_drafts WHERE topic = ? AND cadence = ? AND status = 'final_ready'"
        params: list[Any] = [topic, cadence]
        if scheduled_at is not None:
            sql += " AND COALESCE(scheduled_at, '') = ?"
            params.append(scheduled_at or "")
        sql += " ORDER BY importance_score DESC, created_at ASC"
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = [self._row_to_draft(row) for row in conn.execute(sql, params).fetchall()]
            if expected_drafts is not None:
                def snapshot(drafts: list[ArticleDraft]) -> list[tuple]:
                    return [(d.id, d.content_kind, d.importance_score, d.scheduled_at) for d in drafts]

                if snapshot(current) != snapshot(expected_drafts):
                    raise ValueError("The digest changed. Reopen Reorder to use the current items and order.")
            if sorted(draft.id for draft in current) != sorted(ordered_article_ids):
                raise ValueError("Reorder list must include every final-ready item exactly once")
            before_json = stable_json([draft.to_dict() for draft in current])
            now = utc_now()
            total = len(ordered_article_ids)
            for index, article_id in enumerate(ordered_article_ids):
                score = float(total - index)
                conn.execute(
                    """
                    UPDATE article_drafts
                    SET importance_score = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (score, now, article_id),
                )
            after = [self._row_to_draft(row) for row in conn.execute(sql, params).fetchall()]
            after_json = stable_json([draft.to_dict() for draft in after])
            for draft in after:
                conn.execute(
                    "INSERT INTO review_actions(id, article_id, reviewer_user_id, action_type, before_json, after_json, created_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (str(uuid.uuid4()), draft.id, reviewer_user_id, "reorder_digest", before_json, after_json, now),
                )
        return after

    def mark_review_message(
        self, article_id: str, channel_id: str, message_id: str, *, only_unposted: bool = False,
    ) -> bool:
        with self.connect() as conn:
            updated = conn.execute(
                """
                UPDATE article_drafts
                SET review_channel_id = ?, review_message_id = ?, updated_at = ?
                WHERE id = ? AND (NOT ? OR COALESCE(review_message_id, '') = '')
                """,
                (channel_id, message_id, utc_now(), article_id, only_unposted),
            )
        return updated.rowcount == 1

    def mark_published(self, article_id: str, channel_id: str, message_id: str, publish_type: str) -> ArticleDraft:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE article_drafts
                SET status = 'published',
                    publish_type = ?,
                    published_channel_id = ?,
                    published_message_id = ?,
                    scheduled_at = NULL,
                    published_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (publish_type, channel_id, message_id, utc_now(), utc_now(), article_id),
            )
        draft = self.get_draft(article_id)
        if draft is None:
            raise RuntimeError("Failed to mark draft as published")
        return draft

    def record_review_action(
        self,
        article_id: str,
        reviewer_user_id: str,
        action_type: str,
        before_json: str | dict[str, Any] | None = None,
        after_json: str | dict[str, Any] | None = None,
    ) -> None:
        with self.connect() as conn:
            self._insert_review_action(conn, article_id, reviewer_user_id, action_type, before_json, after_json)

    @staticmethod
    def _insert_review_action(
        conn: sqlite3.Connection,
        article_id: str,
        reviewer_user_id: str,
        action_type: str,
        before_json: str | dict[str, Any] | None,
        after_json: str | dict[str, Any] | None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO review_actions(
                id, article_id, reviewer_user_id, action_type, before_json, after_json, created_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid.uuid4()),
                article_id,
                reviewer_user_id,
                action_type,
                _normalize_json(before_json),
                _normalize_json(after_json),
                utc_now(),
            ),
        )

    def record_feedback(
        self,
        article_id: str,
        user_id: str,
        action_type: str = "interested",
        weight: int = 1,
        channel_id: str | None = None,
        message_id: str | None = None,
    ) -> bool:
        with self.connect() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO feedback_events(
                    id, article_id, user_id, action_type, weight,
                    discord_channel_id, discord_message_id, created_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    article_id,
                    user_id,
                    action_type,
                    weight,
                    channel_id,
                    message_id,
                    utc_now(),
                ),
            )
        return cursor.rowcount > 0

    def feedback_count(self, article_id: str, action_type: str = "interested") -> int:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS count
                FROM feedback_events
                WHERE article_id = ? AND action_type = ?
                """,
                (article_id, action_type),
            ).fetchone()
        return int(row["count"] if row else 0)

    def audience_preference_profile(
        self,
        *,
        topic: str | None = None,
        cadence: str | None = None,
        action_type: str = "interested",
        limit: int = 30,
    ) -> dict[str, Any]:
        clauses = ["feedback_events.action_type = ?"]
        params: list[Any] = [action_type]
        if topic:
            clauses.append("article_drafts.topic = ?")
            params.append(topic)
        if cadence:
            clauses.append("article_drafts.cadence = ?")
            params.append(cadence)
        sql = f"""
            SELECT article_drafts.*, COUNT(feedback_events.id) AS feedback_count
            FROM article_drafts
            JOIN feedback_events ON feedback_events.article_id = article_drafts.id
            WHERE {' AND '.join(clauses)}
            GROUP BY article_drafts.id
            ORDER BY feedback_count DESC, article_drafts.published_at DESC, article_drafts.created_at DESC
            LIMIT ?
        """
        params.append(limit)
        categories: dict[str, int] = {}
        tags: dict[str, int] = {}
        sources: dict[str, int] = {}
        examples: list[dict[str, Any]] = []
        total_feedback = 0
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        for row in rows:
            draft = self._row_to_draft(row)
            count = int(row["feedback_count"] or 0)
            total_feedback += count
            if draft.category_primary:
                categories[draft.category_primary] = categories.get(draft.category_primary, 0) + count
            for tag in draft.tags:
                tags[tag] = tags.get(tag, 0) + count
            if draft.source_name:
                sources[draft.source_name] = sources.get(draft.source_name, 0) + count
            examples.append(
                {
                    "title": draft.title_edited or draft.title_original,
                    "category": draft.category_primary,
                    "tags": draft.tags,
                    "source": draft.source_name,
                    "interested_count": count,
                }
            )

        def top_values(values: dict[str, int]) -> dict[str, int]:
            return dict(sorted(values.items(), key=lambda item: (-item[1], item[0].casefold()))[:10])

        return {
            "total_feedback": total_feedback,
            "categories": top_values(categories),
            "tags": top_values(tags),
            "sources": top_values(sources),
            "examples": examples[:10],
        }

    def start_pipeline_run(
        self, *, topic: str, cadence: str, period: str, feedback_lookback_weeks: int,
        feedback_window_start: str, feedback_window_end: str, feedback_profile_hash: str,
    ) -> str:
        run_id = str(uuid.uuid4())
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO pipeline_runs(id, topic, cadence, period, status,
                   feedback_lookback_weeks, feedback_window_start, feedback_window_end,
                   feedback_profile_hash, started_at) VALUES(?, ?, ?, ?, 'running', ?, ?, ?, ?, ?)""",
                (run_id, topic, cadence, period, feedback_lookback_weeks, feedback_window_start,
                 feedback_window_end, feedback_profile_hash, utc_now()),
            )
        return run_id

    def finish_pipeline_run(self, run_id: str, *, status: str, audit: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE pipeline_runs SET status = ?, audit_json = ?, finished_at = ? WHERE id = ?",
                (status, stable_json(audit), utc_now(), run_id),
            )

    def completed_pipeline_run_count(self, *, topic: str, cadence: str) -> int:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) AS count FROM pipeline_runs
                   WHERE topic = ? AND cadence = ? AND status = 'complete'
                   AND audit_json LIKE '%\"master\"%'""",
                (topic, cadence),
            ).fetchone()
        return int(row["count"] if row else 0)

    def record_pipeline_candidates(self, run_id: str, phase: str, candidates: list[dict[str, Any]]) -> int:
        inserted = 0
        with self.connect() as conn:
            for candidate in candidates:
                url = canonicalize_url(str(candidate.get("url") or ""))
                title = str(candidate.get("title") or "").strip()
                event_hash = sha256_text(str(candidate.get("duplicate_key") or "").strip().casefold() or url or normalize_title(title))
                cursor = conn.execute(
                    """INSERT OR REPLACE INTO pipeline_candidates(
                       id, run_id, phase, canonical_url, event_hash, title,
                       discovery_modes_json, payload_json, master_selected, created_at)
                       VALUES(COALESCE((SELECT id FROM pipeline_candidates WHERE run_id=? AND phase=? AND event_hash=?), ?), ?, ?, ?, ?, ?, ?, ?,
                       COALESCE((SELECT master_selected FROM pipeline_candidates WHERE run_id=? AND phase=? AND event_hash=?), 0), ?)""",
                    (run_id, phase, event_hash, str(uuid.uuid4()), run_id, phase, url, event_hash, title,
                     stable_json(candidate.get("discovery_modes") or []), stable_json(candidate),
                     run_id, phase, event_hash, utc_now()),
                )
                inserted += int(cursor.rowcount > 0)
        return inserted

    def mark_master_selected(self, run_id: str, items: list[dict[str, Any]]) -> int:
        selected = 0
        with self.connect() as conn:
            for item in items:
                url = canonicalize_url(str(item.get("url") or ""))
                title = normalize_title(str(item.get("title") or ""))
                rows = conn.execute("SELECT id, canonical_url, title FROM pipeline_candidates WHERE run_id = ?", (run_id,)).fetchall()
                for row in rows:
                    if (url and row["canonical_url"] == url) or title_similarity(title, str(row["title"])) >= 0.82:
                        conn.execute("UPDATE pipeline_candidates SET master_selected = 1 WHERE id = ?", (row["id"],))
                        selected += 1
        return selected

    def record_editorial_judgment(
        self, *, decision: str, reviewer_user_id: str, reason_code: str = "",
        reason_codes: list[str] | tuple[str, ...] | None = None,
        article_id: str | None = None, candidate_id: str | None = None,
        topic: str = "", cadence: str = "", canonical_url: str = "", title: str = "",
        phase: str = "", note: str = "", organization: str = "", domain: str = "",
    ) -> str:
        if decision not in EDITORIAL_DECISIONS:
            raise ValueError(f"Unsupported editorial decision: {decision}")
        codes = validate_editorial_reasons(reason_codes if reason_codes is not None else [reason_code], note)
        reason_code = codes[0]
        if article_id:
            draft = self.get_draft(article_id)
            if draft is None:
                raise KeyError(f"Draft not found: {article_id}")
            topic, cadence = draft.topic, draft.cadence
            canonical_url = draft.canonical_url
            title = draft.title_edited or draft.title_original
            phase = phase or str(draft.source_payload.get("origin_phase") or "")
        if not topic or not cadence or not title:
            raise ValueError("topic, cadence, and title are required")
        judgment_id = str(uuid.uuid4())
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO editorial_judgments(id, article_id, candidate_id, topic, cadence,
                   canonical_url, title, phase, decision, reason_code, note, organization, domain,
                   reviewer_user_id, created_at, reason_codes_json) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (judgment_id, article_id, candidate_id, topic, cadence, canonicalize_url(canonical_url),
                 title, phase or None, decision, reason_code, note or None, organization or None,
                 domain or None, reviewer_user_id, utc_now(), stable_json(list(codes))),
            )
        return judgment_id

    def weekly_editorial_examples(
        self, *, topic: str, reviewer_user_ids: frozenset[str], lookback_weeks: int,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        reviewer_ids = sorted(reviewer_user_ids - {"system"})
        if not reviewer_ids:
            return []
        if lookback_weeks < 1:
            raise ValueError("lookback_weeks must be 1 or greater")
        end = (now or datetime.now(UTC)).astimezone(UTC)
        start = end - timedelta(weeks=lookback_weeks)
        params = (topic, start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds"), *reviewer_ids)
        placeholders = ", ".join("?" for _ in reviewer_ids)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT j.id AS example_id, COALESCE(d.canonical_url, NULLIF(j.canonical_url, ''), j.title) AS article,
                       j.title, d.category_primary, d.source_name, j.decision, j.reason_codes_json, j.reason_code,
                       j.created_at AS decided_at, j.rowid AS sequence,
                       'judgment' AS record_type, j.cadence, NULL AS snapshot
                FROM editorial_judgments AS j
                LEFT JOIN article_drafts AS d ON d.id = j.article_id
                WHERE j.topic = ? AND j.cadence = 'weekly' AND j.created_at BETWEEN ? AND ?
                  AND j.reviewer_user_id IN ({placeholders})
                  AND j.decision IN ('accepted', 'excluded', 'delivery_cancelled')
                  AND (j.decision <> 'accepted' OR COALESCE(d.publish_type, '') <> 'breaking')
                UNION ALL
                SELECT a.id, d.canonical_url, COALESCE(NULLIF(d.title_edited, ''), d.title_original),
                       d.category_primary, d.source_name,
                       CASE a.action_type
                           WHEN 'approve_weekly' THEN 'accepted'
                           WHEN 'ready_go' THEN 'accepted'
                           WHEN 'hold' THEN 'held'
                           WHEN 'reject' THEN 'excluded'
                           ELSE 'delivery_cancelled'
                       END,
                       '[]', '', a.created_at, a.rowid, 'action', d.cadence, COALESCE(a.after_json, a.before_json)
                FROM review_actions AS a
                JOIN article_drafts AS d ON d.id = a.article_id
                WHERE d.topic = ? AND a.created_at BETWEEN ? AND ?
                  AND a.reviewer_user_id IN ({placeholders})
                  AND a.action_type IN ('approve_weekly', 'ready_go', 'hold', 'reject', 'cancel_weekly', 'cancel_publish')
                ORDER BY decided_at DESC, sequence DESC
                """,
                (*params, *params),
            ).fetchall()

        latest_by_article: dict[str, dict[str, sqlite3.Row]] = {}
        for row in rows:
            if row["record_type"] == "action":
                try:
                    snapshot = json.loads(row["snapshot"] or "{}")
                except json.JSONDecodeError:
                    snapshot = {}
                recorded_cadence = snapshot.get("cadence") if isinstance(snapshot, dict) else None
                if (recorded_cadence or row["cadence"]) != "weekly":
                    continue
            latest_by_article.setdefault(row["article"], {}).setdefault(row["record_type"], row)
        examples: list[dict[str, Any]] = []
        for latest in list(latest_by_article.values())[:30]:
            action = latest.get("action")
            judgment = latest.get("judgment")
            decision = action if action is not None else latest["judgment"]
            if judgment is not None and action is not None:
                matching = action["decision"] == judgment["decision"] or (
                    action["decision"] == "held" and judgment["decision"] == "excluded"
                )
                if judgment["decided_at"] > action["decided_at"] or (
                    judgment["decided_at"] == action["decided_at"] and matching
                ):
                    decision = judgment
            outcome = decision["decision"]
            if (
                outcome == "excluded"
                and action is not None and action["decision"] == "held"
                and action["decided_at"] == decision["decided_at"]
            ):
                outcome = "held"
            reason_codes = json.loads(decision["reason_codes_json"])
            if not reason_codes and decision["reason_code"]:
                reason_codes = [decision["reason_code"]]
            examples.append({
                "id": decision["example_id"], "title": decision["title"], "decision": outcome,
                "category": decision["category_primary"] or "", "source": decision["source_name"] or "",
                "reason_codes": reason_codes,
            })
        return examples

    def editorial_feedback_profile(
        self, *, topic: str, cadence: str, lookback_weeks: int, now: datetime | None = None,
    ) -> dict[str, Any]:
        if lookback_weeks < 1:
            raise ValueError("lookback_weeks must be 1 or greater")
        window_end = (now or datetime.now(UTC)).astimezone(UTC)
        window_start = window_end - timedelta(weeks=lookback_weeks)
        with self.connect() as conn:
            raw_rows = conn.execute(
                """SELECT * FROM editorial_judgments WHERE topic = ? AND cadence = ?
                   AND created_at >= ? AND created_at <= ? ORDER BY created_at DESC, rowid DESC""",
                (topic, cadence, window_start.isoformat(timespec="seconds"), window_end.isoformat(timespec="seconds")),
            ).fetchall()
        seen_items: set[str] = set()
        rows: list[sqlite3.Row] = []
        for row in raw_rows:
            identity = str(row["article_id"] or row["canonical_url"] or row["title"])
            if identity in seen_items:
                continue
            seen_items.add(identity)
            rows.append(row)
        decisions: dict[str, int] = {}
        reasons: dict[str, int] = {}
        reasons_by_decision: dict[str, dict[str, int]] = {}
        positive_terms: set[str] = set()
        dynamic_watchlist: set[str] = set()
        dynamic_watchlist_by_phase: dict[str, set[str]] = {}
        examples: list[dict[str, Any]] = []
        for row in rows:
            decisions[row["decision"]] = decisions.get(row["decision"], 0) + 1
            codes = json.loads(row["reason_codes_json"]) or [row["reason_code"]]
            decision_reasons = reasons_by_decision.setdefault(str(row["decision"]), {})
            for code in codes:
                reasons[code] = reasons.get(code, 0) + 1
                decision_reasons[code] = decision_reasons.get(code, 0) + 1
            if row["decision"] in {"accepted", "missed"} and row["phase"] in {"phase_4", "phase_4_papers"}:
                positive_terms.update(normalize_title(str(row["title"])).split())
            if row["decision"] == "missed":
                values = {value for value in (row["organization"], row["domain"]) if value}
                dynamic_watchlist.update(values)
                if row["phase"]:
                    dynamic_watchlist_by_phase.setdefault(str(row["phase"]), set()).update(values)
            examples.append({"title": str(row["title"]), "decision": str(row["decision"]), "reason_code": str(row["reason_code"]), "reason_codes": codes, "phase": str(row["phase"] or "")})
        return {
            "lookback_weeks": lookback_weeks,
            "window_start": window_start.isoformat(timespec="seconds"),
            "window_end": window_end.isoformat(timespec="seconds"),
            "judgment_count": len(rows), "decisions": decisions, "reason_codes": reasons,
            "reason_codes_by_decision": reasons_by_decision,
            "dynamic_watchlist": sorted(dynamic_watchlist),
            "dynamic_watchlist_by_phase": {key: sorted(value) for key, value in dynamic_watchlist_by_phase.items()},
            "positive_terms": sorted(positive_terms)[:50],
            "examples": examples[:30],
        }

    def editorial_discovery_metrics(
        self, *, topic: str, cadence: str, window_start: str, window_end: str,
    ) -> dict[str, Any]:
        with self.connect() as conn:
            judgments = conn.execute(
                """SELECT * FROM editorial_judgments WHERE topic = ? AND cadence = ?
                   AND created_at >= ? AND created_at <= ? ORDER BY created_at DESC""",
                (topic, cadence, window_start, window_end),
            ).fetchall()
            candidates = conn.execute(
                """SELECT pipeline_candidates.*, pipeline_runs.started_at
                   FROM pipeline_candidates JOIN pipeline_runs ON pipeline_runs.id = pipeline_candidates.run_id
                   WHERE pipeline_runs.topic = ? AND pipeline_runs.cadence = ?""",
                (topic, cadence),
            ).fetchall()
            published_urls = {
                str(row["canonical_url"])
                for row in conn.execute("SELECT canonical_url FROM article_drafts WHERE topic = ? AND cadence = ? AND status = 'published'", (topic, cadence)).fetchall()
            }
        unique_judgments: list[sqlite3.Row] = []
        seen_judgments: set[str] = set()
        for row in judgments:
            identity = str(row["article_id"] or row["canonical_url"] or row["title"])
            if identity not in seen_judgments:
                seen_judgments.add(identity)
                unique_judgments.append(row)
        judgments = unique_judgments
        accepted = {"structured": 0, "api": 0, "broad": 0, "feed": 0}
        delivered = {"structured": 0, "api": 0, "broad": 0, "feed": 0}
        phase5_human = 0
        missed = [row for row in judgments if row["decision"] == "missed"]
        recovered = 0
        for judgment in judgments:
            if judgment["decision"] != "accepted":
                continue
            matching = [row for row in candidates if judgment["canonical_url"] and row["canonical_url"] == judgment["canonical_url"]]
            modes = {mode for row in matching for mode in json.loads(row["discovery_modes_json"] or "[]")}
            for mode in modes:
                if mode in accepted:
                    accepted[mode] += 1
                    if judgment["canonical_url"] in published_urls:
                        delivered[mode] += 1
            if any(row["phase"] == "phase_5_cross_phase_broad_sweep" for row in matching):
                phase5_human += 1
        for judgment in missed:
            if any(
                row["canonical_url"] == judgment["canonical_url"] and row["started_at"] >= judgment["created_at"]
                for row in candidates
            ):
                recovered += 1
        return {
            "human_accepted_by_lane": accepted,
            "human_delivered_by_lane": delivered,
            "missed_item_count": len(missed),
            "missed_item_recovered_count": recovered,
            "missed_item_recovery_rate": recovered / len(missed) if missed else None,
            "phase_5_human_accepted_count": phase5_human,
        }

    def list_drafts_by_status(
        self,
        status: str,
        *,
        topic: str | None = None,
        cadence: str | None = None,
        limit: int | None = None,
    ) -> list[ArticleDraft]:
        clauses = ["status = ?"]
        params: list[Any] = [status]
        if topic:
            clauses.append("topic = ?")
            params.append(topic)
        if cadence:
            clauses.append("cadence = ?")
            params.append(cadence)
        sql = f"""
            SELECT * FROM article_drafts
            WHERE {' AND '.join(clauses)}
            ORDER BY importance_score DESC, created_at ASC
        """
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_draft(row) for row in rows]

    def list_recent_cancelled_weekly(self, limit: int | None = None) -> list[ArticleDraft]:
        sql = """
            SELECT DISTINCT article_drafts.*
            FROM article_drafts
            JOIN review_actions ON review_actions.article_id = article_drafts.id
            WHERE review_actions.action_type IN ('cancel_weekly', 'cancel_publish')
            ORDER BY review_actions.created_at DESC
        """
        params: list[Any] = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_draft(row) for row in rows]

    def table_counts(self) -> dict[str, int]:
        tables = [
            "article_drafts",
            "review_actions",
            "feedback_events",
            "delivery_events",
            "notification_runs",
            "notification_messages",
        ]
        with self.connect() as conn:
            return {
                table: int(conn.execute(f"SELECT COUNT(*) AS count FROM {table}").fetchone()["count"])
                for table in tables
            }

    def list_weekly_queue(self, topic: str, cadence: str, limit: int = 20) -> list[ArticleDraft]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM article_drafts WHERE topic = ? AND cadence = ? "
                "AND status IN ('approved_weekly', 'ready_weekly', 'final_ready') "
                "ORDER BY importance_score DESC, created_at ASC LIMIT ?",
                (topic, cadence, limit),
            ).fetchall()
        return [self._row_to_draft(row) for row in rows]

    def list_approved_weekly(self, topic: str, cadence: str, limit: int | None = None) -> list[ArticleDraft]:
        sql = """
            SELECT * FROM article_drafts
            WHERE topic = ? AND cadence = ? AND status = 'approved_weekly'
            ORDER BY importance_score DESC, created_at ASC
        """
        params: list[Any] = [topic, cadence]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_draft(row) for row in rows]

    def list_ready_weekly(self, topic: str, cadence: str, limit: int | None = None) -> list[ArticleDraft]:
        sql = """
            SELECT * FROM article_drafts
            WHERE topic = ? AND cadence = ? AND status = 'ready_weekly'
            ORDER BY importance_score DESC, created_at ASC
        """
        params: list[Any] = [topic, cadence]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_draft(row) for row in rows]

    def list_ready_weekly_batch(self, topic: str, cadence: str, scheduled_at: str, limit: int | None = None) -> list[ArticleDraft]:
        sql = """
            SELECT * FROM article_drafts
            WHERE topic = ? AND cadence = ? AND status = 'ready_weekly'
              AND COALESCE(scheduled_at, '') = ?
            ORDER BY importance_score DESC, created_at ASC
        """
        params: list[Any] = [topic, cadence, scheduled_at or ""]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_draft(row) for row in rows]

    def prepare_single_stage_weekly(self, topic: str, cadence: str) -> list[ArticleDraft]:
        """Include approvals made before switching modes without another review."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT * FROM article_drafts WHERE topic = ? AND cadence = ? "
                "AND status IN ('approved_weekly', 'ready_weekly')",
                (topic, cadence),
            ).fetchall()
            for row in rows:
                before = self._row_to_draft(row)
                conn.execute(
                    "UPDATE article_drafts SET status = 'final_ready', publish_type = 'weekly', updated_at = ? WHERE id = ?",
                    (utc_now(), before.id),
                )
                after = self._row_to_draft(conn.execute("SELECT * FROM article_drafts WHERE id = ?", (before.id,)).fetchone())
                conn.execute(
                    "INSERT INTO review_actions(id, article_id, reviewer_user_id, action_type, before_json, after_json, created_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (str(uuid.uuid4()), before.id, "system", "single_stage_prepare", stable_json(before.to_dict()), stable_json(after.to_dict()), utc_now()),
                )
        return self.list_final_ready_weekly(topic, cadence)

    def list_final_ready_weekly(self, topic: str, cadence: str, limit: int | None = None) -> list[ArticleDraft]:
        sql = """
            SELECT * FROM article_drafts
            WHERE topic = ? AND cadence = ? AND status = 'final_ready'
            ORDER BY importance_score DESC, created_at ASC
        """
        params: list[Any] = [topic, cadence]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_draft(row) for row in rows]

    def list_final_ready_weekly_batch(
        self,
        topic: str,
        cadence: str,
        scheduled_at: str,
        limit: int | None = None,
    ) -> list[ArticleDraft]:
        sql = """
            SELECT * FROM article_drafts
            WHERE topic = ? AND cadence = ? AND status = 'final_ready'
              AND COALESCE(scheduled_at, '') = ?
            ORDER BY importance_score DESC, created_at ASC
        """
        params: list[Any] = [topic, cadence, scheduled_at or ""]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_draft(row) for row in rows]

    def record_delivery_event(
        self,
        *,
        article_id: str,
        topic: str,
        cadence: str,
        publish_type: str,
        destination: str,
        status: str,
        message_text: str,
        discord_channel_id: str | None = None,
        discord_message_id: str | None = None,
        error_message: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO delivery_events(
                    id, article_id, topic, cadence, publish_type, destination,
                    status, discord_channel_id, discord_message_id, message_text,
                    error_message, created_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    article_id,
                    topic,
                    cadence,
                    publish_type,
                    destination,
                    status,
                    discord_channel_id,
                    discord_message_id,
                    message_text,
                    error_message,
                    utc_now(),
                ),
            )

    def start_run(
        self,
        *,
        topic: str,
        cadence: str,
        destination: str,
        input_hash: str,
        item_count: int,
        dry_run: bool,
    ) -> str:
        run_id = str(uuid.uuid4())
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO notification_runs(
                    id, topic, cadence, destination, status, input_hash, item_count, dry_run, started_at
                )
                VALUES(?, ?, ?, ?, 'running', ?, ?, ?, ?)
                """,
                (run_id, topic, cadence, destination, input_hash, item_count, int(dry_run), utc_now()),
            )
        return run_id

    def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        sent_count: int,
        skipped_count: int,
        error_message: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE notification_runs
                SET status = ?, sent_count = ?, skipped_count = ?, error_message = ?, finished_at = ?
                WHERE id = ?
                """,
                (status, sent_count, skipped_count, error_message, utc_now(), run_id),
            )

    def find_duplicate_reason(self, topic: str, item: NewsItem, similarity_threshold: float = 0.8) -> str | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT title FROM notified_items
                WHERE topic = ? AND (canonical_url = ? OR event_hash = ?)
                LIMIT 1
                """,
                (topic, item.canonical_url, item.event_hash),
            ).fetchone()
            if row:
                return "same_url_or_event"

            rows = conn.execute(
                """
                SELECT title FROM notified_items
                WHERE topic = ?
                ORDER BY last_notified_at DESC
                LIMIT 250
                """,
                (topic,),
            ).fetchall()
        for row in rows:
            if title_similarity(item.title, row["title"]) >= similarity_threshold:
                return "near_duplicate_headline"
        return None

    def record_item(self, run_id: str, topic: str, item: NewsItem) -> str:
        item_id = str(uuid.uuid4())
        now = utc_now()
        payload_json = stable_json(item.raw or {})
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO notified_items(
                    id, topic, canonical_url, event_hash, title, source,
                    first_seen_at, last_notified_at, last_run_id, payload_json
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    topic,
                    item.canonical_url,
                    item.event_hash,
                    item.title,
                    item.source,
                    now,
                    now,
                    run_id,
                    payload_json,
                ),
            )
            row = conn.execute(
                """
                SELECT id FROM notified_items
                WHERE topic = ? AND (canonical_url = ? OR event_hash = ?)
                LIMIT 1
                """,
                (topic, item.canonical_url, item.event_hash),
            ).fetchone()
            return str(row["id"])

    def record_message(
        self,
        *,
        run_id: str,
        item_id: str | None,
        topic: str,
        destination: str,
        status: str,
        message_text: str,
        response_code: int | None = None,
        response_body: str | None = None,
        error_message: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO notification_messages(
                    id, run_id, item_id, topic, destination, status,
                    response_code, response_body, message_text, error_message, sent_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    run_id,
                    item_id,
                    topic,
                    destination,
                    status,
                    response_code,
                    response_body,
                    message_text,
                    error_message,
                    utc_now(),
                ),
            )
