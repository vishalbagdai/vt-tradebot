"""Trade-control commands typed in Slack, acknowledged with a thread reply once they are applied.

Type a command as a message in a channel the bot is in (or in a DM to the bot):

    stoptrade | resumetrade | pausetrade_30m | holdon_2days | tradesafeonly | clearsafety
    status    | help

Several commands in one message run in order ("resumetrade tradesafeonly"). Messages that don't start
with a command are ignored, so normal conversation in the channel is left alone. The reply in the
message's thread is the same acknowledgement commands.json produces: what was applied or rejected,
what changed, and the resulting state.

Uses a Slack app in Socket Mode: the dashboard opens an outbound websocket to Slack, so no public URL
or open port is needed. Create the app from slack_app_manifest.yml, then set these Windows environment
variables (read through config.py):

    SLACK_BOT_TOKEN        xoxb-...  Bot User OAuth Token (OAuth & Permissions page)
    SLACK_APP_TOKEN        xapp-...  App-level token with the connections:write scope (Basic Information page)
    SLACK_ALLOWED_USERS    comma-separated Slack member IDs allowed to send commands (required - anyone
                           else is refused, and the refusal tells them their member ID)
    SLACK_COMMAND_CHANNEL  optional channel ID; when set, channel messages elsewhere are ignored (DMs still work)
"""

from __future__ import annotations

import re
import sys
from collections import deque
from typing import Callable

import config
from app.services.notify_slack import identity, send_slack
from app.services.trade_control import COMMANDS, TradeControl, run_commands

EXTRA = ("status", "help")
BOT_TOKEN_HELP = ("Use the Bot User OAuth Token (starts with xoxb-) from your app's OAuth & Permissions page "
                  "at https://api.slack.com/apps - not a user token (xoxp-) or a configuration/refresh token (xoxe.).")
HELP = ("Trade control commands - type one as a message here:\n"
        "• `stoptrade` - block all trading until `resumetrade`\n"
        "• `resumetrade` - re-enable trading (also clears a cooldown)\n"
        "• `pausetrade_30m` - pause trading for 30 minutes\n"
        "• `holdon_2days` - pause trading for 48 hours\n"
        "• `tradesafeonly` - only allow trades with strategy confidence ≥ SAFE_THRESHOLD\n"
        "• `clearsafety` - turn safe mode off\n"
        "• `status` - show the current state\n"
        "Several at once work too: `resumetrade tradesafeonly`")


def parse_message(text: str) -> list[str]:
    """Command words from a Slack message, or [] if it doesn't start with a command.

    Mentions (<@U123>) and a leading slash are ignored, so '@Trade Control stoptrade' and '/stoptrade'
    both work. After the first word, every word is treated as a command (unknown ones get rejected).
    """
    words = [w.lstrip("/").lower() for w in re.sub(r"<[@#!][^>]*>", " ", text or "").split()]
    words = [w.strip(".,!?:;`*_") for w in words if w.strip(".,!?:;`*_")]
    if not words or (words[0] not in COMMANDS and words[0] not in EXTRA):
        return []
    return words


