"""Tests for Google Keep Sync diagnostics."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

from homeassistant.components.diagnostics import REDACTED
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry as HAMockConfigEntry,
)

from custom_components.google_keep_sync.const import DOMAIN
from custom_components.google_keep_sync.diagnostics import (
    async_get_config_entry_diagnostics,
)


async def test_diagnostics_redacts_secrets_and_summarizes_lists(
    hass: HomeAssistant,
) -> None:
    """Diagnostics redact credentials and omit private list/item text."""
    secret_token = "aas_et/super_secret_master_token"
    secret_user = "private@example.com"
    entry = HAMockConfigEntry(
        domain=DOMAIN,
        title=secret_user,
        unique_id=f"{DOMAIN}.{secret_user}",
        data={
            "username": secret_user,
            "token": secret_token,
            "lists_to_sync": ["list_1"],
            "list_prefix": "Keep",
            "list_auto_sort": False,
            "empty_item_placeholder": "---",
        },
    )
    entry.add_to_hass(hass)

    item_unchecked = MagicMock(text="Private medical note", checked=False)
    item_checked = MagicMock(text="Secret gift idea", checked=True)
    keep_list = MagicMock(id="list_1", title="Private List", archived=False)
    keep_list.items = [item_unchecked, item_checked]

    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.last_update_success_time = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    coordinator.data = [keep_list]
    hass.data[DOMAIN] = {entry.entry_id: coordinator}

    diag = await async_get_config_entry_diagnostics(hass, entry)

    assert diag["entry"]["data"]["token"] == REDACTED
    assert diag["entry"]["data"]["username"] == REDACTED
    assert diag["entry"]["data"]["empty_item_placeholder"] == REDACTED
    assert diag["entry"]["data"]["list_prefix"] == "Keep"
    assert secret_token not in str(diag)
    assert secret_user not in str(diag)
    assert "Private medical note" not in str(diag)
    assert "Private List" not in str(diag)
    assert diag["coordinator"] == {
        "last_update_success": True,
        "last_update_success_time": "2026-12-10T12:00:00+00:00",
        "synced_list_count": 1,
        "lists": [
            {
                "archived": False,
                "total_items": 2,
                "checked_items": 1,
                "unchecked_items": 1,
            }
        ],
    }


async def test_diagnostics_when_coordinator_not_loaded(hass: HomeAssistant) -> None:
    """Diagnostics still return redacted entry info when unloaded."""
    entry = HAMockConfigEntry(
        domain=DOMAIN,
        data={"username": "user@example.com", "token": "aas_et/secret"},
    )
    entry.add_to_hass(hass)

    diag = await async_get_config_entry_diagnostics(hass, entry)

    assert diag["entry"]["data"]["token"] == REDACTED
    assert diag["coordinator"]["last_update_success"] is None
    assert diag["coordinator"]["synced_list_count"] == 0
