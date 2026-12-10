"""Diagnostics support for Google Keep Sync."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .coordinator import GoogleKeepSyncCoordinator

TO_REDACT = {
    "empty_item_placeholder",
    "password",
    "token",
    "unique_id",
    "username",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry with sensitive fields redacted."""
    coordinator: GoogleKeepSyncCoordinator | None = hass.data.get(DOMAIN, {}).get(
        entry.entry_id
    )

    lists_summary: list[dict[str, Any]] = []
    last_update_success: bool | None = None
    last_update_time: str | None = None

    if coordinator is not None:
        last_update_success = coordinator.last_update_success
        if coordinator.last_update_success_time is not None:
            last_update_time = coordinator.last_update_success_time.isoformat()
        for keep_list in coordinator.data or []:
            items = list(getattr(keep_list, "items", []))
            checked_count = sum(
                1 for item in items if getattr(item, "checked", False) is True
            )
            lists_summary.append(
                {
                    "archived": getattr(keep_list, "archived", False) is True,
                    "total_items": len(items),
                    "checked_items": checked_count,
                    "unchecked_items": len(items) - checked_count,
                }
            )

    return {
        "entry": {
            "entry_id": entry.entry_id,
            "version": entry.version,
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "coordinator": {
            "last_update_success": last_update_success,
            "last_update_success_time": last_update_time,
            "synced_list_count": len(lists_summary),
            "lists": lists_summary,
        },
    }
