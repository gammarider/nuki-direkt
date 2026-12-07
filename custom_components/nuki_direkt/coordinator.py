"""DataUpdateCoordinator for nuki_direkt."""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING

import async_timeout

from bleak import BleakError
from bluetooth_data_tools import monotonic_time_coarse

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth.active_update_coordinator import (
    ActiveBluetoothDataUpdateCoordinator,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from pyNukiBT import NukiDevice, NukiConst

if TYPE_CHECKING:
    from bleak.backends.device import BLEDevice

_LOGGER = logging.getLogger(__name__)

DEVICE_STARTUP_TIMEOUT = 300

# Home Assistant only dispatches advertisements whose content changed. When the
# beacon keeps its "state changed" bit set after one of our own reads, further
# operations at the lock no longer change the advertisement, no callback
# arrives and the regular poll never runs. A timer therefore re-checks the
# last received beacon and polls if the bit stays set.
PENDING_FLAG_CHECK_INTERVAL = timedelta(seconds=60)
PENDING_FLAG_MAX_AGE = 30  # seconds; do not connect to a lock we do not hear
PENDING_FLAG_FAST_ATTEMPTS = 3  # forced polls at the check interval
PENDING_FLAG_SLOW_EVERY = 10  # afterwards only every n-th check


class NukiDataUpdateCoordinator(ActiveBluetoothDataUpdateCoordinator[None]):
    """Class to manage fetching Nuki data."""

    def __init__(
        self,
        hass: HomeAssistant,
        logger: logging.Logger,
        ble_device: BLEDevice,
        device: NukiDevice,
        base_unique_id: str,
        device_name: str,
        connectable: bool,
        security_pin: int = None,
    ) -> None:
        """Initialize global nuki data updater."""
        super().__init__(
            hass=hass,
            logger=logger,
            address=ble_device.address,
            needs_poll_method=self._needs_poll,
            poll_method=self._async_update,
            mode=bluetooth.BluetoothScanningMode.PASSIVE,
            connectable=connectable,
        )
        self.ble_device = ble_device
        self.device = device
        self.device_name = device_name
        self.base_unique_id = base_unique_id
        self.model = None
        self.last_nuki_log_entry = {"index" : 0}
        self._security_pin = security_pin
        self._unsubscribe_nuki_callbacks = None
        self._unsubscribe_pending_flag_check = None
        self._pending_flag_checks = 0

    @callback
    def _async_start(self) -> None:
        self._unsubscribe_nuki_callbacks = self.device.subscribe(
            self._nuki_device_callback
        )
        self._pending_flag_checks = 0
        self._unsubscribe_pending_flag_check = async_track_time_interval(
            self.hass, self._async_check_pending_flag, PENDING_FLAG_CHECK_INTERVAL
        )
        return super()._async_start()

    @callback
    def _async_stop(self) -> None:
        if self._unsubscribe_nuki_callbacks is not None:
            self._unsubscribe_nuki_callbacks()
        if self._unsubscribe_pending_flag_check is not None:
            self._unsubscribe_pending_flag_check()
            self._unsubscribe_pending_flag_check = None
        return super()._async_stop()

    @callback
    def _async_check_pending_flag(self, _now: datetime | None = None) -> None:
        """Poll when the beacon keeps signalling an unread state change."""
        if self.hass.is_stopping:
            return
        service_info = bluetooth.async_last_service_info(
            self.hass, self.address, connectable=True
        )
        if service_info is None:
            return
        beacon = service_info.manufacturer_data.get(76)
        if not beacon or beacon[0] != 0x02:
            # HomeKit advertisement or no beacon: says nothing about the bit.
            return
        if not beacon[-1] & 0x1:
            self._pending_flag_checks = 0
            return
        if monotonic_time_coarse() - service_info.time > PENDING_FLAG_MAX_AGE:
            return
        device = self.device
        if (
            device._operation_lock.locked()
            or device._connect_lock.locked()
            or device._update_state_lock.locked()
        ):
            return
        self._pending_flag_checks += 1
        # First sighting: the regular advertisement-triggered poll may still
        # be on its way. Only a bit that survives a full interval is stale.
        attempt = self._pending_flag_checks - 1
        if attempt < 1:
            return
        if (
            attempt > PENDING_FLAG_FAST_ATTEMPTS
            and (attempt - PENDING_FLAG_FAST_ATTEMPTS) % PENDING_FLAG_SLOW_EVERY
        ):
            return
        self.logger.warning(
            "Nuki %s: state-changed bit still set without a Bluetooth callback; "
            "polling (attempt %s)",
            self.address,
            attempt,
        )
        self.ble_device = service_info.device
        self._last_service_info = service_info
        self._debounced_poll.async_schedule_call()

    @callback
    def _nuki_device_callback(self, command: NukiConst.NukiCommand = None) -> None:
        self.async_update_listeners()

    @callback
    def _needs_poll(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        seconds_since_last_poll: float | None,
    ) -> bool:
        return self.device.poll_needed(seconds_since_last_poll)

    async def _async_update(
        self, service_info: bluetooth.BluetoothServiceInfoBleak = None
    ) -> None:
        """Poll the device."""
        if service_info:
            self.device.set_ble_device(service_info.device)
        await self.device.update_state()
        await self.async_get_last_action_log_entry()

    @callback
    def _async_handle_bluetooth_event(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        """Handle a Bluetooth event."""
        self.ble_device = service_info.device
        self.device.parse_advertisement_data(
            service_info.device, service_info.advertisement
        )
        super()._async_handle_bluetooth_event(service_info, change)

    async def async_wait_ready(self) -> bool:
        """Wait for the device to be ready."""
        with contextlib.suppress(asyncio.TimeoutError):
            async with async_timeout.timeout(DEVICE_STARTUP_TIMEOUT):
                try:
                    await self._async_update()
                except BleakError:
                    return False
                return True
        return False

    async def async_get_last_action_log_entry(self):
        """Get the last action log entry."""
        if self._security_pin is not None: #security pin can be 0, so check for None
            # get the latest log entry
            # todo: check if Nuki logging is enabled
            logs = await self.device.request_log_entries(
                security_pin=self._security_pin, count=1
            )
            if logs:
                if logs[0].type in [NukiConst.LogEntryType.LOCK_ACTION, NukiConst.LogEntryType.KEYPAD_ACTION]:
                    # todo: handle other log types
                    self.last_nuki_log_entry = logs[0]
                elif logs[0].index > self.last_nuki_log_entry["index"]:
                    # if there are new log entries, get max 10 entries
                    logs = await self.device.request_log_entries(
                        security_pin=self._security_pin,
                        count=min(10, logs[0].index - self.last_nuki_log_entry["index"]),
                        start_index=logs[0].index,
                    )
                    for log in logs:
                        if log.type in [NukiConst.LogEntryType.LOCK_ACTION, NukiConst.LogEntryType.KEYPAD_ACTION]:
                            self.last_nuki_log_entry = log
                            break

