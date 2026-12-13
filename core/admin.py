"""Shared Telegram administrator identity checks."""

import os
from typing import Optional


def get_admin_user_ids() -> set[int]:
    """Return configured Telegram user IDs from BOT_ADMIN_IDS."""
    configured = os.getenv("BOT_ADMIN_IDS", "")
    admin_ids: set[int] = set()
    for value in configured.split(","):
        try:
            user_id = int(value.strip())
        except ValueError:
            continue
        if user_id > 0:
            admin_ids.add(user_id)
    return admin_ids


def is_admin(user_id: Optional[int]) -> bool:
    """Check whether a Telegram-authenticated sender is a configured admin."""
    return user_id is not None and user_id in get_admin_user_ids()
