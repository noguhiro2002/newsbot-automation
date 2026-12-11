import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from newsbot.db import NewsbotStore
from newsbot.models import NewsItem
from newsbot.weekly_approval import WeeklyApproval, select_weekly_approvals


class WeeklyApprovalTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = NewsbotStore(Path(directory.name) / "newsbot.sqlite")
        self.store.init()

    def add_draft(self, name, *, topic="lab_automation", cadence="weekly"):
        draft, _ = self.store.create_or_update_draft_from_item(
            topic, cadence, NewsItem(title=name, url=f"https://example.com/{name}", summary="News body", raw={}),
        )
        return draft

    def test_history_uses_latest_human_decisions_and_legacy_actions(self):
        now = datetime(2026, 12, 11, tzinfo=UTC)
        with patch("newsbot.db.utc_now", return_value=now.isoformat()):
            legacy = self.add_draft("legacy")
            self.store.set_draft_status(legacy.id, "final_ready", "reviewer")
            cancelled = self.add_draft("cancelled")
            self.store.record_editorial_judgment(
                article_id=cancelled.id, decision="accepted", reason_code="high_impact", reviewer_user_id="reviewer",
            )
            self.store.record_review_action(cancelled.id, "reviewer", "cancel_weekly")
            hold = self.add_draft("held")
            self.store.set_draft_status(hold.id, "held", "reviewer")
            self.store.record_editorial_judgment(
                article_id=hold.id, decision="excluded", reason_code="defer", reviewer_user_id="reviewer",
            )
            rejected = self.add_draft("rejected")
            self.store.set_draft_status(rejected.id, "rejected", "reviewer")
            accepted = self.add_draft("accepted")
            example = self.store.record_editorial_judgment(
                article_id=accepted.id, decision="accepted", reason_code="other",
                reviewer_user_id="reviewer", note="Private feedback note",
            )
            auto = self.add_draft("auto")
            self.store.approve_weekly_automatically(
                auto, single_stage=True, scheduled_at="batch", example_id=example, reason_codes=("high_impact",),
            )
            self.store.set_draft_status(self.add_draft("other-reviewer").id, "final_ready", "other-reviewer")
            self.store.set_draft_status(self.add_draft("system").id, "final_ready", "system")
            self.store.set_draft_status(self.add_draft("other-topic", topic="stock_news").id, "final_ready", "reviewer")
            daily = self.add_draft("daily", cadence="daily")
            self.store.set_draft_status(daily.id, "final_ready", "reviewer")
            with self.store.connect() as conn:
                conn.execute("UPDATE article_drafts SET cadence = 'weekly' WHERE id = ?", (daily.id,))
                conn.execute("UPDATE editorial_judgments SET reason_codes_json = '[]' WHERE id = ?", (example,))
        with patch("newsbot.db.utc_now", return_value=(now - timedelta(weeks=13)).isoformat()):
            self.store.set_draft_status(self.add_draft("too-old").id, "final_ready", "reviewer")

        examples = self.store.weekly_editorial_examples(
            topic="lab_automation", reviewer_user_ids=frozenset({"reviewer", "system"}), lookback_weeks=12, now=now,
        )
        by_title = {item["title"]: item for item in examples}
        self.assertEqual({key: row["decision"] for key, row in by_title.items()}, {
            "legacy": "accepted", "cancelled": "delivery_cancelled", "held": "held",
            "rejected": "excluded", "accepted": "accepted",
        })
        self.assertEqual(by_title["legacy"]["reason_codes"], [])
        self.assertEqual(by_title["accepted"]["id"], example)
        self.assertEqual(by_title["accepted"]["reason_codes"], ["other"])
        self.assertNotIn("Private feedback note", json.dumps(examples))

    def test_approval_is_atomic_and_rechecks_the_candidate(self):
        draft = self.add_draft("candidate")
        args = dict(single_stage=True, scheduled_at="batch", example_id="example", reason_codes=("politics",))
        with patch.object(self.store, "_insert_review_action", side_effect=sqlite3.IntegrityError("audit failed")):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.approve_weekly_automatically(draft, **args)
        self.assertEqual(self.store.get_draft(draft.id), draft)
        self.assertTrue(self.store.approve_weekly_automatically(draft, **args))
        self.assertFalse(self.store.approve_weekly_automatically(draft, **args))
        self.store.set_draft_status(draft.id, "pending", "reviewer")
        self.store.record_review_action(draft.id, "reviewer", "cancel_publish")
        self.assertFalse(self.store.unreviewed_weekly_drafts([draft.id]))

        changed = self.add_draft("changed")
        self.store.update_draft_text(changed.id, "New title", "New body", "reviewer")
        self.assertFalse(self.store.approve_weekly_automatically(changed, **args))
        self.assertEqual(self.store.get_draft(changed.id).status, "pending")

    def test_codex_approval_references_the_given_example_and_uses_filtered_environment(self):
        draft = self.add_draft("candidate")
        examples = [{"id": "example", "title": "Past story", "decision": "accepted", "reason_codes": ["high_impact"]}]
        approval = {"draft_id": draft.id, "example_id": "example", "reason_codes": ["company_news", "politics"]}

        def fake_run(command, **kwargs):
            Path(command[command.index("--output-last-message") + 1]).write_text(
                json.dumps({"approvals": [approval]}), encoding="utf-8",
            )
            return subprocess.CompletedProcess(command, 0)

        env = {"DISCORD_BOT_TOKEN": "secret", "NEWSBOT_CODEX_MODEL": "test-model"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch("newsbot.weekly_approval.subprocess.run", side_effect=fake_run) as run,
        ):
            self.assertEqual(select_weekly_approvals([draft], examples), {
                draft.id: WeeklyApproval("example", ("politics", "company_news")),
            })
        self.assertIn("test-model", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["timeout"], 600)
        self.assertNotIn("DISCORD_BOT_TOKEN", run.call_args.kwargs["env"])
        self.assertIn("Past story", run.call_args.kwargs["input"])

    def test_missing_accepted_history_skips_codex_and_invalid_result_rejects_the_batch(self):
        first, second = self.add_draft("first"), self.add_draft("second")
        examples = [{"id": "example", "decision": "accepted"}, {"id": "negative", "decision": "excluded"}]
        first_approval = {"draft_id": first.id, "example_id": "example", "reason_codes": ["high_impact"]}
        second_approval = {**first_approval, "draft_id": second.id}
        with patch("newsbot.weekly_approval.subprocess.run") as run:
            self.assertEqual(select_weekly_approvals([first, second], examples[1:]), {})
            run.assert_not_called()

        for invalid in (
            {"draft_id": "unknown"}, {"draft_id": first.id}, {"example_id": "negative"}, {"reason_codes": ["other"]},
        ):
            with self.subTest(invalid=invalid):
                def fake_run(command, **kwargs):
                    Path(command[command.index("--output-last-message") + 1]).write_text(
                        json.dumps({"approvals": [first_approval, {**second_approval, **invalid}]}), encoding="utf-8",
                    )
                    return subprocess.CompletedProcess(command, 0)

                with patch("newsbot.weekly_approval.subprocess.run", side_effect=fake_run):
                    with self.assertRaises(ValueError):
                        select_weekly_approvals([first, second], examples)


if __name__ == "__main__":
    unittest.main()
