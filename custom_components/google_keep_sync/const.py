"""Constants for the Google Keep Sync integration."""

DOMAIN = "google_keep_sync"

# Sync interval configuration
DEFAULT_SYNC_INTERVAL_MINUTES = 15
MIN_SYNC_INTERVAL_MINUTES = 1
MAX_SYNC_INTERVAL_MINUTES = 1440  # 24 hours
UNTITLED_LIST_PREFIX = "Untitled"


def format_list_title(title: str | None, list_id: str = "") -> str:
    """Return a non-empty display title for a Google Keep list."""
    if title and title.strip():
        return title
    short_id = list_id[:6] if list_id else ""
    return f"{UNTITLED_LIST_PREFIX} ({short_id})" if short_id else UNTITLED_LIST_PREFIX
