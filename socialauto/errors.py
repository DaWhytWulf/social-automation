"""Errors whose message is written for the person and is safe to show in the dashboard."""
from __future__ import annotations


class UserError(ValueError):
    """A problem the person can fix (bad file, missing account, time in the past).

    Only these messages reach the dashboard; any other error is logged and shown as a generic line.
    """

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message