class SlackCommandListener:
    """Receives Slack messages over Socket Mode and runs trade-control commands from allowed users."""

    def __init__(self, control: TradeControl, log: Callable[[str], None] | None = None):
        self.control = control
        self.log = log or (lambda msg: print(f"[slack-commands] {msg}", flush=True))
        self.bot_token = (config.SLACK_BOT_TOKEN or "").strip()
        self.app_token = (config.SLACK_APP_TOKEN or "").strip()
        self.allowed = {u.strip() for u in config.SLACK_ALLOWED_USERS if u.strip()}
        self.channel = (config.SLACK_COMMAND_CHANNEL or "").strip()
        self.web = None
        self.client = None
        self.bot_user_id = None
        self._seen: deque = deque(maxlen=500)  # (channel, ts) already handled; Slack may redeliver

    def missing(self) -> list[str]:
        return [n for n, v in (("SLACK_BOT_TOKEN", self.bot_token), ("SLACK_APP_TOKEN", self.app_token)) if not v]

    def start(self) -> str:
        """Connect to Slack. Returns a one-line status for the startup log."""
        if self.missing():
            return f"off (set the {' and '.join(self.missing())} environment variables - see slack_app_manifest.yml)"
        try:
            from slack_sdk.socket_mode import SocketModeClient
            from slack_sdk.web import WebClient
        except ImportError:
            return "off (run: python -m pip install slack_sdk)"
        try:
            self.web = WebClient(token=self.bot_token)
            auth = self.web.auth_test()
            if not auth.get("bot_id"):
                # A user token makes the bot "be" that person, so their own commands would be skipped as
                # the bot's own messages. Refuse loudly instead of silently ignoring them.
                return f"off (SLACK_BOT_TOKEN acts as the person @{auth.get('user')}, not a bot. {BOT_TOKEN_HELP})"
            self.bot_user_id = auth.get("user_id")
            self.client = SocketModeClient(app_token=self.app_token, web_client=self.web)
            self.client.socket_mode_request_listeners.append(self._on_request)
            self.client.connect()
        except Exception as exc:
            return f"off (could not connect: {type(exc).__name__}: {exc})"
        who = f"{len(self.allowed)} allowed user(s)" if self.allowed else "NO allowed users yet - set SLACK_ALLOWED_USERS"
        where = f"channel {self.channel} + DMs" if self.channel else "any channel the bot is in + DMs"
        return f"listening as @{auth.get('user')} ({where}; {who})"

    def stop(self) -> None:
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass

    # ---------------- event handling ----------------
    def _on_request(self, client, req) -> None:
        # Acknowledge the envelope right away or Slack redelivers it after 3 seconds.
        from slack_sdk.socket_mode.response import SocketModeResponse
        client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
        if req.type != "events_api":
            return
        try:
            self.handle_event((req.payload or {}).get("event") or {})
        except Exception as exc:
            self.log(f"error handling event: {type(exc).__name__}: {exc}")
            send_slack(f"❗ Slack command handling failed: {type(exc).__name__}: {exc}")

    def handle_event(self, event: dict) -> None:
        """Process one Slack message event (public so it can be tested without a connection)."""
        if event.get("type") != "message" or event.get("subtype") or event.get("bot_id"):
            return  # edits, joins, bot messages (including our own replies)
        user, channel, ts = event.get("user"), event.get("channel"), event.get("ts")
        if not user or user == self.bot_user_id or not channel or not ts:
            return
        is_dm = event.get("channel_type") == "im"
        if self.channel and not is_dm and channel != self.channel:
            return
        names = parse_message(event.get("text", ""))
        if not names:
            return
        if (channel, ts) in self._seen:
            return
        self._seen.append((channel, ts))

        thread = event.get("thread_ts") or ts
        if user not in self.allowed:
            self.log(f"refused {names} from {user}")
            self.reply(channel, thread, f"⛔ You're not allowed to control trading. Your Slack member ID is `{user}` - "
                                        f"add it to the SLACK_ALLOWED_USERS environment variable to allow it.")
            return
        if names[0] == "help":
            self.reply(channel, thread, HELP)
        elif names[0] == "status":
            self.reply(channel, thread, f"📋 Now: {self.control.state_line()}")
        else:
            self.reply(channel, thread, run_commands(self.control, names, source=f"Slack, <@{user}>"))

    def reply(self, channel: str, thread_ts: str, text: str) -> None:
        """Reply in the command's thread as SLACK_BOT_NAME / icon; if that fails, fall back to the webhook."""
        try:
            # username/icon need the chat:write.customize scope; Slack ignores them without it.
            self.web.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text, **identity())
        except Exception as exc:
            self.log(f"thread reply failed ({exc}); sending via webhook instead")
            send_slack(text)


def check_settings() -> int:
    """Verify the Slack tokens without listening (the dashboard does the listening). Exit code 0 = OK."""
    listener = SlackCommandListener(TradeControl(read_only=True, notify=lambda m: None))
    if listener.missing():
        print(f"Missing environment variables: {', '.join(listener.missing())}")
        return 1
    from slack_sdk.errors import SlackApiError
    from slack_sdk.web import WebClient
    ok = True
    try:
        auth = WebClient(token=listener.bot_token).auth_test()
        if auth.get("bot_id"):
            print(f"SLACK_BOT_TOKEN ok: bot @{auth['user']} ({auth['user_id']}) in workspace {auth['team']}")
        else:
            ok = False
            print(f"SLACK_BOT_TOKEN is NOT a bot token: it acts as the person @{auth['user']} ({auth['user_id']}).")
            print(f"  {BOT_TOKEN_HELP}")
    except SlackApiError as exc:
        ok = False
        print(f"SLACK_BOT_TOKEN rejected: {exc.response.get('error')}")
    if not listener.app_token.startswith("xapp-"):
        ok = False
        print("SLACK_APP_TOKEN should start with xapp- (Basic Information -> App-Level Tokens, scope connections:write)")
    try:
        WebClient().apps_connections_open(app_token=listener.app_token)
        print("SLACK_APP_TOKEN ok: Socket Mode connection allowed")
    except SlackApiError as exc:
        ok = False
        print(f"SLACK_APP_TOKEN rejected: {exc.response.get('error')} "
              f"(needs an app-level token with connections:write, and Socket Mode enabled)")
    if listener.allowed:
        print(f"SLACK_ALLOWED_USERS: {', '.join(sorted(listener.allowed))}")
    else:
        ok = False
        print("SLACK_ALLOWED_USERS is empty - every command will be refused. The refusal reply shows your member ID.")
    print(f"SLACK_COMMAND_CHANNEL: {listener.channel or '(any channel the bot is in)'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(check_settings())
