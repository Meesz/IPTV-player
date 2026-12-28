import contextlib
from datetime import datetime


def format_display_time(value: datetime) -> str:
    if value.tzinfo is not None:
        # An older guide cache may hold a date that local time cannot express; show it as stored.
        with contextlib.suppress(OverflowError, ValueError, OSError):
            value = value.astimezone()
    return value.strftime("%H:%M")
