"""Test the Google Keep Sync setup entry."""

import logging
import secrets
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.util.dt import utcnow
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry as HAMockConfigEntry,
)

from custom_components.google_keep_sync import (
    _LOGGER as INTEGRATION_LOGGER,
)
from custom_components.google_keep_sync import (
    _filter_unknown_node_type_warning,
    async_migrate_entry,
    async_service_request_sync,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.google_keep_sync.config_flow import ConfigFlow
from custom_components.google_keep_sync.const import DOMAIN as GOOGLE_KEEP_DOMAIN


@pytest.fixture
def mock_store():
    """Fixture for mocking storage."""
    store = MagicMock()
    store.async_load = AsyncMock()
    store.async_save = AsyncMock()
    return store


@pytest.fixture()
def mock_api(mock_store):
    """Return a mocked Google Keep API."""
    with patch(
        "custom_components.google_keep_sync.GoogleKeepAPI", autospec=True
    ) as mock_api_class:
        mock_api_instance = mock_api_class.return_value
        mock_api_instance.authenticate = AsyncMock(return_value=True)
        mock_api_instance.async_sync_data = AsyncMock(return_value=([], []))
        mock_api_instance._store = mock_store
        yield mock_api_instance


async def test_async_setup_entry_successful(
    hass: HomeAssistant, mock_api, mock_config_entry
):
    """Test a successful setup entry."""
    mock_config_entry.add_to_hass(hass)
    mock_config_entry.state = ConfigEntryState.SETUP_IN_PROGRESS
    with (
        patch(
            "custom_components.google_keep_sync.GoogleKeepSyncCoordinator."
            "async_config_entry_first_refresh",
            AsyncMock(),
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
    ):
        assert await async_setup_entry(hass, mock_config_entry)
    assert hass.data[GOOGLE_KEEP_DOMAIN]
    await hass.async_block_till_done()


async def test_async_setup_entry_failed(
    hass: HomeAssistant, mock_api, mock_config_entry
):
    """A rejected token fails setup with ConfigEntryAuthFailed (starts reauth)."""
    mock_api.authenticate = AsyncMock(return_value=False)
    mock_config_entry.add_to_hass(hass)
    with pytest.raises(ConfigEntryAuthFailed):
        await async_setup_entry(hass, mock_config_entry)
    assert GOOGLE_KEEP_DOMAIN not in hass.data
    await hass.async_block_till_done()


async def test_async_unload_entry(hass: HomeAssistant, mock_api, mock_config_entry):
    """Test unloading a Google Keep Sync config entry."""
    mock_config_entry.add_to_hass(hass)
    mock_config_entry.state = ConfigEntryState.SETUP_IN_PROGRESS
    with (
        patch(
            "custom_components.google_keep_sync.GoogleKeepSyncCoordinator."
            "async_config_entry_first_refresh",
            AsyncMock(),
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
        patch.object(
            hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
        ),
    ):
        await async_setup_entry(hass, mock_config_entry)
        assert await async_unload_entry(hass, mock_config_entry)
    assert not hass.data[GOOGLE_KEEP_DOMAIN].get(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def test_async_service_request_sync_refresh_called(hass: HomeAssistant, mock_api):
    """Test that async_refresh is called when the sync threshold is exceeded."""
    coordinator = AsyncMock()
    coordinator.last_update_success_time = utcnow()
    coordinator.async_refresh = AsyncMock()

    with (
        patch(
            "custom_components.google_keep_sync.utcnow",
            return_value=coordinator.last_update_success_time + timedelta(seconds=60),
        ),
        patch("custom_components.google_keep_sync._LOGGER") as mock_logger,
    ):
        # Simulate the service call
        await async_service_request_sync(coordinator, None)
        assert coordinator.async_refresh.called
        mock_logger.info.assert_called_with("Requesting manual sync.")


async def test_async_service_request_sync_too_soon_warning(
    hass: HomeAssistant, mock_api
):
    """Test that a warning is logged if a sync is requested too soon."""
    coordinator = AsyncMock()
    coordinator.last_update_success_time = utcnow()
    coordinator.async_refresh = AsyncMock()

    with (
        patch(
            "custom_components.google_keep_sync.utcnow",
            return_value=coordinator.last_update_success_time + timedelta(seconds=50),
        ),
        patch("custom_components.google_keep_sync._LOGGER") as mock_logger,
    ):
        # Simulate the service call
        await async_service_request_sync(coordinator, None)
        assert not coordinator.async_refresh.called
        mock_logger.warning.assert_called()


@pytest.mark.parametrize(
    "test_case",
    [
        # Migration 1: unique_id update (should also remove password and
        # go to version 3)
        {
            "version": 1,
            "unique_id": "oldid",
            "username": "UserA",
            "token": "tok",
            "password": "pw",
            "expected_version": 3,
            "expected_unique_id": "google_keep_sync.usera",
            "expected_data": {"username": "UserA", "token": "tok"},
            "should_fail": False,
        },
        # Migration 2: remove password, token present
        {
            "version": 2,
            "unique_id": "google_keep_sync.userb",
            "username": "UserB",
            "token": "tok2",
            "password": "pw2",
            "expected_version": 3,
            "expected_unique_id": "google_keep_sync.userb",
            "expected_data": {"username": "UserB", "token": "tok2"},
            "should_fail": False,
        },
        # Migration 2: remove password, token missing (should fail)
        {
            "version": 2,
            "unique_id": "google_keep_sync.userc",
            "username": "UserC",
            "token": None,
            "password": "pw3",
            "expected_version": 2,
            "expected_unique_id": "google_keep_sync.userc",
            "expected_data": {"username": "UserC"},
            "should_fail": True,
        },
    ],
)
async def test_async_migrate_entry(hass, test_case):
    """Test config entry migrations for Google Keep Sync."""
    data = {"username": test_case["username"]}
    if test_case["token"] is not None:
        data["token"] = test_case["token"]
    if test_case["password"] is not None:
        data["password"] = test_case["password"]
    entry = MagicMock()
    entry.version = test_case["version"]
    entry.data = data.copy()
    entry.unique_id = test_case["unique_id"]

    def update_entry(e, **kwargs):
        if "data" in kwargs:
            e.data = kwargs["data"]
        if "version" in kwargs:
            e.version = kwargs["version"]
        if "unique_id" in kwargs:
            e.unique_id = kwargs["unique_id"]

    hass.config_entries.async_update_entry = update_entry
    result = await async_migrate_entry(hass, entry)
    if test_case["should_fail"]:
        assert result is False
        assert entry.version == test_case["version"]  # Should not update version
    else:
        assert result is True
        assert entry.version == test_case["expected_version"]
        assert entry.unique_id == test_case["expected_unique_id"]
        for k, v in test_case["expected_data"].items():
            assert entry.data[k] == v
        if "password" not in test_case["expected_data"]:
            assert "password" not in entry.data


def _make_record(msg: str, level: int = logging.WARNING) -> logging.LogRecord:
    return logging.LogRecord(
        name="gkeepapi.node",
        level=level,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=(),
        exc_info=None,
    )


def test_unknown_node_type_filter_drops_target_warning_at_default_level():
    """The 'Unknown node type' warning is dropped when our logger is not at DEBUG."""
    INTEGRATION_LOGGER.setLevel(logging.WARNING)
    assert (
        _filter_unknown_node_type_warning(_make_record("Unknown node type: None"))
        is False
    )


def test_unknown_node_type_filter_preserves_other_warnings():
    """Unrelated gkeepapi warnings pass through."""
    assert _filter_unknown_node_type_warning(_make_record("Some other warning")) is True


def test_unknown_node_type_filter_reroutes_to_debug_when_enabled():
    """At DEBUG, the record is rewritten onto our logger with stack info."""
    INTEGRATION_LOGGER.setLevel(logging.DEBUG)
    try:
        record = _make_record("Unknown node type: None")
        assert _filter_unknown_node_type_warning(record) is True
        assert record.name == INTEGRATION_LOGGER.name
        assert record.levelno == logging.DEBUG
        assert "Unknown node type: None" in record.getMessage()
        assert "Stack:" in record.getMessage()
    finally:
        INTEGRATION_LOGGER.setLevel(logging.NOTSET)


SAVED_STATE_PREFIX = "google_keep_sync."


def _saved_state_entry(hass: HomeAssistant, username: str) -> HAMockConfigEntry:
    """Add a real config entry for username to Home Assistant."""
    entry = HAMockConfigEntry(
        domain=GOOGLE_KEEP_DOMAIN,
        title=username,
        unique_id=f"{GOOGLE_KEEP_DOMAIN}.{username}",
        data={
            "username": username,
            "token": "aas_et/" + secrets.token_urlsafe(32),
            "lists_to_sync": [],
            "list_prefix": "",
        },
    )
    entry.add_to_hass(hass)
    return entry


def _seed_saved_state(hass_storage: dict, username: str) -> str:
    """Put saved state for username in storage and return its storage name."""
    storage_name = f"{SAVED_STATE_PREFIX}{username}.json"
    hass_storage[storage_name] = {
        "version": 1,
        "key": storage_name,
        "data": {"state": {"nodes": []}, "username": username},
    }
    return storage_name


async def test_remove_entry_deletes_only_that_accounts_saved_state(
    hass: HomeAssistant, hass_storage: dict, mock_api
):
    """Deleting a loaded entry removes its saved state and keeps the others."""
    removed = _saved_state_entry(hass, "first@example.com")
    kept = _saved_state_entry(hass, "second@example.com")
    removed_name = _seed_saved_state(hass_storage, "first@example.com")
    kept_name = _seed_saved_state(hass_storage, "second@example.com")

    assert await hass.config_entries.async_setup(removed.entry_id)
    await hass.async_block_till_done()
    assert removed.state is ConfigEntryState.LOADED

    await hass.config_entries.async_remove(removed.entry_id)
    await hass.async_block_till_done()

    assert removed_name not in hass_storage
    assert kept_name in hass_storage
    assert hass.config_entries.async_get_entry(kept.entry_id) is not None


async def test_reload_disable_and_unload_keep_saved_state(
    hass: HomeAssistant, hass_storage: dict, mock_api
):
    """Reloading, disabling or unloading an entry leaves its saved state alone."""
    entry = _saved_state_entry(hass, "first@example.com")
    storage_name = _seed_saved_state(hass_storage, "first@example.com")

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert storage_name in hass_storage

    await hass.config_entries.async_set_disabled_by(
        entry.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert storage_name in hass_storage

    await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert storage_name in hass_storage


async def test_remove_entry_without_saved_state(hass: HomeAssistant, hass_storage):
    """Deleting an entry whose saved state is already gone succeeds."""
    entry = _saved_state_entry(hass, "first@example.com")

    result = await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert result == {"require_restart": False}
    assert hass.config_entries.async_get_entry(entry.entry_id) is None
    assert not [name for name in hass_storage if name.startswith(SAVED_STATE_PREFIX)]


async def test_setup_migrates_v1_entry_to_v3(hass: HomeAssistant, mock_api):
    """Setting up a version 1 entry triggers migration to version 3."""
    token = "aas_et/" + secrets.token_urlsafe(32)
    entry = HAMockConfigEntry(
        domain=GOOGLE_KEEP_DOMAIN,
        title="UserA@example.com",
        unique_id="UserA@example.com",
        version=1,
        data={
            "username": "UserA@example.com",
            "password": "legacy-password",
            "token": token,
            "lists_to_sync": [],
            "list_prefix": "",
        },
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.version == ConfigFlow.VERSION
    assert entry.unique_id == f"{GOOGLE_KEEP_DOMAIN}.usera@example.com"
    assert "password" not in entry.data
    assert entry.data["token"] == token


async def test_setup_fails_migration_when_v2_entry_lacks_token(
    hass: HomeAssistant, mock_api
):
    """Setting up a password-only version 2 entry fails migration cleanly."""
    entry = HAMockConfigEntry(
        domain=GOOGLE_KEEP_DOMAIN,
        title="user@example.com",
        unique_id=f"{GOOGLE_KEEP_DOMAIN}.user@example.com",
        version=2,
        data={
            "username": "user@example.com",
            "password": "legacy-password",
            "lists_to_sync": [],
        },
    )
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.MIGRATION_ERROR


async def test_async_service_request_sync_without_prior_success(hass: HomeAssistant):
    """request_sync refreshes even if last_update_success_time is None."""
    coordinator = AsyncMock()
    coordinator.last_update_success_time = None
    coordinator.async_refresh = AsyncMock()

    await async_service_request_sync(coordinator, None)

    coordinator.async_refresh.assert_awaited_once()


async def test_request_sync_refreshes_all_accounts_and_cleans_up_on_unload(
    hass: HomeAssistant, mock_api
):
    """request_sync refreshes every loaded account and unregisters on final unload."""
    first = _saved_state_entry(hass, "first@example.com")
    second = _saved_state_entry(hass, "second@example.com")

    assert await hass.config_entries.async_setup(first.entry_id)
    await hass.async_block_till_done()
    assert first.state is ConfigEntryState.LOADED
    assert second.state is ConfigEntryState.LOADED
    assert hass.services.has_service(GOOGLE_KEEP_DOMAIN, "request_sync")

    coord_first = hass.data[GOOGLE_KEEP_DOMAIN][first.entry_id]
    coord_second = hass.data[GOOGLE_KEEP_DOMAIN][second.entry_id]
    past = utcnow() - timedelta(seconds=60)
    coord_first.last_update_success_time = past
    coord_second.last_update_success_time = past

    with (
        patch.object(coord_first, "async_refresh", AsyncMock()) as refresh_first,
        patch.object(coord_second, "async_refresh", AsyncMock()) as refresh_second,
    ):
        await hass.services.async_call(
            GOOGLE_KEEP_DOMAIN, "request_sync", blocking=True
        )
        refresh_first.assert_awaited_once()
        refresh_second.assert_awaited_once()

    # Unloading the second entry keeps request_sync active for the first
    assert await hass.config_entries.async_unload(second.entry_id)
    await hass.async_block_till_done()
    assert hass.services.has_service(GOOGLE_KEEP_DOMAIN, "request_sync")

    coord_first.last_update_success_time = utcnow() - timedelta(seconds=60)
    with (
        patch.object(coord_first, "async_refresh", AsyncMock()) as refresh_first,
        patch.object(coord_second, "async_refresh", AsyncMock()) as refresh_second,
    ):
        await hass.services.async_call(
            GOOGLE_KEEP_DOMAIN, "request_sync", blocking=True
        )
        refresh_first.assert_awaited_once()
        refresh_second.assert_not_awaited()

    # Unloading the last entry removes the service
    assert await hass.config_entries.async_unload(first.entry_id)
    await hass.async_block_till_done()
    assert not hass.services.has_service(GOOGLE_KEEP_DOMAIN, "request_sync")
