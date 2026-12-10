"""API for synchronization with Google Keep."""

import asyncio
import functools
import hashlib
import logging
import time
from enum import StrEnum

import gkeepapi
import gpsoauth
from gkeepapi.exception import ResyncRequiredException
from homeassistant.core import HomeAssistant
from homeassistant.helpers import instance_id, storage

from .exponential_backoff import exponential_backoff

STORAGE_KEY = "google_keep_sync"
STORAGE_VERSION = 1
ANDROID_ID_HEX_LENGTH = 16

_LOGGER = logging.getLogger(__name__)


class GoogleKeepAuthError(Exception):
    """Google rejected the token, so the user has to provide a new one."""


class GoogleKeepConnectionError(Exception):
    """Google Keep gave no verdict on the token (network or server trouble).

    Only a LoginException from gkeepapi means the token was rejected. Any other
    failure is reported with this error, so it is retried and never treated as
    a reason to ask for a new token.
    """


def redact_username(username: str) -> str:
    """Return a redacted version of the username for logging."""
    if not username:
        return "Unknown"

    if "@" in username:
        local, domain = username.split("@", 1)
        # Redact the local part: keep only the first character
        redacted_local = local[0] + "*" * (len(local) - 1) if local else ""
        # Extract the TLD from the domain if possible
        if "." in domain:
            tld = domain.split(".")[-1]
            return f"{redacted_local}@.{tld}"
        return f"{redacted_local}@"

    return username[0] + "*" * (len(username) - 1)


async def _async_resolve_android_id(hass: HomeAssistant, username: str) -> str:
    """Return a deterministic 16-hex-char Android ID per HA instance and account."""
    inst_uuid = await instance_id.async_get(hass)
    seed = f"{inst_uuid}:{username.strip().lower()}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:ANDROID_ID_HEX_LENGTH]


def _saved_state_store(hass: HomeAssistant, username: str) -> storage.Store:
    """Return the store that holds one account's saved token and Keep state."""
    return storage.Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}.{username}.json")


async def async_remove_saved_state(hass: HomeAssistant, username: str) -> None:
    """Delete one account's saved token and Keep state from local storage.

    Only the local file is removed; nothing in Google Keep is touched. A file
    that is already gone is not an error.
    """
    await _saved_state_store(hass, username).async_remove()


class ListCase(StrEnum):
    """Enumeration for different list case options."""

    NO_CHANGE = "no_change"
    UPPER = "upper"
    LOWER = "lower"
    SENTENCE = "sentence"
    TITLE = "title"


