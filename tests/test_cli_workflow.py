import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from newsbot import cli
from newsbot.db import NewsbotStore
from newsbot.models import NewsItem
from newsbot.review import parse_custom_id
from newsbot.weekly_approval import WeeklyApproval


class FakeDiscordBotClient:
    instances = []

    def __init__(self, bot_token):
        self.bot_token = bot_token
        self.created_messages = []
        self.edited_messages = []
        FakeDiscordBotClient.instances.append(self)

    def create_message(self, channel_id, content, *, components=None, suppress_embeds=True, nonce=None):
        message_id = f"message-{len(self.created_messages) + 1}"
        self.created_messages.append(
            {
                "channel_id": channel_id,
                "content": content,
                "components": components or [],
                "nonce": nonce,
                "suppress_embeds": suppress_embeds,
            }
        )
        return {"id": message_id}

    def edit_message(self, channel_id, message_id, content, *, components=None):
        self.edited_messages.append({
            "channel_id": channel_id, "message_id": message_id, "content": content, "components": components,
        })


class CliWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.temp_path = Path(self.temp_dir.name)
        self.db_path = self.temp_path / "newsbot.sqlite"
        self.payload_path = self.temp_path / "payload.json"
        self.payload_path.write_text(
            json.dumps(
                {
                    "topic": "lab_automation",
                    "cadence": "weekly",
                    "period": "2026-05-25 to 2026-05-31 (JST)",
                    "items": [
                        {
                            "title": "Automated microscopy workflow improves throughput",
                            "summary": "A sample article for end-to-end CLI workflow testing.",
                            "source": "Example Source",
                            "url": "https://example.com/automation-workflow",
                            "category_primary": "robotics",
                            "tags": ["robotics", "microscopy"],
                            "importance_score": 0.87,
                            "priority": "high",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        FakeDiscordBotClient.instances = []

    def tearDown(self):
        self.temp_dir.cleanup()

    def _run_cli(self, args):
        with patch("newsbot.cli.load_dotenv", lambda path=".env": None):
            return cli.main(args)

    def _rows(self, table):
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            return [dict(row) for row in rows]

    def _seed_weekly_approval(self):
        store = NewsbotStore(self.db_path)
        store.init()
        historical, _ = store.create_or_update_draft_from_item(
            "lab_automation", "weekly",
            NewsItem(title="Past microscopy update", url="https://example.com/history", raw={}),
        )
        store.set_draft_status(historical.id, "published", "reviewer-1", publish_type="weekly")
        example_id = store.record_editorial_judgment(
            article_id=historical.id, decision="accepted", reason_code="high_impact", reviewer_user_id="reviewer-1",
        )
        return store, example_id

    def test_validate_payload_command(self):
        result = self._run_cli(["validate-payload", "--input", str(self.payload_path)])

        self.assertEqual(result, 0)

    def test_submit_review_dry_run_creates_draft_without_discord(self):
        result = self._run_cli(
            [
                "--db",
                str(self.db_path),
                "submit-review",
                "--input",
                str(self.payload_path),
                "--dry-run",
            ]
        )

        self.assertEqual(result, 0)
        drafts = self._rows("article_drafts")
        actions = self._rows("review_actions")
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["status"], "pending")
        self.assertIsNone(drafts[0]["review_message_id"])
        self.assertEqual(actions[0]["action_type"], "submit_review")

    def test_submit_review_live_posts_review_message(self):
        env = {
            "DISCORD_BOT_TOKEN": "fake-token",
            "DISCORD_REVIEW_CHANNEL_ID": "review-channel",
            "DISCORD_PUBLISH_CHANNEL_ID": "publish-channel",
            "DISCORD_REVIEWER_USER_IDS": "reviewer-1",
        }

        with patch.dict(os.environ, env, clear=False), patch("newsbot.cli.DiscordBotClient", FakeDiscordBotClient):
            result = self._run_cli(["--db", str(self.db_path), "submit-review", "--input", str(self.payload_path)])

        self.assertEqual(result, 0)
        self.assertEqual(len(FakeDiscordBotClient.instances), 1)
        self.assertEqual(FakeDiscordBotClient.instances[0].created_messages[0]["channel_id"], "review-channel")
        drafts = self._rows("article_drafts")
        self.assertEqual(drafts[0]["review_channel_id"], "review-channel")
        self.assertEqual(drafts[0]["review_message_id"], "message-1")

    def test_submit_review_retries_an_automatic_approval_without_approving_twice(self):
        store, example_id = self._seed_weekly_approval()
        env = {
            "DISCORD_BOT_TOKEN": "fake-token", "DISCORD_REVIEW_CHANNEL_ID": "review-channel",
            "DISCORD_REVIEWER_USER_IDS": "reviewer-1", "NEWSBOT_AUTO_APPROVE_WEEKLY": "true",
            "NEWSBOT_WEEKLY_REVIEW_MODE": "single_stage",
        }
        args = ["--db", str(self.db_path), "submit-review", "--input", str(self.payload_path)]
        payload = json.loads(self.payload_path.read_text(encoding="utf-8"))
        payload["items"].append({
            "title": "Candidate for manual review", "summary": "Unrelated news",
            "url": "https://example.com/uncertain",
        })
        self.payload_path.write_text(json.dumps(payload), encoding="utf-8")

        def select_approval(drafts, examples):
            self.assertEqual({example["id"] for example in examples}, {example_id})
            self.assertEqual(len(drafts), 2)
            chosen = next(draft for draft in drafts if "microscopy" in draft.title_original)
            return {chosen.id: WeeklyApproval(example_id, ("high_impact",))}

        with (
            patch.dict(os.environ, env, clear=True),
            patch("newsbot.cli.DiscordBotClient", FakeDiscordBotClient),
            patch("newsbot.cli.select_weekly_approvals", side_effect=select_approval) as select,
        ):
            with patch.object(FakeDiscordBotClient, "create_message", side_effect=OSError("Discord unavailable")):
                self.assertEqual(self._run_cli(args), 1)
            selected = store.list_final_ready_weekly("lab_automation", "weekly")
            self.assertEqual(len(selected), 1)
            self.assertTrue(selected[0].scheduled_at.endswith("08:00 JST"))
            self.assertEqual(selected[0].review_message_id, "")
            select.side_effect = None
            select.return_value = {}
            self.assertEqual(self._run_cli(args), 0)
            self.assertEqual(len(select.call_args.args[0]), 1)
            self.assertNotEqual(select.call_args.args[0][0].id, selected[0].id)

        automatic_actions = [a for a in self._rows("review_actions") if a["action_type"] == "auto_approve_weekly"]
        self.assertEqual(len(automatic_actions), 1)
        self.assertEqual(json.loads(automatic_actions[0]["after_json"])["auto_approval"], {
            "reason_codes": ["high_impact"], "example_id": example_id,
        })
        messages = FakeDiscordBotClient.instances[-1].created_messages
        self.assertEqual({message["channel_id"] for message in messages}, {"review-channel"})
        approved_message, manual_message = messages
        self.assertIn("Auto-approved", approved_message["content"])
        self.assertEqual([button["label"] for button in approved_message["components"][0]["components"]], [
            "Preview Digest", "Edit Draft", "Rewrite Draft", "Cancel",
        ])
        self.assertEqual(manual_message["components"][0]["components"][0]["label"], "Approve Weekly")

    def test_submit_review_falls_back_to_manual_after_a_selection_timeout(self):
        store, _ = self._seed_weekly_approval()
        env = {
            "DISCORD_BOT_TOKEN": "fake-token", "DISCORD_REVIEW_CHANNEL_ID": "review-channel",
            "DISCORD_REVIEWER_USER_IDS": "reviewer-1", "NEWSBOT_AUTO_APPROVE_WEEKLY": "true",
        }
        args = ["--db", str(self.db_path), "submit-review", "--input", str(self.payload_path)]
        with (
            patch.dict(os.environ, env, clear=True),
            patch("newsbot.cli.DiscordBotClient", FakeDiscordBotClient),
            patch("newsbot.weekly_approval.subprocess.run", side_effect=subprocess.TimeoutExpired("codex", 600)) as run,
        ):
            self.assertEqual(self._run_cli(args), 0)
            run.assert_called_once()
        pending = store.list_pending_drafts(topic="lab_automation", cadence="weekly")
        self.assertEqual(len(pending), 1)
        self.assertTrue(pending[0].review_message_id)
        self.assertFalse(store.list_approved_weekly("lab_automation", "weekly"))

    def test_submit_review_refreshes_a_card_if_an_approval_arrives_during_send(self):
        store, example_id = self._seed_weekly_approval()
        env = {
            "DISCORD_BOT_TOKEN": "fake-token", "DISCORD_REVIEW_CHANNEL_ID": "review-channel",
            "NEWSBOT_WEEKLY_REVIEW_MODE": "single_stage",
        }
        create_message = FakeDiscordBotClient.create_message

        def send_with_concurrent_approval(client, *args, **kwargs):
            draft, = store.list_pending_drafts(topic="lab_automation", cadence="weekly")
            self.assertTrue(store.approve_weekly_automatically(
                draft, single_stage=True, scheduled_at="batch", example_id=example_id, reason_codes=("high_impact",),
            ))
            return create_message(client, *args, **kwargs)

        with (
            patch.dict(os.environ, env, clear=True),
            patch("newsbot.cli.DiscordBotClient", FakeDiscordBotClient),
            patch.object(FakeDiscordBotClient, "create_message", send_with_concurrent_approval),
        ):
            self.assertEqual(self._run_cli(["--db", str(self.db_path), "submit-review", "--input", str(self.payload_path)]), 0)
        edited, = FakeDiscordBotClient.instances[-1].edited_messages
        self.assertEqual(edited["message_id"], "message-1")
        self.assertIn("Auto-approved", edited["content"])
        self.assertEqual(edited["components"][0]["components"][0]["label"], "Preview Digest")

    def test_auto_approval_dry_run_and_disabled_mode_skip_codex(self):
        self._seed_weekly_approval()
        env = {
            "DISCORD_BOT_TOKEN": "fake-token", "DISCORD_REVIEW_CHANNEL_ID": "review-channel",
            "DISCORD_REVIEWER_USER_IDS": "reviewer-1", "NEWSBOT_AUTO_APPROVE_WEEKLY": "true",
        }
        args = ["--db", str(self.db_path), "submit-review", "--input", str(self.payload_path)]
        with (
            patch.dict(os.environ, env, clear=True),
            patch("newsbot.cli.DiscordBotClient", FakeDiscordBotClient),
            patch("newsbot.cli.select_weekly_approvals") as select,
        ):
            self.assertEqual(self._run_cli([*args, "--dry-run"]), 0)
            os.environ["NEWSBOT_AUTO_APPROVE_WEEKLY"] = "false"
            self.assertEqual(self._run_cli(args), 0)
            select.assert_not_called()
        self.assertEqual({draft["status"] for draft in self._rows("article_drafts")}, {"published", "pending"})

    def test_legacy_publish_cli_keeps_automatically_approved_items_for_final_review(self):
        store, example_id = self._seed_weekly_approval()
        draft, _ = store.create_or_update_draft_from_item(
            "lab_automation", "weekly",
            NewsItem(title="Automatic candidate", url="https://example.com/automation", raw={}),
        )
        self.assertTrue(store.approve_weekly_automatically(
            draft, single_stage=False, scheduled_at="batch", example_id=example_id, reason_codes=("high_impact",),
        ))
        env = {
            "DISCORD_BOT_TOKEN": "fake-token", "DISCORD_REVIEW_CHANNEL_ID": "review-channel",
            "DISCORD_PUBLISH_CHANNEL_ID": "publish-channel", "NEWSBOT_WEEKLY_REVIEW_MODE": "two_stage",
        }
        with patch.dict(os.environ, env, clear=True), patch("newsbot.cli.DiscordBotClient", FakeDiscordBotClient):
            self.assertEqual(self._run_cli(["--db", str(self.db_path), "publish-weekly"]), 0)
            self.assertEqual(FakeDiscordBotClient.instances[-1].created_messages, [])
            self.assertEqual(self._run_cli(["--db", str(self.db_path), "prepare-weekly-publish"]), 0)
        self.assertEqual(store.get_draft(draft.id).status, "ready_weekly")
        self.assertIn("Auto-approved", FakeDiscordBotClient.instances[-1].created_messages[0]["content"])

    def test_submit_review_ranks_by_feedback_and_caps_at_30(self):
        store = NewsbotStore(self.db_path)
        store.init()
        historical, _ = store.create_or_update_draft_from_item(
            "lab_automation",
            "weekly",
            NewsItem(
                title="Historical robotics hit",
                url="https://example.com/historical-robotics",
                source="Example Source",
                category_primary="robotics",
                tags=("workflow",),
                raw={"title": "Historical robotics hit"},
            ),
        )
        for index in range(6):
            store.record_feedback(historical.id, f"user-{index}")

        payload = {
            "topic": "lab_automation",
            "cadence": "weekly",
            "period": "2026-05-25 to 2026-05-31 (JST)",
            "items": [
                {
                    "title": "Audience preferred robotics update",
                    "summary": "Matches prior Interested feedback.",
                    "source": "Example Source",
                    "url": "https://example.com/preferred-robotics",
                    "category_primary": "robotics",
                    "tags": ["workflow"],
                    "importance_score": 0.72,
                    "priority": "normal",
                }
            ]
            + [
                {
                    "title": f"Generic update {index:02d}",
                    "summary": "Generic update.",
                    "source": "Other Source",
                    "url": f"https://example.com/generic-{index}",
                    "category_primary": "other",
                    "tags": ["other"],
                    "importance_score": 0.7,
                    "priority": "normal",
                }
                for index in range(34)
            ],
        }
        self.payload_path.write_text(json.dumps(payload), encoding="utf-8")
        env = {
            "DISCORD_BOT_TOKEN": "fake-token",
            "DISCORD_REVIEW_CHANNEL_ID": "review-channel",
            "DISCORD_PUBLISH_CHANNEL_ID": "publish-channel",
            "DISCORD_REVIEWER_USER_IDS": "reviewer-1",
        }

        with patch.dict(os.environ, env, clear=False), patch("newsbot.cli.DiscordBotClient", FakeDiscordBotClient):
            result = self._run_cli(["--db", str(self.db_path), "submit-review", "--input", str(self.payload_path)])

        self.assertEqual(result, 0)
        self.assertEqual(len(FakeDiscordBotClient.instances[0].created_messages), 30)
        self.assertIn("Audience preferred robotics update", FakeDiscordBotClient.instances[0].created_messages[0]["content"])

    def test_publish_weekly_live_posts_and_records_delivery(self):
        store = NewsbotStore(self.db_path)
        store.init()
        draft, _ = store.create_or_update_draft_from_item(
            "lab_automation",
            "weekly",
            NewsItem(
                title="Automated microscopy workflow improves throughput",
                url="https://example.com/automation-workflow",
                summary="A sample article for weekly publishing.",
                source="Example Source",
                raw={"title": "Automated microscopy workflow improves throughput"},
            ),
        )
        store.set_draft_status(draft.id, "approved_weekly", "reviewer-1", publish_type="weekly")

        env = {
            "DISCORD_BOT_TOKEN": "fake-token",
            "DISCORD_REVIEW_CHANNEL_ID": "review-channel",
            "DISCORD_PUBLISH_CHANNEL_ID": "publish-channel",
            "DISCORD_REVIEWER_USER_IDS": "reviewer-1",
        }

        with patch.dict(os.environ, env, clear=False), patch("newsbot.cli.DiscordBotClient", FakeDiscordBotClient):
            result = self._run_cli(
                [
                    "--db",
                    str(self.db_path),
                    "publish-weekly",
                    "--topic",
                    "lab_automation",
                    "--cadence",
                    "weekly",
                ]
            )

        self.assertEqual(result, 0)
        messages = FakeDiscordBotClient.instances[0].created_messages
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0]["channel_id"], "publish-channel")
        self.assertIn("今週の Lab Automation の注目ニュース！", messages[0]["content"])
        self.assertIn("1. Automated microscopy workflow improves throughput", messages[0]["content"])
        self.assertEqual(messages[1]["channel_id"], "publish-channel")
        self.assertIn("1. **Automated microscopy workflow improves throughput**", messages[1]["content"])
        drafts = self._rows("article_drafts")
        deliveries = self._rows("delivery_events")
        self.assertEqual(drafts[0]["status"], "published")
        self.assertEqual(drafts[0]["published_channel_id"], "publish-channel")
        self.assertEqual(deliveries[0]["status"], "sent")
        self.assertEqual(deliveries[0]["publish_type"], "weekly")

    def test_prepare_weekly_publish_posts_final_review(self):
        store = NewsbotStore(self.db_path)
        store.init()
        draft, _ = store.create_or_update_draft_from_item(
            "lab_automation",
            "weekly",
            NewsItem(
                title="Final review candidate",
                url="https://example.com/final-review",
                summary="A sample article for final weekly review.",
                source="Example Source",
                raw={"title": "Final review candidate"},
            ),
        )
        store.set_draft_status(draft.id, "approved_weekly", "reviewer-1", publish_type="weekly")
        env = {
            "DISCORD_BOT_TOKEN": "fake-token",
            "DISCORD_REVIEW_CHANNEL_ID": "review-channel",
            "DISCORD_PUBLISH_CHANNEL_ID": "publish-channel",
            "DISCORD_REVIEWER_USER_IDS": "reviewer-1",
        }

        with patch.dict(os.environ, env, clear=False), patch("newsbot.cli.DiscordBotClient", FakeDiscordBotClient):
            result = self._run_cli(
                [
                    "--db",
                    str(self.db_path),
                    "prepare-weekly-publish",
                    "--topic",
                    "lab_automation",
                    "--cadence",
                    "weekly",
                ]
            )

        self.assertEqual(result, 0)
        message = FakeDiscordBotClient.instances[0].created_messages[0]
        self.assertEqual(message["channel_id"], "review-channel")
        self.assertTrue(message["suppress_embeds"])
        self.assertIn("Final Weekly Review", message["content"])
        self.assertIn("Reorder and Publish Digest", message["content"])
        self.assertEqual(self._rows("article_drafts")[0]["status"], "ready_weekly")

    def test_prepare_weekly_publish_posts_digest_preview_when_all_items_are_final_ready(self):
        store = NewsbotStore(self.db_path)
        store.init()
        draft, _ = store.create_or_update_draft_from_item(
            "lab_automation",
            "weekly",
            NewsItem(
                title="Final digest candidate",
                url="https://example.com/final-digest",
                summary="A sample article selected for final digest.",
                source="Example Source",
                raw={"title": "Final digest candidate"},
            ),
        )
        store.set_draft_status(draft.id, "final_ready", "reviewer-1", publish_type="weekly")
        env = {
            "DISCORD_BOT_TOKEN": "fake-token",
            "DISCORD_REVIEW_CHANNEL_ID": "review-channel",
            "DISCORD_PUBLISH_CHANNEL_ID": "publish-channel",
            "DISCORD_REVIEWER_USER_IDS": "reviewer-1",
        }

        with patch.dict(os.environ, env, clear=False), patch("newsbot.cli.DiscordBotClient", FakeDiscordBotClient):
            result = self._run_cli(
                [
                    "--db",
                    str(self.db_path),
                    "prepare-weekly-publish",
                    "--topic",
                    "lab_automation",
                    "--cadence",
                    "weekly",
                ]
            )

        self.assertEqual(result, 0)
        message = FakeDiscordBotClient.instances[0].created_messages[0]
        labels = [button["label"] for row in message["components"] for button in row["components"]]
        self.assertEqual(message["channel_id"], "review-channel")
        self.assertIn("Final digest is ready.", message["content"])
        self.assertEqual(labels, ["Reorder", "Publish Digest"])
        self.assertEqual(self._rows("article_drafts")[0]["status"], "final_ready")

    def test_single_stage_prepare_posts_one_preview_per_batch_without_second_review(self):
        store = NewsbotStore(self.db_path)
        store.init()
        drafts = []
        for index, status in enumerate(("approved_weekly", "ready_weekly", "pending")):
            draft, _ = store.create_or_update_draft_from_item(
                "lab_automation", "weekly",
                NewsItem(title=f"Candidate {index}", url=f"https://example.com/single-{index}", summary="Body", raw={}),
            )
            store.set_draft_status(draft.id, status, "reviewer-1", scheduled_at=f"batch-{index}")
            drafts.append(draft)
        env = {"NEWSBOT_WEEKLY_REVIEW_MODE": "single_stage", "DISCORD_BOT_TOKEN": "fake-token", "DISCORD_REVIEW_CHANNEL_ID": "review-channel"}
        args = ["--db", str(self.db_path), "prepare-weekly-publish", "--topic", "lab_automation", "--cadence", "weekly"]
        with patch.dict(os.environ, env, clear=True), patch("newsbot.cli.DiscordBotClient", FakeDiscordBotClient):
            self.assertEqual(self._run_cli(args + ["--dry-run"]), 0)
            self.assertEqual(store.get_draft(drafts[0].id).status, "approved_weekly")
            self.assertEqual(store.get_draft(drafts[1].id).status, "ready_weekly")
            self.assertEqual(self._run_cli(args), 0)
        messages = FakeDiscordBotClient.instances[0].created_messages
        self.assertEqual(len(messages), 2)
        for message in messages:
            self.assertEqual(message["channel_id"], "review-channel")
            self.assertIn("Final digest is ready.", message["content"])
            labels = [button["label"] for row in message["components"] for button in row["components"]]
            self.assertEqual(labels, ["Reorder", "Publish Digest"])
            self.assertIsNotNone(parse_custom_id(message["components"][0]["components"][1]["custom_id"]).preview_hash)
        self.assertEqual(store.get_draft(drafts[0].id).status, "final_ready")
        self.assertEqual(store.get_draft(drafts[1].id).status, "final_ready")
        self.assertEqual(store.get_draft(drafts[2].id).status, "pending")

    def test_legacy_notify_dry_run_records_notification_run(self):
        result = self._run_cli(
            [
                "--db",
                str(self.db_path),
                "notify",
                "--input",
                str(self.payload_path),
                "--dry-run",
            ]
        )

        self.assertEqual(result, 0)
        runs = self._rows("notification_runs")
        messages = self._rows("notification_messages")
        self.assertEqual(runs[0]["status"], "dry_run")
        self.assertEqual(messages[0]["status"], "dry_run")


if __name__ == "__main__":
    unittest.main()
