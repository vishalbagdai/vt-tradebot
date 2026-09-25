import os


def get_env(name: str, required: bool = True, default: str = "") -> str:
    value = os.getenv(name, default)

    if required and not value:
        raise RuntimeError(
            f"Required Windows environment variable '{name}' is not set."
        )

    return value


# Tastytrade
TASTY_CLIENT_ID = get_env("TASTY_CLIENT_ID")
TASTY_CLIENT_SECRET = get_env("TASTY_CLIENT_SECRET")
TASTY_REFRESH_TOKEN = get_env("TASTY_REFRESH_TOKEN")

# Legacy session login
TASTY_USERNAME = get_env("TASTY_USERNAME", required=False)
TASTY_PASSWORD = get_env("TASTY_PASSWORD", required=False)

# Trading account
TASTY_ACCOUNT = get_env("TASTY_ACCOUNT", required=False)

# Market data
FINNHUB_API_KEY = get_env("FINNHUB_API_KEY")
TWELVEDATA_API_KEY = get_env(
    "TWELVEDATA_API_KEY",
    required=False
)

# Slack
SLACK_WEBHOOK = get_env(
    "SLACK_WEBHOOK",
    required=False
)

SLACK_BOT_TOKEN = get_env("SLACK_BOT_TOKEN")
SLACK_APP_TOKEN = get_env("SLACK_APP_TOKEN")

SLACK_ALLOWED_USERS = [
    user.strip()
    for user in get_env("SLACK_ALLOWED_USERS").split(",")
    if user.strip()
]

SLACK_COMMAND_CHANNEL = get_env(
    "SLACK_COMMAND_CHANNEL",
    required=False
)