"""Helpers for recording third-party HTTP request attempts."""


def tracked_request(provider, request_name, call, *args, **kwargs):
    """Record an attempted request before calling the HTTP client, including failures."""
    from tradebot_db import record_api_request

    record_api_request(provider, request_name)
    return call(*args, **kwargs)