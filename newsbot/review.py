from __future__ import annotations

import re
from dataclasses import dataclass

from .models import ArticleDraft, sha256_text, stable_json


VALID_REVIEW_ACTIONS = {
    "weekly",
    "publish_weekly",
    "publish_digest",
    "reorder_digest",
    "ready_go",
    "edit",
    "rewrite",
    "preview_digest",
    "breaking",
    "breaking_confirm",
    "check_source",
    "cancel_weekly",
    "priority_top",
    "priority_up",
    "priority_down",
    "cancel_publish",
    "hold",
    "reject",
}
VALID_FEEDBACK_ACTIONS = {"interested"}
DIGEST_PREVIEW_HASH_LENGTH = 24


@dataclass(frozen=True)
class ParsedCustomId:
    scope: str
    action: str
    article_id: str
    preview_hash: str | None = None


def build_review_custom_id(action: str, article_id: str, *, preview_hash: str | None = None) -> str:
    if action not in VALID_REVIEW_ACTIONS:
        raise ValueError(f"Unsupported review action: {action}")
    custom_id = f"nb:review:{action}:{article_id}"
    if preview_hash is not None:
        if action != "publish_digest" or not _valid_preview_hash(preview_hash):
            raise ValueError("Only Publish Digest can include a digest preview hash")
        custom_id += f":{preview_hash}"
    return custom_id


def build_feedback_custom_id(action: str, article_id: str) -> str:
    if action not in VALID_FEEDBACK_ACTIONS:
        raise ValueError(f"Unsupported feedback action: {action}")
    return f"nb:feedback:{action}:{article_id}"


def parse_custom_id(value: str) -> ParsedCustomId:
    parts = (value or "").split(":")
    if len(parts) not in {4, 5} or parts[0] != "nb" or not parts[3]:
        raise ValueError(f"Invalid custom_id: {value}")
    scope = parts[1]
    action = parts[2]
    article_id = parts[3]
    if len(parts) == 5:
        preview_hash = parts[4]
        if scope == "review" and action == "publish_digest" and _valid_preview_hash(preview_hash):
            return ParsedCustomId(scope, action, article_id, preview_hash)
        raise ValueError(f"Invalid custom_id: {value}")
    if scope == "review" and action in VALID_REVIEW_ACTIONS:
        return ParsedCustomId(scope=scope, action=action, article_id=article_id)
    if scope == "feedback" and action in VALID_FEEDBACK_ACTIONS:
        return ParsedCustomId(scope=scope, action=action, article_id=article_id)
    raise ValueError(f"Invalid custom_id: {value}")


def _valid_preview_hash(value: str) -> bool:
    return re.fullmatch(rf"[0-9a-f]{{{DIGEST_PREVIEW_HASH_LENGTH}}}", value) is not None


def digest_preview_hash(drafts: list[ArticleDraft]) -> str:
    """Identify membership independently of digest ordering."""
    article_ids = sorted(draft.id for draft in drafts)
    return sha256_text(stable_json(article_ids))[:DIGEST_PREVIEW_HASH_LENGTH]


def review_components(
    article_id: str,
    *,
    include_cancel: bool = False,
    exclude: set[str] | None = None,
) -> list[dict[str, object]]:
    excluded = exclude or set()
    actions: list[tuple[str, int, str]] = []
    if include_cancel:
        actions.append(("cancel_weekly", 4, "Cancel Weekly"))
    elif "weekly" not in excluded:
        actions.append(("weekly", 3, "Approve Weekly"))
    actions.extend(
        [
            ("edit", 2, "Edit Draft"),
            ("rewrite", 2, "Rewrite Draft"),
            ("check_source", 2, "Check Source"),
            ("breaking", 4, "Publish Breaking"),
            ("hold", 2, "Hold"),
            ("reject", 4, "Reject"),
        ]
    )
    return _review_button_rows(article_id, [item for item in actions if item[0] not in excluded])


def _review_button_rows(article_id: str, actions: list[tuple[str, int, str]]) -> list[dict[str, object]]:
    components = [
        {
            "type": 2,
            "style": style,
            "label": label,
            "custom_id": build_review_custom_id(action, article_id),
        }
        for action, style, label in actions
    ]
    return [
        {
            "type": 1,
            "components": components[:5],
        },
        {
            "type": 1,
            "components": components[5:],
        },
    ] if len(components) > 5 else [{"type": 1, "components": components}]


def final_weekly_components(article_id: str) -> list[dict[str, object]]:
    return _review_button_rows(article_id, [
        ("ready_go", 3, "Publish"),
        ("edit", 2, "Edit Draft"),
        ("rewrite", 2, "Rewrite Draft"),
        ("cancel_publish", 4, "Cancel"),
    ])


def final_selected_actions(*, single_stage: bool) -> list[tuple[str, int, str]]:
    actions = [
        ("edit", 2, "Edit Draft"),
        ("rewrite", 2, "Rewrite Draft"),
        ("cancel_publish", 4, "Cancel"),
    ]
    if single_stage:
        actions.insert(0, ("preview_digest", 3, "Preview Digest"))
    return actions


def final_selected_components(article_id: str, *, single_stage: bool) -> list[dict[str, object]]:
    return _review_button_rows(article_id, final_selected_actions(single_stage=single_stage))


def final_digest_components(article_id: str, *, preview_hash: str | None = None) -> list[dict[str, object]]:
    return [
        {
            "type": 1,
            "components": [
                {
                    "type": 2,
                    "style": 1,
                    "label": "Reorder",
                    "custom_id": build_review_custom_id("reorder_digest", article_id),
                },
                {
                    "type": 2,
                    "style": 3,
                    "label": "Publish Digest",
                    "custom_id": build_review_custom_id("publish_digest", article_id, preview_hash=preview_hash),
                }
            ],
        }
    ]


def weekly_batches(drafts: list[ArticleDraft]) -> list[list[ArticleDraft]]:
    """Keep each preview consistent with the schedule-scoped publish operation."""
    batches: dict[str, list[ArticleDraft]] = {}
    for draft in drafts:
        batches.setdefault(draft.scheduled_at, []).append(draft)
    return list(batches.values())
