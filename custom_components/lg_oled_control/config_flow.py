"""Config flow for LG OLED Control integration."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from functools import partial
import logging
from typing import Any

import voluptuous as vol
from bscpylgtv import PyLGTVPairException
from websockets.exceptions import WebSocketException

from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.data_entry_flow import FlowResult

from .client import LGTVWebOsClient
from .const import CONF_CLIENT_KEY, DOMAIN, PAIRING_TIMEOUT

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Optional(CONF_NAME, default="LG TV"): str,
    }
)


class LGOLEDConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for LG OLED Control."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._host: str = ""
        self._name: str = ""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step - get device IP."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._host = user_input[CONF_HOST]
            self._name = user_input.get(CONF_NAME, "LG TV")

            # Check if already configured
            await self.async_set_unique_id(self._host)
            self._abort_if_unique_id_configured()

            # Move to pairing step
            return await self.async_step_pairing()

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_pairing(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the pairing step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # User confirmed they're ready - attempt pairing
            client_key = await self._async_pair(errors)
            if client_key is not None:
                return self.async_create_entry(
                    title=self._name,
                    data={
                        CONF_HOST: self._host,
                        CONF_NAME: self._name,
                        CONF_CLIENT_KEY: client_key,
                    },
                )

        return self.async_show_form(
            step_id="pairing",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={"host": self._host},
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> FlowResult:
        """Start pairing again after the TV refused the stored key."""
        self._host = entry_data[CONF_HOST]
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Pair again and store the new key on the existing entry."""
        errors: dict[str, str] = {}

        if user_input is not None:
            client_key = await self._async_pair(errors)
            if client_key is not None:
                return self.async_update_reload_and_abort(
                    self._get_reauth_entry(),
                    data_updates={CONF_CLIENT_KEY: client_key},
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={"host": self._host},
        )

    async def _async_pair(self, errors: dict[str, str]) -> str | None:
        """Pair with the TV; on failure, fill in errors and return None."""
        try:
            return await self._async_pair_tv()
        except PyLGTVPairException as err:
            _LOGGER.warning("TV at %s rejected pairing: %s", self._host, err)
            errors["base"] = "pairing_rejected"
        except asyncio.TimeoutError:
            # Before OSError: TimeoutError is an OSError subclass.
            errors["base"] = "timeout"
        except (OSError, WebSocketException):
            errors["base"] = "cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected error during pairing")
            errors["base"] = "unknown"
        return None

    async def _async_pair_tv(self) -> str:
        """Pair with the TV and return the client key it issues.

        The client gets no key and no key storage, so this always asks the
        TV for a fresh pairing. (The library's create() would load a key
        saved by an earlier pairing from its sqlite file and reuse it.)
        """
        # The constructor builds an SSL context (blocking disk I/O).
        client = await self.hass.async_add_executor_job(
            partial(
                LGTVWebOsClient,
                self._host,
                ping_interval=None,
                states=[],
                allow_pairing_prompt=True,
            )
        )

        try:
            await asyncio.wait_for(client.connect(), timeout=PAIRING_TIMEOUT)
            return client.client_key
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
