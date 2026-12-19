"""Shared configuration and safe HTTP diagnostics for the tracker and probe."""

import os
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from math import ceil


class IntegrationError(Exception):
    """An API failure whose message can be logged without credentials."""

    def __init__(self, message, *, operation=None, status=None, retry_after=None):
        super().__init__(message)
        self.operation = operation
        self.status = status
        self.retry_after = retry_after


def setting(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise IntegrationError(f"Missing {name}")
    return value


def retry_delay(response, data):
    header = response.headers.get("Retry-After", "").strip()
    if header.isascii() and header.isdecimal() and len(header) <= 12:
        return timedelta(seconds=int(header))
    if header:
        try:
            return max(timedelta(), parsedate_to_datetime(header).astimezone(UTC) - datetime.now(UTC))
        except (ValueError, OverflowError):
            pass
    parameters = data.get("parameters") if isinstance(data, dict) else None
    seconds = parameters.get("retry_after") if isinstance(parameters, dict) else None
    if type(seconds) is int and 0 <= seconds < 10**12:
        return timedelta(seconds=seconds)
    return None


def response_data(response, operation):
    try:
        data = response.json()
    except ValueError:
        data = None
    status = response.status_code
    message = f"{operation} HTTP {status}"
    if not response.is_success:
        errors = data.get("errors") if isinstance(data, dict) else None
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            code = errors[0].get("errorId")
            if type(code) is int:
                message += f" (eBay error {code})"
        delay = retry_delay(response, data)
        if status == 429:
            hint = "no retry time provided" if delay is None else (
                f"retry after {ceil(delay.total_seconds())} seconds"
            )
            message += f" (rate limited; {hint})"
        raise IntegrationError(message, operation=operation, status=status, retry_after=delay)
    if not isinstance(data, dict) or data.get("errors"):
        raise IntegrationError(f"{message} unexpected response")
    return data
