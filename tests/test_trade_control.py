"""Tests for trade_control.py and notify_slack.py. Run: python -m unittest tests.test_trade_control -v

No network, Slack or Tastytrade access: TradeControl gets a fake clock and a list as its notifier, files go
to a temp directory, and Slack delivery is tested against a local HTTP server standing in for the webhook.
"""

import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

# config.py raises at import when a required Windows environment variable is missing. The tests never use
# real credentials or reach Tastytrade/Slack, so placeholders are enough (real values, if set, are kept).
for _name in ("TASTY_CLIENT_ID", "TASTY_CLIENT_SECRET", "TASTY_REFRESH_TOKEN", "FINNHUB_API_KEY",
              "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_ALLOWED_USERS"):
    os.environ.setdefault(_name, "test-placeholder")

import config  # noqa: E402
from app.services import notify_slack  # noqa: E402
from app.services.slack_commands import SlackCommandListener, parse_message  # noqa: E402
from app.services.trade_control import CommandWatcher, TradeControl, parse_commands, queue_command


class Clock:
    def __init__(self):
        self.now = datetime(2026, 9, 25, 14, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


class TradeControlTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.state = self.dir / "state.json"
        self.clock = Clock()
        self.msgs = []
        self.tc = self.make()

    def make(self):
        return TradeControl(state_file=self.state, notify=self.msgs.append, threshold=0.8, clock=self.clock)

    def test_default_allows_trades(self):
        self.assertTrue(self.tc.is_trade_allowed(None))
        self.assertTrue(self.tc.is_trade_allowed(0.1))

    def test_stop_and_resume(self):
        self.tc.stop_trade()
        self.assertFalse(self.tc.is_trade_allowed(0.99))
        self.assertIn("STOPPED", self.msgs[-1])
        self.tc.resume_trade()
        self.assertTrue(self.tc.is_trade_allowed(None))
        self.assertIn("RESUMED", self.msgs[-1])

    def test_pause_30m_blocks_then_ends_with_one_notification(self):
        self.tc.pause(30)
        self.assertIn("paused for 30 minutes", self.msgs[-1])
        self.clock.advance(minutes=29)
        self.assertFalse(self.tc.is_trade_allowed(1.0))
        self.clock.advance(minutes=2)
        self.assertTrue(self.tc.is_trade_allowed(1.0))
        self.assertIn("Cooldown over", self.msgs[-1])
        n = len(self.msgs)
        self.tc.check_cooldown()
        self.assertEqual(len(self.msgs), n, "cooldown end announced only once")

    def test_hold_2_days(self):
        self.tc.hold(2)
        self.assertIn("2 days", self.msgs[-1])
        self.clock.advance(hours=47, minutes=59)
        self.assertFalse(self.tc.is_trade_allowed(1.0))
        self.clock.advance(minutes=2)
        self.assertTrue(self.tc.is_trade_allowed(1.0))

    def test_resume_clears_cooldown(self):
        self.tc.hold(2)
        self.tc.resume_trade()
        self.assertTrue(self.tc.is_trade_allowed(None))
        self.assertIn("cooldown cleared", self.msgs[-1])

    def test_cooldown_ending_while_stopped_keeps_blocking(self):
        self.tc.stop_trade()
        self.tc.pause(30)
        self.clock.advance(minutes=31)
        self.assertFalse(self.tc.is_trade_allowed(1.0))
        self.assertIn("still STOPPED", self.msgs[-1])

    def test_safe_mode_threshold(self):
        self.tc.enable_safe_mode()
        self.assertFalse(self.tc.is_trade_allowed(None), "orders without confidence are blocked")
        self.assertFalse(self.tc.is_trade_allowed(0.79))
        self.assertTrue(self.tc.is_trade_allowed(0.8), "threshold itself is allowed (>=)")
        self.assertTrue(self.tc.is_trade_allowed(0.95))
        self.tc.disable_safe_mode()
        self.assertTrue(self.tc.is_trade_allowed(None))

    def test_safe_threshold_from_env(self):
        tc = TradeControl(state_file=None, notify=self.msgs.append)
        tc.enable_safe_mode()
        with mock.patch.dict(os.environ, {"SAFE_THRESHOLD": "0.6"}):
            self.assertTrue(tc.is_trade_allowed(0.65))
        with mock.patch.dict(os.environ, {"SAFE_THRESHOLD": "0.7"}):
            self.assertFalse(tc.is_trade_allowed(0.65))

    def test_state_survives_restart(self):
        self.tc.stop_trade()
        self.tc.enable_safe_mode()
        self.tc.pause(30)
        again = self.make()
        self.assertFalse(again.trading_enabled)
        self.assertTrue(again.safe_mode)
        self.assertEqual(again.cooldown_until, self.clock.now + timedelta(minutes=30))

    def test_corrupt_state_fails_closed(self):
        self.state.write_text("{not json", encoding="utf-8")
        tc = self.make()
        self.assertFalse(tc.is_trade_allowed(1.0))
        self.assertIn("Could not read", self.msgs[-1])

    def test_apply_command_names(self):
        for name in ("stoptrade", "resumetrade", "pausetrade_30m", "holdon_2days", "tradesafeonly", "clearsafety"):
            self.tc.apply_command(name)
        with self.assertRaises(ValueError):
            self.tc.apply_command("sellEverything")


class CommandFileTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cmd = self.dir / "commands.json"
        self.msgs = []
        self.tc = TradeControl(state_file=None, notify=self.msgs.append, threshold=0.8)
        self.watcher = CommandWatcher(self.tc, path=self.cmd, notify=self.msgs.append)

    def test_parse_formats(self):
        self.assertEqual(parse_commands('{"command": "stoptrade"}'), ["stoptrade"])
        self.assertEqual(parse_commands('[{"command": "stoptrade"}, {"command": "tradesafeonly"}]'),
                         ["stoptrade", "tradesafeonly"])
        self.assertEqual(parse_commands('{"commands": ["stoptrade"]}'), ["stoptrade"])

    def test_watcher_applies_once_and_renames(self):
        self.cmd.write_text('{"command": "pausetrade_30m"}', encoding="utf-8")
        self.watcher.poll_once()
        self.assertIsNotNone(self.tc.cooldown_until)
        self.assertFalse(self.cmd.exists())
        self.assertTrue((self.dir / "commands.done.json").exists())
        n = len(self.msgs)
        self.watcher.poll_once()
        self.assertEqual(len(self.msgs), n, "command not applied twice")

    def test_unknown_command_reported(self):
        self.cmd.write_text('{"command": "yolo"}', encoding="utf-8")
        self.watcher.poll_once()
        self.assertIn("❌ Command not applied: `yolo`", self.msgs[-1])
        self.assertIn("unknown command", self.msgs[-1])
        self.assertTrue(self.tc.is_trade_allowed(None))

    def test_acknowledgement_after_processing(self):
        self.cmd.write_text('{"command": "stoptrade"}', encoding="utf-8")
        self.watcher.poll_once()
        self.assertEqual(len(self.msgs), 1, "one Slack message per processed file")
        ack = self.msgs[0]
        self.assertTrue(ack.startswith("✅ Command received and applied: `stoptrade`"), ack)
        self.assertIn("⛔ Trading STOPPED", ack)
        self.assertIn("📋 Now: trading STOPPED · safe mode off · no cooldown", ack)

    def test_acknowledgement_for_several_commands(self):
        self.cmd.write_text('[{"command": "resumetrade"}, {"command": "tradesafeonly"}, {"command": "bogus"}]',
                            encoding="utf-8")
        self.watcher.poll_once()
        self.assertEqual(len(self.msgs), 1)
        ack = self.msgs[0]
        self.assertIn("✅ Commands received and applied: `resumetrade`, `tradesafeonly`", ack)
        self.assertIn("❌ Command not applied: `bogus`", ack)
        self.assertIn("▶️ Trading RESUMED", ack)
        self.assertIn("🛡️ Safe mode ON", ack)
        self.assertIn("📋 Now: trading enabled · safe mode ON", ack)

    def test_direct_calls_still_notify_immediately(self):
        self.tc.stop_trade()
        self.assertEqual(self.msgs, ["⛔ Trading STOPPED - every order is blocked until `resumetrade`."])

    def test_bad_json_rejected_after_grace_period(self):
        self.cmd.write_text("{oops", encoding="utf-8")
        self.watcher.poll_once()
        self.assertTrue(self.cmd.exists(), "fresh file may still be mid-write")
        old = self.cmd.stat().st_mtime - 10
        os.utime(self.cmd, (old, old))
        self.watcher.poll_once()
        self.assertFalse(self.cmd.exists())
        self.assertTrue((self.dir / "commands.rejected.json").exists())

    def test_queue_command_appends_pending(self):
        queue_command("stoptrade", self.cmd)
        queue_command("tradesafeonly", self.cmd)
        self.assertEqual(parse_commands(self.cmd.read_text(encoding="utf-8")), ["stoptrade", "tradesafeonly"])
        with self.assertRaises(ValueError):
            queue_command("nope", self.cmd)


class FakeWeb:
    """Stands in for slack_sdk's WebClient; records thread replies."""

    def __init__(self):
        self.posts = []

    def chat_postMessage(self, **kw):
        self.posts.append(kw)


class SlackCommandTests(unittest.TestCase):
    def setUp(self):
        self.msgs = []
        self.tc = TradeControl(state_file=None, notify=self.msgs.append, threshold=0.8)
        # Settings come only from here - never from the real environment variables.
        with mock.patch.multiple(config, SLACK_BOT_TOKEN="xoxb-test", SLACK_APP_TOKEN="xapp-test",
                                 SLACK_ALLOWED_USERS=["UBOSS", "UOTHER"], SLACK_COMMAND_CHANNEL=""):
            self.listener = SlackCommandListener(self.tc, log=lambda m: None)
        no_identity = mock.patch("app.services.slack_commands.identity", return_value={})
        no_identity.start()
        self.addCleanup(no_identity.stop)
        self.listener.web = FakeWeb()
        self.listener.bot_user_id = "UBOT"

    def event(self, text, user="UBOSS", ts="1.0", **extra):
        return {"type": "message", "text": text, "user": user, "channel": "CTRADE", "ts": ts,
                "channel_type": "channel", **extra}

    def test_parse_message(self):
        self.assertEqual(parse_message("stoptrade"), ["stoptrade"])
        self.assertEqual(parse_message("<@UBOT> StopTrade!"), ["stoptrade"])
        self.assertEqual(parse_message("/pausetrade_30m"), ["pausetrade_30m"])
        self.assertEqual(parse_message("resumetrade tradesafeonly"), ["resumetrade", "tradesafeonly"])
        self.assertEqual(parse_message("should we stoptrade today?"), [], "chat that merely mentions a command")
        self.assertEqual(parse_message(""), [])

    def test_command_applied_and_acknowledged_in_thread(self):
        self.listener.handle_event(self.event("stoptrade", ts="111.1"))
        self.assertFalse(self.tc.trading_enabled)
        (post,) = self.listener.web.posts
        self.assertEqual((post["channel"], post["thread_ts"]), ("CTRADE", "111.1"))
        self.assertTrue(post["text"].startswith("✅ Command received and applied: `stoptrade` (Slack, <@UBOSS>"))
        self.assertIn("📋 Now: trading STOPPED", post["text"])
        self.assertEqual(self.msgs, [], "acknowledged in the thread, not duplicated via the webhook")

    def test_unallowed_user_refused_with_member_id(self):
        self.listener.handle_event(self.event("resumetrade", user="USTRANGER"))
        self.assertTrue(self.tc.trading_enabled and self.tc.cooldown_until is None)
        self.assertIn("`USTRANGER`", self.listener.web.posts[0]["text"])
        self.tc.stop_trade()
        self.listener.handle_event(self.event("resumetrade", user="USTRANGER", ts="2.0"))
        self.assertFalse(self.tc.trading_enabled, "refused user cannot resume trading")

    def test_ignores_bots_edits_chat_and_duplicates(self):
        self.listener.handle_event(self.event("stoptrade", bot_id="B1"))
        self.listener.handle_event(self.event("stoptrade", subtype="message_changed"))
        self.listener.handle_event(self.event("stoptrade", user="UBOT"))
        self.listener.handle_event(self.event("good morning team"))
        self.assertEqual(self.listener.web.posts, [])
        self.listener.handle_event(self.event("stoptrade", ts="5.0"))
        self.listener.handle_event(self.event("stoptrade", ts="5.0"))  # redelivered
        self.assertEqual(len(self.listener.web.posts), 1)

    def test_status_help_and_unknown(self):
        self.listener.handle_event(self.event("status", ts="1"))
        self.listener.handle_event(self.event("help", ts="2"))
        self.listener.handle_event(self.event("stoptrade yolo", ts="3"))
        texts = [p["text"] for p in self.listener.web.posts]
        self.assertTrue(texts[0].startswith("📋 Now: trading enabled"))
        self.assertIn("pausetrade_30m", texts[1])
        self.assertIn("❌ Command not applied: `yolo`", texts[2])
        self.assertFalse(self.tc.trading_enabled, "known command in the same message still applied")

    def test_channel_restriction(self):
        self.listener.channel = "COTHER"
        self.listener.handle_event(self.event("stoptrade"))
        self.assertTrue(self.tc.trading_enabled)
        self.listener.handle_event(self.event("stoptrade", ts="9", channel_type="im"))
        self.assertFalse(self.tc.trading_enabled, "DMs are accepted even with a channel restriction")

    def test_reply_uses_bot_name_and_icon(self):
        with mock.patch("app.services.slack_commands.identity", return_value={"username": "TradeGuardian", "icon_emoji": ":ghost:"}):
            self.listener.handle_event(self.event("status"))
        post = self.listener.web.posts[0]
        self.assertEqual((post["username"], post["icon_emoji"]), ("TradeGuardian", ":ghost:"))

    def test_reply_falls_back_to_webhook(self):
        class Broken:
            def chat_postMessage(self, **kw):
                raise RuntimeError("not_in_channel")
        self.listener.web = Broken()
        with mock.patch("app.services.slack_commands.send_slack") as fallback:
            self.listener.handle_event(self.event("status"))
        fallback.assert_called_once()

    def test_listener_refuses_user_token(self):
        class UserTokenWeb:
            def __init__(self, token):
                pass

            def auth_test(self):
                return {"user": "someone", "user_id": "UBOSS"}  # no bot_id: a person's token

        with mock.patch("slack_sdk.web.WebClient", UserTokenWeb):
            status = self.listener.start()
        self.assertTrue(status.startswith("off (SLACK_BOT_TOKEN acts as the person @someone"), status)
        self.assertIsNone(self.listener.client)

    def test_listener_off_without_tokens(self):
        with mock.patch.multiple(config, SLACK_BOT_TOKEN="", SLACK_APP_TOKEN=""):
            status = SlackCommandListener(self.tc).start()
        self.assertTrue(status.startswith("off (set the SLACK_BOT_TOKEN and SLACK_APP_TOKEN environment variables"), status)


class FakeSlack(BaseHTTPRequestHandler):
    """Fails the first `fail_first` requests with 500, then accepts; records every JSON body."""
    received, fail_first = [], 0

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeSlack.received.append(body)
        if FakeSlack.fail_first > 0:
            FakeSlack.fail_first -= 1
            self.send_response(500)
        else:
            self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


class SlackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FakeSlack)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}/hook"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        FakeSlack.received, FakeSlack.fail_first = [], 0
        # Pin the identity settings so values in the real .env can't change these tests.
        env = mock.patch.dict(os.environ, {"SLACK_BOT_NAME": "", "SLACK_ICON_URL": "", "SLACK_ICON_EMOJI": ""})
        env.start()
        self.addCleanup(env.stop)
        blank = mock.patch.object(notify_slack, "parse_env_file", return_value={})
        blank.start()
        self.addCleanup(blank.stop)
        hook = mock.patch.object(config, "SLACK_WEBHOOK", self.url)
        hook.start()
        self.addCleanup(hook.stop)

    def payload_with(self, **settings):
        with mock.patch.dict(os.environ, settings):
            return notify_slack.build_payload("Trade executed")

    def test_payload_text_only_by_default(self):
        self.assertEqual(self.payload_with(), {"text": "Trade executed"})

    def test_payload_name_and_icon_url(self):
        self.assertEqual(self.payload_with(SLACK_BOT_NAME="new-bot-name",
                                           SLACK_ICON_URL="https://slack.com/img/icons/app-57.png",
                                           SLACK_ICON_EMOJI=":ghost:"),
                         {"text": "Trade executed", "username": "new-bot-name",
                          "icon_url": "https://slack.com/img/icons/app-57.png"},
                         "icon_url wins over icon_emoji")

    def test_payload_name_and_emoji(self):
        self.assertEqual(self.payload_with(SLACK_BOT_NAME="TradeGuardian", SLACK_ICON_EMOJI=":ghost:"),
                         {"text": "Trade executed", "username": "TradeGuardian", "icon_emoji": ":ghost:"})
        self.assertEqual(self.payload_with(SLACK_ICON_EMOJI="ghost")["icon_emoji"], ":ghost:", "colons added")

    def test_identity_sent_to_webhook(self):
        with mock.patch.dict(os.environ, {"SLACK_BOT_NAME": "TradeGuardian", "SLACK_ICON_EMOJI": ":ghost:"}):
            notify_slack.send_slack("Paused for 30 minutes")
            self.assertTrue(notify_slack.flush(10))
        self.assertEqual(FakeSlack.received,
                         [{"text": "Paused for 30 minutes", "username": "TradeGuardian", "icon_emoji": ":ghost:"}])

    def test_gives_up_after_three_attempts(self):
        FakeSlack.fail_first = 10
        with mock.patch.object(notify_slack, "BACKOFF_SECONDS", 0.01):
            notify_slack.send_slack("never delivered")
            self.assertTrue(notify_slack.flush(10))
        self.assertEqual(len(FakeSlack.received), 3)

    def test_posts_text_json_without_blocking(self):
        notify_slack.send_slack("hello")
        self.assertTrue(notify_slack.flush(10))
        self.assertEqual(FakeSlack.received, [{"text": "hello"}])

    def test_retries_server_errors(self):
        FakeSlack.fail_first = 2
        with mock.patch.object(notify_slack, "BACKOFF_SECONDS", 0.01):
            notify_slack.send_slack("retry me")
            self.assertTrue(notify_slack.flush(10))
        self.assertEqual(len(FakeSlack.received), 3)

    def test_no_webhook_is_a_silent_noop(self):
        with mock.patch.object(config, "SLACK_WEBHOOK", ""):
            notify_slack.send_slack("dropped")  # must not raise
            self.assertTrue(notify_slack.flush(5))
        self.assertEqual(FakeSlack.received, [])


if __name__ == "__main__":
    unittest.main()