class GoogleKeepAPI:
    """Class to authenticate and interact with Google Keep."""

    @staticmethod
    def validate_token(token: str) -> bool:
        """Validate that the token has an OAuth or master token prefix."""
        return bool(token) and token.startswith(("oauth2_4/", "aas_et/"))

    def __init__(
        self,
        hass: HomeAssistant,
        username: str,
        token: str | None = None,
        *,
        persist_state: bool = True,
    ):
        """Initialize the API.

        With persist_state=False the token and Keep state stay in memory until
        async_enable_state_persistence() is called, so a config flow that is
        abandoned leaves nothing in storage.
        """
        if token and not self.validate_token(token):
            raise ValueError(
                "Invalid token format. Must start with 'oauth2_4/' (OAuth) or "
                "'aas_et/' (master)."
            )
        self._keep = gkeepapi.Keep()

        self._hass = hass
        self._username = username
        self._username_redacted = self.redact_username(username)
        self._store = _saved_state_store(hass, username)
        self._persist_state = persist_state
        self._authenticated = False
        self._token = token if token else None
        self._last_synced: list[gkeepapi.node.List] = []
        self._has_synced = False
        self._lock = asyncio.Lock()
        _LOGGER.debug("GoogleKeepAPI initialized for user: %s", self._username_redacted)

    @staticmethod
    def redact_username(username: str) -> str:
        """Return a redacted version of the username for logging."""
        return redact_username(username)

    @staticmethod
    def is_oauth_token(token: str) -> bool:
        """Return True if the token is an OAuth token that must be exchanged."""
        return bool(token) and token.startswith("oauth2_4/")

    async def async_login_with_token(self) -> bool:
        """Log in to Google Keep using the current token (OAuth or master)."""
        async with self._lock:
            return await self._async_login_with_token_unlocked()

    async def _async_login_with_token_unlocked(self) -> bool:
        """Log in to Google Keep using the current token while holding self._lock."""
        _LOGGER.debug(
            "Attempting login with token for user: %s", self._username_redacted
        )
        # Track the final token used for login entirely by token_to_use
        if not self._username or not self._token:
            _LOGGER.debug("No username or token provided for token login")
            return False

        try:
            # Prepare token for authentication, exchange if OAuth
            orig_token = self._token
            token_to_use = orig_token
            is_oauth = self.is_oauth_token(orig_token)
            if is_oauth:
                resolved_android_id = await _async_resolve_android_id(
                    self._hass, self._username
                )

                def exchange_token():
                    master_response = gpsoauth.exchange_token(
                        self._username, orig_token, resolved_android_id
                    )
                    if "Token" not in master_response:
                        _LOGGER.error(
                            "Failed to exchange OAuth token: %s",
                            master_response.get("Error", "Unknown error"),
                        )
                        return None
                    return master_response["Token"]

                master_token = await self._hass.async_add_executor_job(exchange_token)
                if not master_token:
                    return False
                token_to_use = master_token
                self._token = master_token
            # token_to_use updated

            await self._hass.async_add_executor_job(
                self._keep.authenticate, self._username, token_to_use, None
            )
            # Set token to what was used (exchanged or original)
            self._token = token_to_use
            # For master token flows, override with token returned by Keep
            if not is_oauth:
                self._token = self._keep.getMasterToken()
            await self._async_save_state_and_token()
            _LOGGER.debug(
                "Successfully logged in with token for user: %s",
                self._username_redacted,
            )
        except gkeepapi.exception.LoginException as e:
            _LOGGER.error(
                "Failed to resume Google Keep with token for user %s: %s",
                self._username_redacted,
                e,
            )
            return False
        except Exception as e:
            _LOGGER.warning(
                "Could not reach Google Keep to check the token for user %s: %s",
                self._username_redacted,
                e,
            )
            raise GoogleKeepConnectionError(str(e)) from e

        self._authenticated = True
        # Token already set to token_to_use above
        return True

    async def authenticate(self) -> bool:
        """Log in to Google Keep.

        Returns False if Google rejected the token. Raises
        GoogleKeepConnectionError if Google could not be reached to check it.
        """
        _LOGGER.debug(
            "Starting authentication process for user: %s", self._username_redacted
        )
        try:
            resumed = await self.async_login_with_saved_state()
        except Exception as e:
            # A rejected saved token returns False above; anything that escapes
            # is network or server trouble.
            _LOGGER.warning(
                "Could not reach Google Keep to resume for user %s: %s",
                self._username_redacted,
                e,
            )
            raise GoogleKeepConnectionError(str(e)) from e
        if not resumed:
            if not await self.async_login_with_token():
                _LOGGER.error(
                    "All authentication methods failed for user: %s",
                    self._username_redacted,
                )
                return False

        _LOGGER.debug("Authentication successful for user: %s", self._username_redacted)
        return True

    async def async_login_with_saved_state(self) -> bool:
        """Log in to Google Keep using the saved state and token."""
        async with self._lock:
            return await self._async_login_with_saved_state_unlocked()

    async def _async_login_with_saved_state_unlocked(self) -> bool:
        """Log in using saved state while holding self._lock."""
        _LOGGER.debug(
            "Attempting login with saved state for user: %s", self._username_redacted
        )
        # Load the saved token and state
        (
            saved_token,
            saved_state,
            saved_username,
        ) = await self._async_load_state_and_token()

        # The token in the config entry is authoritative. A saved state for a
        # different token (an older one replaced by reauth, or a file left from
        # an earlier install) must not be used in its place.
        if saved_token and self._token and saved_token != self._token:
            _LOGGER.debug(
                "Saved state is for a different token; not using it for user: %s",
                self._username_redacted,
            )
            return False

        if saved_token and saved_state and saved_username:
            try:
                await self._hass.async_add_executor_job(
                    self._keep.authenticate, self._username, saved_token, saved_state
                )
                self._token = saved_token  # Use the saved token
                _LOGGER.debug(
                    "Successfully logged in with saved state for user %s",
                    self._username_redacted,
                )
            except gkeepapi.exception.LoginException as e:
                _LOGGER.error(
                    "Failed to resume Google Keep with token and state for user %s: %s",
                    self._username_redacted,
                    e,
                )
                return False
            except gkeepapi.exception.ResyncRequiredException:
                _LOGGER.warning(
                    "Full resync required for user %s", self._username_redacted
                )
                try:
                    await self._hass.async_add_executor_job(
                        self._keep.authenticate,
                        self._username,
                        saved_token,
                        None,
                        True,
                    )
                    self._token = saved_token
                    await self._async_save_state_and_token()
                    self._authenticated = True
                    return True
                except gkeepapi.exception.LoginException as e:
                    _LOGGER.error(
                        "Failed to login to Google Keep with token for user %s: %s",
                        self._username_redacted,
                        e,
                    )
                    return False
        else:
            _LOGGER.debug("No saved state found for user: %s", self._username_redacted)
            return False

        self._authenticated = True
        return True

    @property
    def username(self) -> str:
        """Return the username."""
        return self._username

    @property
    def token(self) -> str | None:
        """Return the stored token."""
        return self._token

    @staticmethod
    def authenticated_required(func):
        """Ensure the user is authenticated before calling the function."""

        @functools.wraps(func)
        async def wrapper(api_instance, *args, **kwargs):
            if not api_instance._authenticated:
                _LOGGER.error(
                    "Attempted to call %s without authentication for user: %s",
                    func.__name__,
                    api_instance._username_redacted,
                )
                raise Exception(
                    "Not authenticated with Google Keep. Please authenticate first."
                )
            return await func(api_instance, *args, **kwargs)

        return wrapper

    @authenticated_required
    async def async_create_todo_item(self, list_id: str, text: str) -> None:
        """Create a new item in a specified list in Google Keep."""
        _LOGGER.debug("Creating new todo item in list %s", list_id)
        async with self._lock:
            keep_list = await self._hass.async_add_executor_job(self._keep.get, list_id)
            if keep_list and isinstance(keep_list, gkeepapi.node.List):
                await self._hass.async_add_executor_job(
                    keep_list.add,
                    text,
                    False,
                    gkeepapi.node.NewListItemPlacementValue.Bottom,
                )
                _LOGGER.debug("Successfully created new todo item in list %s", list_id)
            else:
                _LOGGER.error(
                    "List with ID %s not found in Google Keep for user: %s",
                    list_id,
                    self._username_redacted,
                )
                raise Exception(f"List with ID {list_id} not found in Google Keep.")

    async def async_enable_state_persistence(self) -> None:
        """Start saving the token and Keep state, and save them now."""
        async with self._lock:
            self._persist_state = True
            await self._async_save_state_and_token()

    async def _async_save_state_and_token(self) -> None:
        """Save the current state, token, and username of Google Keep."""
        if not self._persist_state:
            _LOGGER.debug("Not saving state yet for user: %s", self._username_redacted)
            return
        _LOGGER.debug("Saving state and token for user: %s", self._username_redacted)
        state = await self._hass.async_add_executor_job(self._keep.dump)

        if not self._token:
            self._token = self._keep.getMasterToken()

        await self._store.async_save(
            {"token": self._token, "state": state, "username": self._username}
        )
        _LOGGER.debug("State and token saved for user: %s", self._username_redacted)

    async def _async_clear_token(self) -> None:
        """Clear the saved token."""
        _LOGGER.debug("Clearing token for user: %s", self._username_redacted)
        await self._store.async_save({"token": None, "username": None})
        _LOGGER.debug("Token cleared for user: %s", self._username_redacted)

    async def _async_load_state_and_token(
        self,
    ) -> tuple[str | None, str | None, str | None]:
        """Load the saved state and token of Google Keep."""
        _LOGGER.debug("Loading state and token for user: %s", self._username_redacted)
        data = await self._store.async_load()
        if not data:
            _LOGGER.debug(
                "No saved state or token found for user: %s", self._username_redacted
            )
            return None, None, None

        state = data.get("state")
        token = data.get("token")
        saved_username = data.get("username")
        _LOGGER.debug("Loaded state and token for user: %s", self._username_redacted)
        return token, state, saved_username

    @authenticated_required
    async def async_delete_todo_item(self, list_id: str, item_id: str) -> None:
        """Delete a specific item from a Google Keep list."""
        _LOGGER.debug("Deleting todo item %s from list %s", item_id, list_id)
        async with self._lock:
            keep_list = await self._hass.async_add_executor_job(self._keep.get, list_id)
            if keep_list and isinstance(keep_list, gkeepapi.node.List):
                item_to_delete = next(
                    (item for item in keep_list.items if item.id == item_id), None
                )
                if item_to_delete:
                    await self._hass.async_add_executor_job(item_to_delete.delete)
                    _LOGGER.debug(
                        "Item %s deleted from list %s in Google Keep",
                        item_id,
                        list_id,
                    )
                else:
                    _LOGGER.warning("Item %s not found in list %s", item_id, list_id)
            else:
                _LOGGER.error("List %s not found in Google Keep", list_id)

    @authenticated_required
    async def async_update_todo_item(
        self,
        list_id: str,
        item_id: str,
        new_text: str | None = None,
        checked: bool = False,
    ) -> None:
        """Update an existing item within a list in Google Keep."""
        _LOGGER.debug("Updating todo item %s in list %s", item_id, list_id)
        async with self._lock:
            keep_list = await self._hass.async_add_executor_job(self._keep.get, list_id)
            if keep_list and isinstance(keep_list, gkeepapi.node.List):
                for item in keep_list.items:
                    if item.id == item_id:
                        if new_text is not None:
                            item.text = new_text
                        if checked is not None:
                            item.checked = checked
                        _LOGGER.debug(
                            "Successfully updated item %s in list %s",
                            item_id,
                            list_id,
                        )
                        break
                else:
                    _LOGGER.warning("Item %s not found in list %s", item_id, list_id)
            else:
                _LOGGER.error("List %s not found in Google Keep", list_id)

    @authenticated_required
    async def async_move_todo_item(
        self,
        list_id: str,
        item_id: str,
        previous_uid: str | None = None,
    ) -> None:
        """Move a todo item to a new position in a Google Keep list."""
        async with self._lock:
            await self._async_move_todo_item_unlocked(list_id, item_id, previous_uid)

    async def _async_move_todo_item_unlocked(
        self,
        list_id: str,
        item_id: str,
        previous_uid: str | None = None,
    ) -> None:
        """Move a todo item while holding self._lock."""
        _LOGGER.debug(
            "Moving todo item %s to position after %s in list %s",
            item_id,
            previous_uid,
            list_id,
        )
        # Pull the latest server state first, so the reorder works on the
        # current items and doesn't re-upload stale copies of items that were
        # changed or deleted remotely since the last sync.
        await self._sync_with_google_keep()

        keep_list = self._keep.get(list_id)
        if keep_list and isinstance(keep_list, gkeepapi.node.List):
            # Find the item to move
            item_to_move = next(
                (item for item in keep_list.items if item.id == item_id), None
            )
            if not item_to_move:
                _LOGGER.warning("Item %s not found in list %s", item_id, list_id)
                return

            # Get all items in order
            all_items = list(keep_list.items)

            # Find the index of the item to move
            move_index = next(
                (i for i, item in enumerate(all_items) if item.id == item_id), None
            )
            if move_index is None:
                _LOGGER.warning("Item %s not found in list %s", item_id, list_id)
                return

            # Remove the item from its current position
            item_to_move = all_items.pop(move_index)

            # Find the target position (after previous_uid)
            if previous_uid is None:
                # Move to the beginning
                target_index = 0
            else:
                # Find the index of the previous item
                target_index = next(
                    (i for i, item in enumerate(all_items) if item.id == previous_uid),
                    -1,
                )
                if target_index == -1:
                    _LOGGER.warning(
                        "Previous item %s not found in list %s", previous_uid, list_id
                    )
                    return
                # Insert after the previous item
                target_index += 1

            # Insert the item at the target position
            all_items.insert(target_index, item_to_move)

            # Reorder items in Google Keep by updating their sort values.
            # The changes are synced when we call sync() below.
            await self._hass.async_add_executor_job(
                self.assign_sort_values, all_items, target_index
            )

            # Sync the changes to Google Keep
            try:
                await self._hass.async_add_executor_job(self._keep.sync)
                _LOGGER.debug(
                    "Successfully moved item %s to position after %s in list %s",
                    item_id,
                    previous_uid,
                    list_id,
                )
            except ResyncRequiredException:
                _LOGGER.warning(
                    "Resync required after moving item, performing full resync"
                )
                await self._hass.async_add_executor_job(self._keep.sync, True)
        else:
            _LOGGER.error("List %s not found in Google Keep", list_id)

    @authenticated_required
    async def fetch_all_lists(self) -> list[gkeepapi.node.List]:
        """Fetch all lists from Google Keep."""
        _LOGGER.debug("Fetching all lists from Google Keep")
        async with self._lock:
            # Ensure the API is synced
            try:
                await self._hass.async_add_executor_job(self._keep.sync)
            except ResyncRequiredException as e:
                _LOGGER.exception("Resync required, performing full resync: %s", e)
                await self._hass.async_add_executor_job(self._keep.sync, True)

            # Retrieve all lists
            lists = [
                note
                for note in self._keep.all()
                if isinstance(note, gkeepapi.node.List)
            ]
            _LOGGER.debug("Fetched %d lists from Google Keep", len(lists))
            return lists

    @exponential_backoff(
        max_retries=5,
        base_delay=1.0,
        backoff_factor=3.0,
        exceptions=(Exception,),
        # Google's answer on a revoked token won't change on retry, and
        # gkeepapi has already retried once by refreshing the access token
        no_retry=(gkeepapi.exception.LoginException,),
    )
    async def _sync_with_google_keep(self):
        """Sync with Google Keep using exponential backoff for retry."""
        try:
            await self._hass.async_add_executor_job(self._keep.sync)
            _LOGGER.debug("Successfully synced with Google Keep")
        except ResyncRequiredException as e:
            _LOGGER.exception("Resync required, performing full resync: %s", e)
            await self._hass.async_add_executor_job(self._keep.sync, True)

    async def _async_apply_list_options(
        self,
        keep_list: gkeepapi.node.List,
        sort_lists: bool,
        change_case: ListCase,
    ) -> bool:
        """Apply the case and auto-sort options to one list.

        Returns True if the list was changed and needs to be synced back.
        """
        list_changed = False

        # Change the case of the list items if necessary
        if change_case != ListCase.NO_CHANGE:
            if await self._hass.async_add_executor_job(
                self.change_list_case, keep_list.items, change_case
            ):
                list_changed = True
                _LOGGER.debug("Case changed for list: %s", keep_list.title)

        # Sort the lists if the option is enabled
        if sort_lists:
            unchecked: list[gkeepapi.node.ListItem] = keep_list.unchecked

            # Don't sort the list if it's already sorted
            if not self.is_list_sorted(unchecked):
                # Sort the items, case-insensitive by default
                await self._hass.async_add_executor_job(
                    keep_list.sort_items, lambda item: item.text.lower()
                )
                list_changed = True
                _LOGGER.debug("List sorted: %s", keep_list.title)

        return list_changed

    @authenticated_required
    async def async_sync_data(
        self,
        lists_to_sync: list[str],
        sort_lists=False,
        change_case: ListCase = ListCase.NO_CHANGE,
    ) -> tuple[list[gkeepapi.node.List], list[str]]:
        """Synchronize data only from configured lists with Google Keep."""
        async with self._lock:
            return await self._async_sync_data_unlocked(
                lists_to_sync, sort_lists, change_case
            )

    async def _async_sync_data_unlocked(
        self,
        lists_to_sync: list[str],
        sort_lists=False,
        change_case: ListCase = ListCase.NO_CHANGE,
    ) -> tuple[list[gkeepapi.node.List], list[str]]:
        """Synchronize configured lists while holding self._lock."""
        _LOGGER.debug("Starting sync for %d lists", len(lists_to_sync))
        lists_changed: bool = False
        deleted_list_ids: list[str] = []
        synced_lists: list[gkeepapi.node.List] = []

        try:
            await self._sync_with_google_keep()

            # Only get the lists that are configured to sync
            for list_id in lists_to_sync:
                keep_list: gkeepapi.node.List | None = (
                    await self._hass.async_add_executor_job(self._keep.get, list_id)
                )
                if (
                    keep_list is None
                    or keep_list.deleted is True
                    or keep_list.trashed is True
                ):
                    _LOGGER.warning(
                        "List with ID %s was not found or was moved to trash.",
                        list_id,
                    )
                    deleted_list_ids.append(list_id)
                    continue

                _LOGGER.debug("Processing list: %s", keep_list.title)
                if await self._async_apply_list_options(
                    keep_list, sort_lists, change_case
                ):
                    lists_changed = True

                synced_lists.append(keep_list)

            # If we made changes, we need to force an immediate resync
            # to ensure that the user's changes are not overwritten on
            # the next global sync interval
            if lists_changed:
                await self._hass.async_add_executor_job(self._keep.sync)
                _LOGGER.debug("Lists were modified, forced immediate resync completed")

            _LOGGER.debug("Sync completed, returning %d lists", len(synced_lists))

            # Persist the freshly synced state. Otherwise a restart restores
            # the snapshot from the last login, which can bring back items
            # that were deleted remotely since then.
            try:
                await self._async_save_state_and_token()
            except Exception as e:
                _LOGGER.warning("Failed to save Google Keep state: %s", e)

            self._last_synced = synced_lists
            self._has_synced = True
            return synced_lists, deleted_list_ids

        except gkeepapi.exception.LoginException as e:
            # The token was revoked or expired while running. Report it so the
            # user is asked for a new one, instead of serving stale lists.
            _LOGGER.error(
                "Google rejected the token for user %s: %s",
                self._username_redacted,
                e,
            )
            raise GoogleKeepAuthError(str(e)) from e
        except Exception as e:
            _LOGGER.error("Failed to sync with Google Keep: %s", e)
            if not self._has_synced:
                raise GoogleKeepConnectionError(str(e)) from e
            return (self._last_synced, [])

    @staticmethod
    def _single_item_sort_value(
        items: list[gkeepapi.node.ListItem], moved_index: int
    ) -> int | None:
        """Return a new sort value for items[moved_index] without touching neighbors."""
        others = items[:moved_index] + items[moved_index + 1 :]
        for item in others:
            sort_val = getattr(item, "sort", None)
            if not isinstance(sort_val, int) or isinstance(sort_val, bool):
                return None
        if any(others[i].sort <= others[i + 1].sort for i in range(len(others) - 1)):
            return None
        if moved_index == 0:
            return others[0].sort + 1000
        if moved_index == len(items) - 1:
            return others[-1].sort - 1000
        prev_sort = items[moved_index - 1].sort
        next_sort = items[moved_index + 1].sort
        return (prev_sort + next_sort) // 2 if prev_sort - next_sort > 1 else None

    @staticmethod
    def assign_sort_values(
        items: list[gkeepapi.node.ListItem], moved_index: int | None = None
    ) -> None:
        """Assign sort values so that the items keep the given order in Keep.

        Google Keep uses sort values to determine order and sorts in DESCENDING
        order, so the first item gets the highest value. When a single item is
        moved into an otherwise descending list and there is room between its
        new neighbors, only that moved item's sort value is updated so the rest
        of the list isn't marked dirty and re-uploaded.
        """
        if not items:
            return

        if len(items) > 1 and moved_index is not None and 0 <= moved_index < len(items):
            single_sort = GoogleKeepAPI._single_item_sort_value(items, moved_index)
            if single_sort is not None:
                if items[moved_index].sort != single_sort:
                    items[moved_index].sort = single_sort
                return

        existing_sorts = [
            item.sort for item in items if hasattr(item, "sort") and item.sort
        ]
        base_sort = (
            max(existing_sorts) if existing_sorts else int(time.time() * 1000000)
        )
        for i, item in enumerate(items):
            new_sort = base_sort - (i * 1000)
            if item.sort != new_sort:
                item.sort = new_sort

    @staticmethod
    def is_list_sorted(items: list[gkeepapi.node.ListItem]) -> bool:
        """Check if a list is sorted, case-insensitive by default."""
        return all(
            items[i].text.lower() <= items[i + 1].text.lower()
            for i in range(len(items) - 1)
        )

    @staticmethod
    def change_list_case(
        items: list[gkeepapi.node.ListItem], case_type: ListCase
    ) -> bool:
        """Change the case of all items in a list based on the specified case type."""
        list_changed = False

        for item in items:
            original_text = item.text
            new_text = GoogleKeepAPI.change_case(item.text, case_type)

            if original_text != new_text:
                item.text = new_text
                list_changed = True

        return list_changed

    @staticmethod
    def change_case(text: str, case_type: ListCase) -> str:
        """Change the case of the given text based on the specified case type."""
        if case_type == ListCase.UPPER:
            return text.upper()
        if case_type == ListCase.LOWER:
            return text.lower()
        if case_type == ListCase.SENTENCE:
            return text.capitalize()
        if case_type == ListCase.TITLE:
            return text.title()
        return text
