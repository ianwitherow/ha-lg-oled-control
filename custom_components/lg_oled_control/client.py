"""Hardened WebOsClient subclass for LG OLED Control.

bscpylgtv 0.5.2's connection teardown is broken on Python 3.11+ in ways that
leave a permanently corrupted client after a disconnect:

- ``connect_handler``'s cleanup passes state-update-callback *coroutines* to
  ``asyncio.wait``, which raises ``TypeError`` on Python 3.11+ and skips the
  client's post-disconnect reset (``connection``, ``connect_task``,
  ``handler_tasks``, ``futures``, ...). The client can then report
  ``is_connected() == True`` with a closed socket indefinitely: commands fail
  with ``ConnectionClosedOK`` and the TV reads as permanently on.
- ``set_power_state`` reacts to the TV reporting standby by calling
  ``disconnect()`` from inside a consumer callback task. The teardown cancels
  that same callback task, the ``CancelledError`` is swallowed inside
  ``disconnect()``, and the consumer handler deadlocks forever ("Task was
  destroyed but it is pending!" in HA's log).
- ``ping_handler`` only pings while the TV reports on, so a connection that
  dies silently while the TV is in standby is never detected.

This subclass avoids all three without patching the library:

- State updates are delivered through a plain synchronous callback instead of
  ``register_state_update_callback``, so ``state_update_callbacks`` stays
  empty and the teardown path never sees a coroutine: cleanup completes and
  the client resets itself on every disconnect.
- ``set_power_state`` just records the state. The coordinator owns the
  connection lifecycle; a TV in standby may keep a live connection, which
  makes power-on push instantly.
- ``ping_handler`` always pings, so a dead connection is torn down within
  ping_interval + ping_timeout regardless of reported power state.

Registration is also replaced (``_async_register``). Upstream ignores the
TV's reply whenever a client key is already set, so a TV refusing the key
looked like a working connection whose subscriptions all failed, and the
integration showed the TV as off instead of reporting the refusal. That
logic sits in the middle of ``connect_handler``, so ``connect_handler`` is
copied from upstream 0.5.2 with only the registration swapped out. Re-diff
it against upstream when bumping bscpylgtv.

Pairing uses an unsigned manifest: LG now blacklists the certificate in the
signed manifest bscpylgtv ships (403 "blacklisted certificate detected").
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable
import json
import logging
import re
from typing import Any

import websockets
from bscpylgtv import WebOsClient
from bscpylgtv import endpoints as ep
from bscpylgtv.exceptions import (
    PyLGTVCmdError,
    PyLGTVCmdException,
    PyLGTVPairException,
    PyLGTVServiceNotFoundError,
)
from bscpylgtv.manifest import MANIFEST

_LOGGER = logging.getLogger(__name__)


def _build_unsigned_manifest() -> dict[str, Any]:
    """Return bscpylgtv's manifest without the signed block or signature.

    The signed block's permissions move into the normal list, the approach
    Home Assistant's own webostv library uses.
    """
    manifest = copy.deepcopy(MANIFEST)
    signed = manifest.pop("signed", {})
    manifest.pop("signatures", None)
    manifest["permissions"] = list(
        dict.fromkeys([*manifest["permissions"], *signed.get("permissions", [])])
    )
    return manifest


# Built once and shared by every client; nothing mutates it.
UNSIGNED_MANIFEST = _build_unsigned_manifest()

# Sound settings tracked through the sound_settings state. soundOutputDigital
# is Sound > Advanced > Digital Sound Output: "auto", "pcm" or "passThrough".
SOUND_SETTING_KEYS = ["soundOutputDigital"]

_MAC_RE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")


class LGTVWebOsClient(WebOsClient):
    """WebOsClient with safe teardown, strict registration, always-on pings."""

    def __init__(
        self,
        *args: Any,
        on_state_change: Callable[[], None] | None = None,
        allow_pairing_prompt: bool = False,
        **kwargs: Any,
    ) -> None:
        """Initialize the client.

        With allow_pairing_prompt, a pairing prompt on the TV is waited on
        until the user answers it (config flow). Without it, a TV that asks
        to pair again fails the connect with PyLGTVPairException, so
        background reconnects never leave prompts on screen.
        """
        super().__init__(*args, **kwargs)
        # Keep a manifest loaded from manifest_file_path; replace the default.
        if self.manifest is MANIFEST:
            self.manifest = UNSIGNED_MANIFEST
        self._on_state_change = on_state_change
        self._allow_pairing_prompt = allow_pairing_prompt
        self._sound_settings: dict[str, Any] = {}

    @property
    def sound_settings(self) -> dict[str, Any]:
        """Return the sound settings pushed by the TV (SOUND_SETTING_KEYS)."""
        return self._sound_settings

    def _notify(self) -> None:
        """Notify the owner of a state change (sync, event-loop safe)."""
        if self._on_state_change is not None and self.doStateUpdate:
            self._on_state_change()

    async def set_power_state(self, payload: Any) -> None:
        """Record the TV power state without upstream's auto-disconnect."""
        self._power_state = {"state": payload.get("state", "Unknown")}
        self._notify()

    async def set_current_app_state(self, appId: Any) -> None:
        """Record the current app; skip upstream's channel subscriptions."""
        self._current_appId = appId
        self._notify()

    async def set_picture_settings_state(self, picture_settings: Any) -> None:
        """Record picture settings pushed by the TV."""
        if isinstance(self._picture_settings, dict) and isinstance(
            picture_settings, dict
        ):
            self._picture_settings.update(picture_settings)
        else:
            self._picture_settings = picture_settings
        self._notify()

    async def subscribe_sound_settings(
        self, callback: Callable[[Any], Any]
    ) -> dict[str, Any] | None:
        """Subscribe to sound settings, tolerating a TV that refuses.

        connect_handler only tolerates PyLGTVCmdError from a subscription.
        A plain PyLGTVCmdException (e.g. returnValue false from a model
        without these keys) would fail the whole connection, so the TV is
        just left without sound settings instead.
        """

        async def settings(payload: dict[str, Any]) -> None:
            await callback(payload.get("settings"))

        try:
            return await self.subscribe(
                settings,
                ep.GET_SYSTEM_SETTINGS,
                payload={"category": "sound", "keys": SOUND_SETTING_KEYS},
            )
        except PyLGTVCmdException as err:
            _LOGGER.debug("TV at %s refused sound settings: %s", self.ip, err)
            return None

    async def set_sound_settings_state(self, sound_settings: Any) -> None:
        """Record sound settings pushed by the TV."""
        if isinstance(sound_settings, dict):
            self._sound_settings.update(sound_settings)
        self._notify()

    async def get_mac_addresses(self) -> list[str]:
        """Return the TV's wired and Wi-Fi MAC addresses (for Wake-on-LAN)."""
        res = await self.request("com.webos.service.connectionmanager/getinfo")
        macs = []
        for info in ("wiredInfo", "wifiInfo"):
            mac = str((res.get(info) or {}).get("macAddress", "")).lower()
            if _MAC_RE.fullmatch(mac) and mac not in macs:
                macs.append(mac)
        return macs

    async def ping_handler(self, ws: Any) -> None:
        """Keep-alive that pings regardless of reported power state."""
        try:
            while True:
                await asyncio.sleep(self.ping_interval)
                ping_waiter = await ws.ping()
                await asyncio.wait_for(ping_waiter, timeout=self.ping_timeout)
        except (
            asyncio.TimeoutError,
            asyncio.CancelledError,
            websockets.exceptions.ConnectionClosedError,
            websockets.exceptions.ConnectionClosedOK,
        ):
            pass

    async def _async_register(self, ws: Any) -> None:
        """Register with the TV, raising PyLGTVPairException if it refuses.

        Upstream skips every check once a client key is set, and saves a
        newly issued key to self.storage, which is None when the key is
        passed in rather than loaded.
        """
        await ws.send(json.dumps(self.registration_msg()))
        response = json.loads(await ws.recv())

        if (
            response.get("type") == "response"
            and response.get("payload", {}).get("pairingType") == "PROMPT"
        ):
            if not self._allow_pairing_prompt:
                raise PyLGTVPairException(
                    "TV did not accept the client key and asked to pair again"
                )
            # Blocks until the user answers the prompt on the TV.
            response = json.loads(await ws.recv())

        if response.get("type") == "error":
            error = str(response.get("error", ""))
            # 4xx is a refusal (e.g. 403 "blacklisted certificate detected",
            # or the user declining the prompt). Anything else may just be
            # the TV not being ready, so treat it like a failed connection.
            if error.startswith("4"):
                raise PyLGTVPairException(error)
            raise PyLGTVCmdException(f"Registration failed: {error}")

        if response.get("type") != "registered":
            raise PyLGTVCmdException(
                f"Unexpected registration reply: {response.get('type')}"
            )

        client_key = response.get("payload", {}).get("client-key")
        if client_key and client_key != self.client_key:
            self.client_key = client_key
            if self.storage is not None:
                await self.storage.set_key(self.ip, client_key)
        if not self.client_key:
            raise PyLGTVPairException("TV did not issue a client key")

    async def connect_handler(self, res: asyncio.Future) -> None:
        """Upstream 0.5.2 connect_handler with registration replaced.

        Only the registration block (now _async_register) and the retry
        print (now a debug log) differ from upstream.
        """
        ws = None
        try:
            # Try connecting up to 5 times to mitigate transient timeouts
            for attempt in range(self.connect_retry_attempts):
                try:
                    ws = await asyncio.wait_for(
                        websockets.connect(
                            f"{self.proto}://{self.ip}:{self.port}",
                            ping_interval=None,
                            close_timeout=self.timeout_connect,
                            max_size=None,
                            ssl=self._ssl_context,
                        ),
                        timeout=self.timeout_connect,
                    )
                    break
                except asyncio.TimeoutError:
                    if attempt < self.connect_retry_attempts - 1:
                        await asyncio.sleep(self.connect_retry_interval_ms / 1000)
                        _LOGGER.debug("Connection attempt: %s", attempt + 2)
                        continue
                    else:
                        raise

            if self.getHelloInfo:
                # send hello
                await ws.send(json.dumps({"id": "hello", "type": "hello"}))
                raw_response = await ws.recv()
                response = json.loads(raw_response)

                if response["type"] == "hello":
                    self._hello_info = response["payload"]
                else:
                    raise PyLGTVPairException("Unable to say hello")

            await self._async_register(ws)

            self.handler_tasks.add(asyncio.create_task(self.consumer_handler(ws)))

            if self.ping_interval is not None and self.ping_timeout is not None:
                self.handler_tasks.add(asyncio.create_task(self.ping_handler(ws)))

            self.connection = ws

            if self.states:
                selectedStates = self.states
                # set static states, possible values: ["system_info", "software_info"]
                staticStates = selectedStates.intersection(self.STATIC_STATES)
                if staticStates:
                    for stateElem in staticStates:
                        stateResult = await asyncio.gather(
                            getattr(self, f"get_{stateElem}")()
                        )
                        setattr(self, f"_{stateElem}", (stateResult or [None])[0])
                        selectedStates.remove(stateElem)

                # subscribe to state updates, avoid partial updates during
                # initial subscription
                subscribe_coros = set()
                if selectedStates:
                    for stateElem in selectedStates:
                        subscriber = f"subscribe_{stateElem}"
                        setter = f"set_{stateElem}_state"

                        if callable(getattr(self, subscriber, None)) and callable(
                            getattr(self, setter, None)
                        ):
                            subscribe_coros.add(
                                getattr(self, subscriber)(getattr(self, setter))
                            )

                if subscribe_coros:
                    subscribe_tasks = set()

                    for coro in subscribe_coros:
                        subscribe_tasks.add(asyncio.create_task(coro))

                    await asyncio.wait(subscribe_tasks)

                    for task in subscribe_tasks:
                        try:
                            task.result()
                        except (PyLGTVCmdError, PyLGTVServiceNotFoundError):
                            pass

            # set placeholder power state if not available
            if not self._power_state:
                self._power_state = {"state": "Unknown"}

            self.doStateUpdate = True

            if self.state_update_callbacks:
                await self.do_state_update_callbacks()

            res.set_result(True)

            await asyncio.wait(self.handler_tasks, return_when=asyncio.FIRST_COMPLETED)

        except Exception as ex:
            if not res.done():
                res.set_exception(ex)
        finally:
            for task in self.handler_tasks:
                if not task.done():
                    task.cancel()

            for future in self.futures.values():
                future.cancel()

            closeout = set()
            closeout.update(self.handler_tasks)

            if ws is not None:
                closeout.add(asyncio.create_task(ws.close()))

            if self.input_connection is not None:
                closeout.add(asyncio.create_task(self.input_connection.close()))

            for callback in self.state_update_callbacks:
                closeout.add(callback(self))

            if closeout:
                closeout_task = asyncio.create_task(asyncio.wait(closeout))

                while not closeout_task.done():
                    try:
                        await asyncio.shield(closeout_task)
                    except asyncio.CancelledError:
                        pass

            self.connection = None
            self.input_connection = None
            self.connect_task = None
            self.connect_result = None
            self.handler_tasks = set()
            self.callbacks = {}
            self.futures = {}
            self.state_update_callbacks = []
            self.doStateUpdate = False

            self._power_state = {}
            self._current_appId = None
            self._muted = None
            self._volume = None
            self._current_channel = None
            self._channel_info = None
            self._channels = None
            self._apps = {}
            self._extinputs = {}
            self._system_info = None
            self._software_info = None
            self._hello_info = None
            self._calibration_info = {}
            self._sound_output = None
            self._picture_settings = None
