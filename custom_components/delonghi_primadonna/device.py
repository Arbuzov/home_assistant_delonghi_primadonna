"""Delongi primadonna device description"""
import asyncio
import copy

try:
    from enum import StrEnum
except ImportError:  # pragma: no cover - fallback for older Home Assistant
    from homeassistant.backports.enum import StrEnum

import logging
import time
import uuid
from binascii import crc_hqx, hexlify
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import IntFlag

from bleak.exc import BleakDBusError, BleakError
from bleak_retry_connector import (BleakClientWithServiceCache,
                                   establish_connection)
from homeassistant.components import bluetooth
from homeassistant.const import CONF_MAC, CONF_MODEL, CONF_NAME
from homeassistant.core import HomeAssistant

from .const import (AMERICANO_OFF, AMERICANO_ON, AVAILABLE_PROFILES,
                    BASE_COMMAND, BEVERAGE_NONE, BYTES_AUTOPOWEROFF_COMMAND,
                    BYTES_LOAD_PROFILES, BYTES_LOAD_SWITCHES, BYTES_POWER,
                    BYTES_POWER_OFF, BYTES_POWER_ON_XOR,
                    BYTES_STATISTICS_COMMAND, BYTES_SWITCH_COMMAND,
                    BYTES_TIME_COMMAND, BYTES_WATER_HARDNESS_COMMAND,
                    BYTES_WATER_TEMPERATURE_COMMAND, CHECKSUM_CRC16,
                    CHECKSUM_XOR, COFFE_OFF, COFFE_ON,
                    COFFEE_GROUNDS_CONTAINER_CLEAN,
                    COFFEE_GROUNDS_CONTAINER_DETACHED,
                    COFFEE_GROUNDS_CONTAINER_FULL, COMMAND_NAMES,
                    CONTROLL_CHARACTERISTIC, DEBUG, DEFAULT_DEVICE_NAME,
                    DEFAULT_IMAGE_URL, DEVICE_READY, DEVICE_STATUS,
                    DEVICE_TURNOFF, DOMAIN, DOPPIO_OFF, DOPPIO_ON,
                    ESPRESSO2_OFF, ESPRESSO2_ON, ESPRESSO_OFF, ESPRESSO_ON,
                    HOTWATER_OFF, HOTWATER_ON, LONG_OFF, LONG_ON,
                    MACHINE_STATUS, MONITOR_LONG_ALARMS_INDEX,
                    MONITOR_LONG_CADDY_SWITCH, MONITOR_LONG_IGNORED_SWITCHES,
                    MONITOR_LONG_MIN_LENGTH, MONITOR_LONG_PROGRESS_INDEX,
                    MONITOR_LONG_STATUS_INDEX, MONITOR_LONG_SWITCHES_INDEX,
                    NAME_CHARACTERISTIC, NOZZLE_STATE, PARAM_SWITCHES,
                    START_COFFEE, STATISTIC_COFFEE_WITH_MILK,
                    STATISTIC_MILK_CLEANING, STATISTICS_CONTIGUOUS, STEAM_OFF,
                    STEAM_ON, SWITCH_BIT_CUP_LIGHT, SWITCH_BIT_ENERGY_SAVE,
                    SWITCH_BIT_SOUNDS, WATER_SHORTAGE, WATER_TANK_DETACHED,
                    XOR_CHECKSUM_SEED, XOR_CLOCK_HOUR_PARAM,
                    XOR_CLOCK_MINUTE_PARAM, XOR_COFFEE_STATISTICS,
                    XOR_MILK_BEVERAGE_STATISTICS, XOR_MILK_CLEANING_STATISTIC,
                    XOR_STATISTICS_REQUESTS, XOR_STATUS_PROBE)
from .machine_switch import MachineSwitch, parse_switches
from .model import get_machine_model

_LOGGER = logging.getLogger(__name__)

# Seconds between two status requests (0x75), see #287.
STATUS_UPDATE_INTERVAL = 25
# Longest a status request may take before it is abandoned, so a BLE call
# that never returns cannot block every later poll.
STATUS_UPDATE_TIMEOUT = 20


class DeviceNotVisible(BleakError):
    """Home Assistant has no connectable Bluetooth device for the address.

    Raised when ``bluetooth.async_ble_device_from_address`` returns nothing.
    That is what a machine that is switched off looks like, which makes it
    the common case and not worth a warning on every poll. The same lookup
    also comes back empty for a mistyped MAC, a dead adapter, an offline
    Bluetooth proxy and a Bluetooth integration that is not loaded, so the
    condition is "not visible", not "off". A user action that fails because
    of it is still reported at error level by ``send_command``.

    Subclasses BleakError so existing handlers keep working.
    """


START_BYTE = 0xD0
# Seconds to wait for a reply to XOR_STATUS_PROBE after connecting.
CHECKSUM_PROBE_TIMEOUT = 3
# While the checksum is unknown, probe again at most this often (seconds)
CHECKSUM_REPROBE_INTERVAL = 60
# Monitor frame machine state of a turned off machine
MACHINE_STATE_OFF = 0
PROFILE_REPLY_TIMEOUT = 5
# Layout of a profile names reply (0xA4), as _parse_profile_response reads
# it: a 4-byte header, then a 20-byte name and one more byte per profile
PROFILE_NAMES_HEADER = 4
PROFILE_NAME_SIZE = 20
PROFILE_NAME_STRIDE = 21


def xor_checksum(data) -> int:
    """One-byte checksum: XOR of every byte, XORed with 0x55."""
    value = XOR_CHECKSUM_SEED
    for byte in data:
        value ^= byte
    return value


def has_valid_xor_checksum(packet: bytes) -> bool:
    """Whether a frame ends with a valid one-byte checksum."""
    return len(packet) >= 3 and xor_checksum(packet[:-1]) == packet[-1]


def is_xor_status_reply(packet: bytes) -> bool:
    """Whether a frame is the reply XOR_STATUS_PROBE asks for.

    A one-byte checksum machine answers it with a 27-byte status frame
    (0x75). Nothing else proves the one-byte mode: any frame passes the
    one-byte check one time in 256.
    """
    return (
        len(packet) >= MONITOR_LONG_MIN_LENGTH
        and packet[2] == 0x75
        and has_valid_xor_checksum(packet)
    )


def sign_crc16(message) -> bytearray:
    """Return a CRC-16 layout frame with its last two bytes signed."""
    frame = bytearray(message)
    crc = crc_hqx(frame[:-2], 0x1D0F)
    frame[-2:] = crc.to_bytes(2, byteorder='big')
    return frame


def to_xor_frame(message) -> bytearray:
    """Convert a CRC-16 layout command to the one-byte checksum layout.

    The CRC takes two bytes and the one-byte checksum one, so the frame
    loses a byte and its length byte goes down by one.
    """
    frame = bytearray(message[:-1])
    frame[1] -= 1
    frame[-1] = xor_checksum(frame[:-1])
    return frame


def to_crc16_frame(packet: bytes) -> bytes:
    """Convert a one-byte checksum reply to the CRC-16 layout.

    Everything that reads replies (byte offsets, length checks, the CRC
    trailer) was written for the CRC-16 layout, so a reply is converted
    once, when it arrives, instead of teaching every parser both layouts.
    """
    frame = bytearray(packet[:-1])
    frame[1] += 1
    frame.extend(b'\x00\x00')
    return bytes(sign_crc16(frame))


@dataclass
class MonitorData:
    """Monitor Data structure"""
    switches: int
    alarms: int
    status: int
    sub_status: int
    nozzle_state: int
    percentage: int = 0


def describe_command(message) -> str:
    """Name a command for log messages, falling back to its type byte."""
    if len(message) < 3:
        return 'unknown'
    return COMMAND_NAMES.get(message[2], f'0x{message[2]:02x}')


def long_frame_switches(data: bytes) -> int:
    """Switch bits of a 27-byte monitor frame, in the short frame's order."""
    i = MONITOR_LONG_SWITCHES_INDEX
    return (data[i] + (data[i + 1] << 8)) & ~MONITOR_LONG_IGNORED_SWITCHES


def parse_monitor_data(data: bytes) -> MonitorData | None:
    """Parse Monitor Data packet (v1 0x70 or v2 0x75)"""
    if len(data) < 3:
        return None

    answer_id = data[2]

    # Defaults
    switches = 0
    alarms = 0
    status = 0
    sub_status = 0
    nozzle_state = -1
    percentage = 0

    if answer_id == 0x75 and len(data) >= MONITOR_LONG_MIN_LENGTH:
        # 27-byte frame (one-byte checksum machines, issue #189); see
        # MONITOR_LONG_* in const.py. Reading it as the short frame showed
        # these machines as "descaling" whenever they were on.
        status = data[MONITOR_LONG_STATUS_INDEX]
        # The phase of the running program: 7 then 11 while a flat white
        # poured its milk, with the state still "ready"
        sub_status = data[MONITOR_LONG_STATUS_INDEX + 1]
        i = MONITOR_LONG_SWITCHES_INDEX
        if (data[i] + (data[i + 1] << 8)) & MONITOR_LONG_CADDY_SWITCH:
            # Byte 4 stays 0 on these machines: the caddy is a switch bit
            nozzle_state = 3 if status == 12 else 2
        else:
            nozzle_state = 0
        percentage = data[MONITOR_LONG_PROGRESS_INDEX]
        switches = long_frame_switches(data)
        i = MONITOR_LONG_ALARMS_INDEX
        alarms = data[i] + (data[i + 1] << 8)

    elif answer_id == 0x75:  # MonitorDataV2
        if len(data) < 14:
            return None
        # Switches: Bytes 5, 6 (Little Endian)
        switches = data[5] + (data[6] << 8)

        # Alarms: Bytes 7, 8, 12, 13 (Little Endian in blocks)
        # Based on MonitorDataV2.b():
        # iS = z.S(bArr[7]) + (z.S(bArr[8]) << 8) + (z.S(bArr[12]) << 16) + \
        # (z.S(bArr[13]) << 24)
        alarms = (data[7]
                  + (data[8] << 8)
                  + (data[12] << 16)
                  + (data[13] << 24))

        # Status/State: Byte 9
        status = data[9]

        # SubStatus: Byte 10
        sub_status = data[10]

        # Nozzle State: Byte 4 (from MonitorDataV2.a())
        nozzle_state = data[4]

        # Dispensing progress: byte 11 carries the percentage
        # (see longshot MonitorV2Response)
        percentage = data[11]

    elif answer_id == 0x70:  # MonitorData (v1)
        if len(data) < 11:
            return None

        # Switches: Bytes 9, 10
        # Based on MonitorData.g(): bArr[9] + (bArr[10] << 8)
        switches = data[9] + (data[10] << 8)

        # Alarms: Bytes 4, 5
        # Based on MonitorData.b(): bArr[4] + (bArr[5] << 8)
        alarms = data[4] + (data[5] << 8)

        # Status/State: Byte 8
        # Based on MonitorData.f(): bArr[8]
        status = data[8]

        # SubStatus: Byte 9
        # Based on MonitorData.e(): bArr[9]
        # Note: Byte 9 is also used for switches low byte?
        # MonitorData.g (Switches) uses 9, 10.
        # MonitorData.e (SubState/Aux) uses 9.
        # We will extract it as sub_status anyway.
        sub_status = data[9]

        # Nozzle State: a() returns -1 for v1.
        nozzle_state = -1

    else:
        return None

    return MonitorData(
        switches, alarms, status, sub_status, nozzle_state, percentage
    )


class BeverageEntityFeature(IntFlag):
    """Supported features of the beverage entity"""

    MAKE_BEVERAGE = 1
    SET_TEMPERATURE = 2
    SET_INTENCE = 4


class AvailableBeverage(StrEnum):
    """Coffee machine available beverages"""

    NONE = BEVERAGE_NONE
    STEAM = 'steam'
    LONG = 'long'
    COFFEE = 'coffee'
    DOPIO = 'dopio'
    HOTWATER = 'hot_water'
    ESPRESSO = 'espresso'
    AMERICANO = 'americano'
    ESPRESSO2 = 'espresso2'


class NotificationType(StrEnum):
    """Coffee machine notification types"""

    STATUS = 'status'
    PROCESS = 'process'


class BeverageCommand:
    """Coffee machine beverage commands"""

    def __init__(self, on, off):
        self.on = on
        self.off = off


class BeverageNotify:
    """Coffee machine beverage notifications"""

    def __init__(self, kind, description):
        self.kind = str(kind)
        self.description = str(description)


class DeviceSwitches:
    """All binary switches for the device"""

    def __init__(self):
        self.sounds = False
        self.energy_save = False
        self.cup_light = False
        self.filter = False
        self.is_on = False


# Longest frame the machine accepts in one write; see send_command
MAX_WRITE_LENGTH = 20

BEVERAGE_COMMANDS = {
    AvailableBeverage.NONE: BeverageCommand(DEBUG, DEBUG),
    AvailableBeverage.STEAM: BeverageCommand(STEAM_ON, STEAM_OFF),
    AvailableBeverage.LONG: BeverageCommand(LONG_ON, LONG_OFF),
    AvailableBeverage.COFFEE: BeverageCommand(COFFE_ON, COFFE_OFF),
    AvailableBeverage.DOPIO: BeverageCommand(DOPPIO_ON, DOPPIO_OFF),
    AvailableBeverage.HOTWATER: BeverageCommand(HOTWATER_ON, HOTWATER_OFF),
    AvailableBeverage.ESPRESSO: BeverageCommand(ESPRESSO_ON, ESPRESSO_OFF),
    AvailableBeverage.AMERICANO: BeverageCommand(AMERICANO_ON, AMERICANO_OFF),
    AvailableBeverage.ESPRESSO2: BeverageCommand(ESPRESSO2_ON, ESPRESSO2_OFF),
}

# Map recipe IDs from MachinesModels.json to existing hardcoded commands
RECIPE_ID_TO_BEVERAGE = {
    1: AvailableBeverage.ESPRESSO,     # Espresso Coffee
    2: AvailableBeverage.COFFEE,       # Regular Coffee
    3: AvailableBeverage.LONG,         # Long Coffee
    4: AvailableBeverage.ESPRESSO2,    # 2X Espresso Coffee
    5: AvailableBeverage.DOPIO,        # Doppio+
    6: AvailableBeverage.AMERICANO,    # Americano
    16: AvailableBeverage.HOTWATER,    # Hot Water
    17: AvailableBeverage.STEAM,       # Steam
}


def _build_stop_command(recipe_id: int) -> list[int]:
    """Build a stop command for any recipe ID."""
    return [0x0D, 0x08, 0x83, 0xF0, recipe_id & 0xFF, 0x02, 0x06, 0x00, 0x00]


# Byte 5 of a 0x83 beverage frame says what to do with the beverage.
# Coffee Link sets the top bit in one untraced case, so mask it off.
BEVERAGE_TRIGGER_START = 0x01


def _is_beverage_start(frame) -> bool:
    """Whether a frame starts a beverage, which is not safe to repeat.

    Stops (trigger 0x02, as _build_stop_command sends) and saves
    (trigger 0x00) can be sent twice without harm.
    """
    return (
        len(frame) > 5
        and frame[2] == 0x83
        and frame[5] & 0x7F == BEVERAGE_TRIGGER_START
    )


# Power-on of one-byte checksum machines (BYTES_POWER_ON_XOR)
POWER_ON_XOR = 0x82


def _is_unsafe_to_repeat(frame) -> bool:
    """Whether a frame must not be sent again after a failed write.

    A beverage start, and the power-on of one-byte checksum machines:
    nothing shows that the machine takes it twice without harm.
    """
    return _is_beverage_start(frame) or (
        len(frame) > 2 and frame[2] == POWER_ON_XOR
    )


def _build_start_command(recipe_id: int, coffee_qty: int = 0,
                         milk_qty: int = 0) -> list[int]:
    """Build a generic start command for a recipe.

    The command structure varies by recipe type, but this covers the common
    coffee-only and milk-drink patterns observed from the DeLonghi protocol.
    """
    rid = recipe_id & 0xFF

    if milk_qty <= 0:
        # Coffee-only format
        return [
            0x0D, 0x0D, 0x83, 0xF0, rid, 0x01,
            0x01, 0x00, coffee_qty & 0xFF,
            0x00, 0x00, 0x06, 0x00, 0x00,
        ]

    # Milk drink format (observed for cappuccino-like beverages)
    milk_lo = milk_qty & 0xFF
    milk_hi = (milk_qty >> 8) & 0xFF
    return [
        0x0D, 0x0F, 0x83, 0xF0, rid, 0x01,
        0x01, 0x00, coffee_qty & 0xFF,
        0x02, 0x02, milk_hi, milk_lo,
        0x06, 0x00, 0x00,
    ]


DEVICE_NOTIFICATION = {
    str(bytearray(DEVICE_READY)): BeverageNotify(
        NotificationType.STATUS, 'DeviceOK'
    ),
    str(bytearray(DEVICE_TURNOFF)): BeverageNotify(
        NotificationType.STATUS, 'DeviceOFF'
    ),
    str(bytearray(WATER_TANK_DETACHED)): BeverageNotify(
        NotificationType.STATUS, 'NoWaterTank'
    ),
    str(bytearray(WATER_SHORTAGE)): BeverageNotify(
        NotificationType.STATUS, 'NoWater'
    ),
    str(bytearray(COFFEE_GROUNDS_CONTAINER_DETACHED)): BeverageNotify(
        NotificationType.STATUS, 'NoGroundsContainer'
    ),
    str(bytearray(COFFEE_GROUNDS_CONTAINER_FULL)): BeverageNotify(
        NotificationType.STATUS, 'GroundsContainerFull'
    ),
    str(bytearray(COFFEE_GROUNDS_CONTAINER_CLEAN)): BeverageNotify(
        NotificationType.STATUS, 'GroundsContainerFull'
    ),
    str(bytearray(START_COFFEE)): BeverageNotify(
        NotificationType.STATUS, 'START_COFFEE'
    ),
}


class DelongiPrimadonna:
    """Delongi Primadonna class"""

    def __init__(self, config: dict, hass: HomeAssistant) -> None:
        """Initialize device"""
        self._device_status = None
        self._client = None
        self._hass = hass
        self._device = None
        self._connecting = False
        self.mac = config.get(CONF_MAC)
        self.name = config.get(CONF_NAME)
        self.product_code = config.get(CONF_MODEL)
        self.hostname = ''
        self.friendly_name = ''
        self.cooking = BEVERAGE_NONE
        self.connected = False
        self.notify = False
        self.steam_nozzle = NOZZLE_STATE[-1]
        self.service = 0
        self.status = 'ready'
        self.switches = DeviceSwitches()
        self.active_switches: list[MachineSwitch] = []
        self.sync_time = False
        self.is_dispensing = False
        self.dispensing_percentage = 0
        self.last_time_sync = 0.0
        self._lock = asyncio.Lock()
        self._rx_buffer = bytearray()
        # Which frame checksum the machine uses (CHECKSUM_CRC16 or
        # CHECKSUM_XOR); None until a valid reply has shown it. Commands
        # go out as CRC-16 until then.
        self.checksum_mode: str | None = None
        self._checksum_event: asyncio.Event | None = None
        self._last_probe = 0.0
        # The frame as received, while _handle_data runs on its CRC-16
        # layout copy (one-byte checksum machines)
        self._wire_packet: bytes | None = None
        self._response_event = None
        self._expected_statistics_start: int | None = None
        # Values asked for by the pending statistics request
        self._expected_statistics_count: int | None = None
        self._last_response: bytes | None = None
        self.statistics: dict[int, int | float] = {}
        self._last_stats_request = 0.0
        self._stats_lock = asyncio.Lock()
        self._switches_raw: int | None = None
        self._last_switches_request = 0.0
        self._statistics_task: asyncio.Task | None = None
        self._status_task: asyncio.Task | None = None
        self._last_status_request: float | None = None
        self._initialization_task: asyncio.Task | None = None
        machine = get_machine_model(self.product_code)
        self.model = (
            machine.name if machine and machine.name else 'Prima Donna'
        )
        self.image_url = (
            machine.image_url if machine and machine.image_url
            else DEFAULT_IMAGE_URL
        )
        self._n_profiles = (
            machine.nProfiles
            if machine and machine.nProfiles
            else len(AVAILABLE_PROFILES)
        )
        # Per-device profile mapping so each instance keeps its own
        # names even when multiple machines are configured. The
        # module-level AVAILABLE_PROFILES is only used here as a
        # fallback source of default names; it is never mutated.
        self._profiles: dict[int, str] = {
            pid: AVAILABLE_PROFILES.get(pid, f"Profile {pid}")
            for pid in range(1, self._n_profiles + 1)
        }
        self.active_profile_id: int | None = None
        self.profiles = list(self._profiles.values())
        self._profiles_loaded = False
        # First profile of the last profile-names request (0xA4)
        self._profile_request_start = 1
        # Last profile of the last profile-names request
        self._profile_request_end = self._n_profiles
        # Set when a profile-names reply arrives (split requests only), and
        # whether that reply held every profile asked for
        self._profile_reply: asyncio.Event | None = None
        self._profile_batch_complete = False
        self._profile_lock = asyncio.Lock()
        # Machine state from the last monitor frame (0 = turned off)
        self.machine_state: int | None = None
        # Clock writes are two commands on one-byte checksum machines
        self._clock_lock = asyncio.Lock()

        # Build dynamic beverage list from machine recipes
        # name -> {id, coffee_qty, milk_qty}
        self._recipe_map: dict[str, dict] = {}
        self.available_beverages: list[str] = [BEVERAGE_NONE]
        if machine and machine.recipes:
            custom_idx = 0
            for recipe in machine.recipes:
                rname = recipe.name.value if recipe.name else None
                if rname and recipe.id is not None:
                    rid = int(recipe.id)
                    # Deduplicate: custom recipes get numbered names
                    if rname == "Custom":
                        custom_idx += 1
                        rname = f"Custom {custom_idx}"
                    elif rname in self._recipe_map:
                        rname = f"{rname} ({rid})"
                    self._recipe_map[rname] = {
                        'id': rid,
                        'coffee_qty': recipe.coffee_qty or 0,
                        'milk_qty': recipe.milk_qty or 0,
                    }
                    self.available_beverages.append(rname)
        if len(self.available_beverages) <= 1:
            # Fallback to legacy enum if no recipes
            self.available_beverages = [*AvailableBeverage]

    def set_initialization_task(self, task: asyncio.Task) -> None:
        """Track the device initialization task."""
        self._initialization_task = task

    async def cancel_initialization(self) -> None:
        """Cancel and wait for device initialization."""
        task = self._initialization_task
        self._initialization_task = None

        if task is None or task.done():
            return

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    def schedule_statistics_update(self) -> None:
        """Schedule a statistics update when needed."""
        task = self._statistics_task
        if task is not None and not task.done():
            return

        if time.monotonic() - self._last_stats_request < 60:
            return

        self._statistics_task = self._hass.async_create_background_task(
            self._run_statistics_update(),
            "delonghi statistics update",
        )

    def schedule_status_update(self) -> None:
        """Schedule a status request (0x75) when needed.

        Called by every entity that polls the machine state, so the
        status keeps refreshing whichever of them are enabled. Attempts
        are throttled, failed ones included, and never run twice at once.
        """
        task = self._status_task
        if task is not None and not task.done():
            return

        if (
            self._last_status_request is not None
            and time.monotonic() - self._last_status_request
            < STATUS_UPDATE_INTERVAL
        ):
            return

        self._last_status_request = time.monotonic()
        self._status_task = self._hass.async_create_background_task(
            self._run_status_update(),
            "delonghi status update",
        )

    async def _run_status_update(self) -> None:
        """Run a managed status update."""
        try:
            await asyncio.wait_for(
                self.get_device_name(), STATUS_UPDATE_TIMEOUT
            )
        except asyncio.TimeoutError:
            _LOGGER.warning(
                "Status update took more than %s s, abandoned",
                STATUS_UPDATE_TIMEOUT,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Status update failed")

    async def cancel_status_update(self) -> None:
        """Cancel and wait for a pending status update."""
        task = self._status_task
        self._status_task = None

        if task is None or task.done():
            return

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _run_statistics_update(self) -> None:
        """Run a managed statistics update."""
        try:
            await self.update_statistics()
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Statistics update failed")

    async def cancel_statistics_update(self) -> None:
        """Cancel and wait for a pending statistics update."""
        task = self._statistics_task
        self._statistics_task = None

        if task is None or task.done():
            return

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def disconnect(self):
        """Disconnect from the device."""
        _LOGGER.info("Disconnect from %s", self.mac)
        async with self._lock:
            client = self._client
            if client is not None and client.is_connected:
                try:
                    await asyncio.wait_for(client.disconnect(), timeout=5)
                except (
                    asyncio.TimeoutError,
                    Exception,
                ) as error:  # noqa: BLE001
                    _LOGGER.warning(
                        "Forced disconnect [%s]: %s",
                        type(error).__name__,
                        error
                    )
                finally:
                    self._client = None
                    self.connected = False
            else:
                self._client = None
                self.connected = False

    async def _connect(self):
        """Connect to the device."""
        if self._client is not None and self._client.is_connected:
            if (
                self.checksum_mode is None
                and time.monotonic() - self._last_probe
                > CHECKSUM_REPROBE_INTERVAL
            ):
                # A lost probe reply must not leave a one-byte machine on
                # CRC-16 for as long as it stays connected
                await self._detect_checksum(self._client)
            return

        self._client = None
        self.connected = False
        self._connecting = True
        try:
            self._device = bluetooth.async_ble_device_from_address(
                self._hass, self.mac, connectable=True
            )
            if not self._device:
                raise DeviceNotVisible(
                    f"{self.mac} is not currently visible to a "
                    f"connectable Bluetooth adapter"
                )

            _LOGGER.info("Connect to %s", self.mac)
            client = await establish_connection(
                BleakClientWithServiceCache,
                self._device,
                self.name or self.mac,
                max_attempts=3,
            )
            self._client = client

            try:
                self._rx_buffer.clear()
                await asyncio.wait_for(
                    client.start_notify(
                        uuid.UUID(CONTROLL_CHARACTERISTIC),
                        self._process_raw_data,
                    ),
                    timeout=10,
                )
                self.connected = True
                if self.checksum_mode is None:
                    await self._detect_checksum(client)
            except asyncio.CancelledError:
                try:
                    await asyncio.wait_for(client.disconnect(), timeout=5)
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    self._client = None
                raise
            except Exception:
                try:
                    await asyncio.wait_for(client.disconnect(), timeout=5)
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    self._client = None
                raise

        except Exception as error:
            self.connected = False
            _LOGGER.log(
                logging.DEBUG
                if isinstance(error, DeviceNotVisible)
                else logging.WARNING,
                "BLE connect error: %s (type: %s)",
                error,
                type(error).__name__,
            )
            raise
        finally:
            self._connecting = False

    async def _detect_checksum(self, client) -> None:
        """Find out whether the machine uses the one-byte checksum.

        Sends a status poll in the one-byte format. A machine that uses
        CRC-16 drops it, as it drops any frame with a checksum it does not
        accept, so the only cost there is one unanswered write. The mode is
        set by _process_raw_data when a valid reply arrives; without one it
        stays unknown, commands keep going out as CRC-16 and the probe is
        repeated on the next connection.
        """
        event = self._checksum_event = asyncio.Event()
        self._last_probe = time.monotonic()

        async def probe():
            await client.write_gatt_char(
                CONTROLL_CHARACTERISTIC, bytearray(XOR_STATUS_PROBE)
            )
            await event.wait()

        try:
            # The write counts against the timeout too: a write that never
            # completes must not hold the connection up
            await asyncio.wait_for(probe(), CHECKSUM_PROBE_TIMEOUT)
        except asyncio.TimeoutError:
            _LOGGER.debug(
                'No reply to the one-byte checksum probe, using CRC-16'
            )
        except BleakError as error:
            _LOGGER.debug('Checksum probe failed: %s', error)
        finally:
            self._checksum_event = None

    def _set_checksum_mode(self, mode: str) -> None:
        """Remember the machine's checksum, logging the first finding."""
        if self.checksum_mode != mode:
            _LOGGER.info(
                '%s uses %s frame checksums',
                self.mac,
                'one-byte' if mode == CHECKSUM_XOR else 'CRC-16',
            )
        self.checksum_mode = mode
        if self._checksum_event is not None:
            self._checksum_event.set()

    def _to_wire(self, message) -> bytearray:
        """Sign a CRC-16 layout command in the machine's own format."""
        if self.checksum_mode == CHECKSUM_XOR:
            return to_xor_frame(message)
        return sign_crc16(message)

    def _make_switch_command(self):
        """Make hex command.

        Uses the last settings byte read from the device as base so
        that bits not managed by this integration (e.g. the cup warmer
        on some models) are preserved instead of being overwritten.
        """
        base = (
            self._switches_raw
            if self._switches_raw is not None
            else int(BASE_COMMAND, 2)
        )
        for bit, enabled in (
            (SWITCH_BIT_ENERGY_SAVE, self.switches.energy_save),
            (SWITCH_BIT_CUP_LIGHT, self.switches.cup_light),
            (SWITCH_BIT_SOUNDS, self.switches.sounds),
        ):
            base = base | bit if enabled else base & ~bit
        self._switches_raw = base
        hex_command = BYTES_SWITCH_COMMAND.copy()
        hex_command[9] = base
        return hex_command

    def _handle_parameter_data(self, value: bytes) -> None:
        """Handle a parameter read response (0x95).

        Layout: d0 <len> 95 0f <param_hi> <param_lo> <b3> <b2> <b1> <b0>
        <crc16>. Parameter 0x3f carries the settings bitmask; its low
        byte mirrors what BYTES_SWITCH_COMMAND writes.
        """
        if len(value) < 12:
            return
        param = (value[4] << 8) | value[5]
        if param != PARAM_SWITCHES:
            return
        raw = value[9]
        self._switches_raw = raw
        self.switches.cup_light = bool(raw & SWITCH_BIT_CUP_LIGHT)
        self.switches.sounds = bool(raw & SWITCH_BIT_SOUNDS)
        self.switches.energy_save = bool(raw & SWITCH_BIT_ENERGY_SAVE)
        _LOGGER.debug('Settings parameter 0x3f = 0x%02x', raw)

    async def update_switches(self) -> None:
        """Request the settings parameter with throttling."""
        current_time = time.monotonic()
        if current_time - self._last_switches_request < 30:
            return
        self._last_switches_request = current_time
        await self.send_command(BYTES_LOAD_SWITCHES.copy())

    async def _event_trigger(self, value):
        """
        Trigger event
        :param value: event value
        """
        event_data = {'data': str(hexlify(value, ' '))}

        notification_message = (
            str(hexlify(value, ' '))
            .replace(' ', ', 0x')
            .replace("b'", '[0x')
            .replace("'", ']')
        )

        if str(bytearray(value)) in DEVICE_NOTIFICATION:
            notification_message = DEVICE_NOTIFICATION.get(
                str(bytearray(value))
            ).description
            event_data.setdefault(
                'type', DEVICE_NOTIFICATION.get(str(bytearray(value))).kind
            )
            event_data.setdefault(
                'description',
                DEVICE_NOTIFICATION.get(str(bytearray(value))).description,
            )
        self._hass.bus.async_fire(f'{DOMAIN}_event', event_data)

        if self.notify:
            answer_id = f"{value[2]:02x}"
            await self._hass.services.async_call(
                'persistent_notification',
                'create',
                {
                    'message': notification_message,
                    'title': f'{self.name} {answer_id}',
                    'notification_id': f'{self.mac}_err_{uuid.uuid4()}',
                },
            )
        _LOGGER.info('Event triggered: %s', event_data)

    @staticmethod
    def _has_valid_crc(packet: bytes) -> bool:
        """Return whether an assembled BLE packet has a valid CRC."""
        if len(packet) < 4:
            return False

        expected_crc = int.from_bytes(packet[-2:], byteorder='big')
        actual_crc = crc_hqx(packet[:-2], 0x1D0F)
        return actual_crc == expected_crc

    def _frame_checksum(self, packet: bytes) -> str | None:
        """The checksum a frame is read with, or None to discard it.

        Once the machine's checksum is known, a frame is checked against
        that one only: some frames pass both checks (a CRC-16 frame passes
        the one-byte check one time in 256), and switching modes on one of
        them would stop the machine's own frames from being read. Before
        that, CRC-16 is taken from any valid frame, and the one-byte mode
        only from the reply to the probe (is_xor_status_reply).
        """
        if self.checksum_mode == CHECKSUM_XOR:
            return CHECKSUM_XOR if has_valid_xor_checksum(packet) else None
        if self.checksum_mode == CHECKSUM_CRC16:
            return CHECKSUM_CRC16 if self._has_valid_crc(packet) else None
        if self._has_valid_crc(packet):
            return CHECKSUM_CRC16
        if self._checksum_event is not None and is_xor_status_reply(packet):
            return CHECKSUM_XOR
        return None

    async def _process_raw_data(self, sender, value):
        """Assemble incoming BLE packets and pass complete messages."""
        self._rx_buffer.extend(value)

        while True:
            if len(self._rx_buffer) < 2:
                return
            try:
                start_index = self._rx_buffer.index(START_BYTE)
            except ValueError:
                self._rx_buffer.clear()
                return

            if start_index > 0:
                del self._rx_buffer[:start_index]

            if len(self._rx_buffer) < 2:
                return

            msg_len = self._rx_buffer[1] + 1

            if len(self._rx_buffer) < msg_len:
                return

            packet = bytes(self._rx_buffer[:msg_len])

            mode = self._frame_checksum(packet)
            if mode is None:
                _LOGGER.debug(
                    "Discarding invalid BLE frame candidate: %s",
                    hexlify(packet, " "),
                )
                del self._rx_buffer[0]
                continue
            self._set_checksum_mode(mode)
            if mode == CHECKSUM_XOR:
                self._wire_packet = packet
                packet = to_crc16_frame(packet)

            del self._rx_buffer[:msg_len]
            try:
                await self._handle_data(sender, packet)
            finally:
                self._wire_packet = None

    async def _handle_data(self, sender, value):
        """Handle notifications from the device."""
        answer_id = value[2] if len(value) > 2 else None
        expected_statistics_start = self._expected_statistics_start
        is_statistics = answer_id in (0xA2, STATISTICS_CONTIGUOUS)
        response_start = (
            ((value[4] << 8) | value[5])
            if is_statistics and len(value) >= 12
            else None
        )
        if answer_id == STATISTICS_CONTIGUOUS:
            # The values of consecutive parameters: the reply must start
            # where the request did and hold one 4-byte value for each
            # parameter asked for, or they would land on the wrong ones
            statistics_response_matches = (
                expected_statistics_start is not None
                and response_start == expected_statistics_start
                and self._expected_statistics_count is not None
                and len(value) - 8 == 4 * self._expected_statistics_count
            )
        else:
            statistics_response_matches = (
                expected_statistics_start is not None
                and response_start is not None
                and response_start >= expected_statistics_start
            )

        if answer_id in [0x75, 0x70]:
            monitor_data = parse_monitor_data(value)
            if monitor_data:
                self._handle_monitor_data(monitor_data, answer_id, value)
        elif answer_id == 0xA4 and (
            self.checksum_mode == CHECKSUM_XOR and self._profile_reply is None
        ):
            # Split requests: a reply with no request waiting may belong to
            # an earlier, timed-out batch, so it cannot be placed
            _LOGGER.debug('Ignoring a profile names reply nobody waits for')
        elif (
            answer_id == 0xA4
            and self._profile_reply is not None
            and not self._is_complete_profile_batch(value)
        ):
            # Cut short: keep none of it, so the load stays incomplete and
            # is asked again
            _LOGGER.debug(
                'Ignoring an incomplete profile names reply: %s',
                hexlify(value, " "),
            )
            self._profile_reply.set()
        elif answer_id == 0xA4:
            parsed = {}
            try:
                parsed = self._parse_profile_response(
                    list(value)
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Failed to parse profile response: %s", err)
            if parsed:
                self._profiles.update(parsed)
            if self._profile_reply is not None:
                self._profile_batch_complete = True
                self._profile_reply.set()
            _LOGGER.debug(
                "Available profiles: %s",
                self._profiles
            )
            self.profiles = list(self._profiles.values())
        elif answer_id == 0xA9:
            profile_id = value[4] if len(value) > 4 else None
            status = value[5] if len(value) > 5 else None
            _LOGGER.debug(
                "Profile change response id=%s status=%s raw=%s",
                profile_id,
                status,
                hexlify(value, " "),
            )
            if profile_id is not None and status == 0:
                self.active_profile_id = profile_id
        elif is_statistics:
            if statistics_response_matches:
                if answer_id == STATISTICS_CONTIGUOUS:
                    self._parse_contiguous_statistics(value)
                else:
                    await self._parse_statistics(value)
            else:
                _LOGGER.debug(
                    "Ignoring unexpected statistics response: "
                    "expected start %s (%s values), got %s: %s",
                    expected_statistics_start,
                    self._expected_statistics_count,
                    response_start,
                    hexlify(value, " "),
                )
        elif answer_id == 0x95:
            self._handle_parameter_data(value)

        if (
            self._response_event is not None
            and not self._response_event.is_set()
        ):
            response_matches = (
                statistics_response_matches
                if expected_statistics_start is not None
                else not is_statistics
            )
            if response_matches:
                self._response_event.set()

        # Log and report the frame as the machine sent it
        received = (
            self._wire_packet if self._wire_packet is not None else value
        )
        hex_value = hexlify(received, ' ')

        if self._device_status != hex_value:
            _LOGGER.info(
                'Received data: %s from %s',
                hex_value,
                sender
            )
            await self._event_trigger(received)

        self._device_status = hex_value

    def _handle_monitor_data(
        self, monitor_data: MonitorData, answer_id: int, raw_packet: bytes
    ) -> None:
        """Apply parsed monitor data to device state."""
        # Power state
        self.switches.is_on = monitor_data.status > 0

        # Dispensing: steam (5), milk preparation (10) and hot water (11)
        # are their own states; 7 covers both idle and dispensing, and the
        # progress counter is what tells them apart - the same rule longshot
        # uses for EcamStatus::Busy. State 5 was measured 2026-08-22: a 96 s
        # steam dispense reported 5 throughout, never 7. Maintenance programs
        # (descaling 4, milk cleaning 12, filter change 14) also report
        # progress but are deliberately not counted as dispensing.
        self.is_dispensing = (
            monitor_data.status in (5, 10, 11)
            or (monitor_data.status == 7 and monitor_data.sub_status != 0)
        )
        self.dispensing_percentage = (
            monitor_data.percentage if self.is_dispensing else 0
        )

        # Nozzle state (only present in v2 / 0x75 packets)
        if monitor_data.nozzle_state != -1:
            self.steam_nozzle = NOZZLE_STATE.get(
                monitor_data.nozzle_state, NOZZLE_STATE[-1]
            )

        # Alarm bitmask — feeds the Descale binary sensor (bit 2)
        self.service = monitor_data.alarms
        self.machine_state = monitor_data.status

        # Display status: show first active alarm, or machine state
        if monitor_data.alarms > 0:
            for i in range(32):
                if (monitor_data.alarms >> i) & 1:
                    self.status = DEVICE_STATUS.get(i, 'unknown_alarm')
                    break
        else:
            self.status = MACHINE_STATUS.get(
                monitor_data.status,
                f"State {monitor_data.status}"
            )

        # Active switches (v2 only; v1 uses different byte offsets)
        if answer_id == 0x75 and len(raw_packet) >= MONITOR_LONG_MIN_LENGTH:
            # Same bits as the short frame's bytes 5-6
            mask = monitor_data.switches
            self.active_switches = parse_switches(
                bytes(5) + bytes([mask & 0xFF, mask >> 8]))
        elif answer_id == 0x75:
            self.active_switches = parse_switches(raw_packet)

    def _is_complete_profile_batch(self, value: bytes) -> bool:
        """Whether a profile names reply holds every name asked for."""
        count = self._profile_request_end - self._profile_request_start + 1
        needed = (
            PROFILE_NAMES_HEADER
            + (count - 1) * PROFILE_NAME_STRIDE
            + PROFILE_NAME_SIZE
        )
        # Not counting the CRC-16 trailer
        return len(value) - 2 >= needed

    def _parse_profile_response(
        self,
        data: list[int],
    ) -> dict[int, str]:
        """Parse profile names sent by the machine."""

        b = bytes(data)
        if len(b) < 4 or b[0] != 0xD0:
            raise ValueError("Wrong start byte")

        profiles: dict[int, str] = {}
        NAME_SIZE = 20
        NAME_OFFSET = 1
        NAME_HEADER = 4
        idx = NAME_HEADER
        # The reply does not say which profiles it holds: they start at
        # the first one the request asked for.
        first = self._profile_request_start
        for profile_index in range(first, self._n_profiles + 1):
            if idx + NAME_SIZE > len(b):
                break
            raw = b[idx:idx + NAME_SIZE]
            idx += NAME_SIZE + NAME_OFFSET
            # Names are UTF-16-BE and NUL-terminated inside their slot.
            # Cut at the terminator instead of decoding the padding, which
            # is what produced the UnicodeDecodeError on the whole reply.
            end = len(raw)
            for pos in range(0, len(raw) - 1, 2):
                if raw[pos] == 0 and raw[pos + 1] == 0:
                    end = pos
                    break
            name = raw[:end].decode("utf-16-be", errors="ignore").strip()
            if not name:
                # An empty slot says nothing about the ones after it.
                continue
            profiles.setdefault(profile_index, name)
        return profiles

    async def power_on(self) -> None:
        """Turn the device on."""
        # send_command swaps in BYTES_POWER_ON_XOR where the machine needs it
        await self.send_command(BYTES_POWER)

    async def power_off(self) -> None:
        """Put the device into standby."""
        await self.send_command(BYTES_POWER_OFF)

    async def cup_light_on(self) -> None:
        """Turn the cup light on."""
        self.switches.cup_light = True
        await self.send_command(self._make_switch_command())

    async def cup_light_off(self) -> None:
        """Turn the cup light off."""
        self.switches.cup_light = False
        await self.send_command(self._make_switch_command())

    async def energy_save_on(self):
        """Enable energy save mode"""
        self.switches.energy_save = True
        await self.send_command(self._make_switch_command())

    async def energy_save_off(self):
        """Enable energy save mode"""
        self.switches.energy_save = False
        await self.send_command(self._make_switch_command())

    async def sound_alarm_on(self):
        """Enable sound alarm"""
        self.switches.sounds = True
        await self.send_command(self._make_switch_command())

    async def sound_alarm_off(self):
        """Disable sound alarm"""
        self.switches.sounds = False
        await self.send_command(self._make_switch_command())

    async def beverage_start(self, beverage: str) -> None:
        """Start beverage by name (recipe or legacy enum)."""
        if beverage == BEVERAGE_NONE:
            return
        # Try recipe map (dynamic from machine model)
        recipe = self._recipe_map.get(beverage)
        if recipe:
            rid = recipe['id']
            # Use hardcoded command if available for this recipe ID
            legacy = RECIPE_ID_TO_BEVERAGE.get(rid)
            if legacy and legacy in BEVERAGE_COMMANDS:
                _LOGGER.info(
                    "Starting %s (recipe %d) via legacy",
                    beverage, rid,
                )
                await self.send_command(BEVERAGE_COMMANDS[legacy].on)
            else:
                _LOGGER.info(
                    "Starting %s (recipe %d) via dynamic",
                    beverage, rid,
                )
                cmd = _build_start_command(
                    rid, recipe['coffee_qty'], recipe['milk_qty']
                )
                await self.send_command(cmd)
            self.cooking = beverage
            return
        _LOGGER.warning("Unknown beverage: %s", beverage)

    async def beverage_cancel(self) -> None:
        """Cancel beverage"""
        if self.cooking == BEVERAGE_NONE:
            return
        recipe = self._recipe_map.get(self.cooking)
        if recipe:
            await self.send_command(_build_stop_command(recipe['id']))
        else:
            _LOGGER.warning("Cannot cancel unknown beverage: %s", self.cooking)
        self.cooking = BEVERAGE_NONE

    async def debug(self):
        """Send command which causes status reply"""
        await self.send_command(DEBUG)

    async def get_device_name(self):
        """
        Get device name
        :return: device name
        """
        async with self._lock:
            try:
                await self._connect()
                try:
                    self.hostname = bytes(
                        await self._client.read_gatt_char(
                            uuid.UUID(NAME_CHARACTERISTIC)
                        )
                    ).decode('utf-8')
                except BleakError as error:
                    _LOGGER.debug(
                        'Could not read NAME_CHARACTERISTIC: %s', error
                    )
                    self.hostname = self.name or DEFAULT_DEVICE_NAME
                await self._client.write_gatt_char(
                    uuid.UUID(CONTROLL_CHARACTERISTIC), self._to_wire(DEBUG)
                )
                self.connected = True
            except BleakDBusError as error:
                self.connected = False
                _LOGGER.warning('BleakDBusError: %s', error)
            except BleakError as error:
                self.connected = False
                _LOGGER.log(
                    logging.DEBUG
                    if isinstance(error, DeviceNotVisible)
                    else logging.WARNING,
                    'BleakError: %s', error
                )
            except asyncio.exceptions.TimeoutError as error:
                self.connected = False
                _LOGGER.info('TimeoutError: %s at device connection', error)
            except asyncio.CancelledError:
                self.connected = False
                raise

        if (
            self.checksum_mode == CHECKSUM_XOR
            and self.machine_state == MACHINE_STATE_OFF
        ):
            # These machines answer no profile names while turned off:
            # asked every poll, each request timed out with a warning
            return
        if self.connected and not self._profiles_loaded:
            async with self._profile_lock:
                if not self._profiles_loaded:
                    # Retried on the next call when incomplete
                    self._profiles_loaded = await self._load_profile_names()
            # Default to first profile until the user switches
            if self.active_profile_id is None:
                self.active_profile_id = 1

    async def _load_profile_names(self) -> bool:
        """Request the profile names (0xA4); False if left incomplete.

        One request covers every profile, except on machines with the
        one-byte checksum: through an ESPHome proxy part of that 131-byte
        reply went missing, so ask three profiles at a time, as Coffee
        Link does on those machines.
        """
        step = (
            3 if self.checksum_mode == CHECKSUM_XOR else self._n_profiles
        )
        for first in range(1, self._n_profiles + 1, step):
            command = BYTES_LOAD_PROFILES.copy()
            command[4] = first
            command[5] = min(first + step - 1, self._n_profiles)
            self._profile_request_start = first
            self._profile_request_end = command[5]
            if step == self._n_profiles:
                await self.send_command(command)
                continue
            # The reply does not say which profiles it holds, and any
            # status frame ends send_command's wait: hold the next request
            # until this one is answered.
            self._profile_reply = asyncio.Event()
            self._profile_batch_complete = False
            try:
                await self.send_command(command)
                await asyncio.wait_for(
                    self._profile_reply.wait(), PROFILE_REPLY_TIMEOUT
                )
                if not self._profile_batch_complete:
                    # Asked again on the next call
                    return False
            except asyncio.TimeoutError:
                # Stop here: a late reply to this batch must not be taken
                # for the next one's
                _LOGGER.debug('No profile names for %d onwards', first)
                return False
            finally:
                self._profile_reply = None
        return True

    async def _ensure_checksum_mode(self) -> None:
        """Connect first if the machine's checksum is not known yet.

        For callers that pick a machine-specific path before sending.
        """
        if self.checksum_mode is not None:
            return
        async with self._lock:
            try:
                await self._connect()
            except Exception as error:  # noqa: BLE001
                # send_command reports and retries connection problems
                _LOGGER.debug('Could not connect yet: %s', error)

    async def set_time(self, dt: datetime) -> None:
        """Set device clock from provided datetime."""
        await self._ensure_checksum_mode()
        if self.checksum_mode == CHECKSUM_XOR:
            # The clock is two settings on these machines (issue #189).
            # They take no seconds, so write the next whole minute as it
            # starts: written mid-minute, the clock ran up to a minute slow.
            # One sync at a time, so two cannot mix hours and minutes.
            async with self._clock_lock:
                target = (dt + timedelta(minutes=1)).replace(
                    second=0, microsecond=0)
                await asyncio.sleep((target - dt).total_seconds())
                if not await self._write_setting(
                    XOR_CLOCK_HOUR_PARAM, target.hour
                ):
                    _LOGGER.warning(
                        'Clock not set: the machine did not answer')
                    return
                if not await self._write_setting(
                    XOR_CLOCK_MINUTE_PARAM, target.minute
                ):
                    _LOGGER.warning(
                        'Clock half set: the hour was written, the minute '
                        'was not answered')
            return
        packet = BYTES_TIME_COMMAND.copy()
        packet[4] = dt.hour & 0xFF
        packet[5] = dt.minute & 0xFF
        await self.send_command(packet)

    async def _write_setting(self, param: int, value: int) -> bool:
        """Write a one-byte setting (0x90), as Coffee Link does.

        False when nothing came back; True is not a proof of acceptance
        (see send_command).
        """
        packet = BYTES_SWITCH_COMMAND.copy()
        packet[5] = param
        packet[9] = value & 0xFF
        return await self.send_command(packet)

    def profile_name(self, profile_id: int | None) -> str | None:
        """Return the name for a profile id, or None if unknown."""
        if profile_id is None:
            return None
        return self._profiles.get(profile_id)

    def profile_id(self, name: str) -> int | None:
        """Return the id for a profile name, or None if unknown."""
        for pid, profile_name in self._profiles.items():
            if profile_name == name:
                return pid
        return None

    async def select_profile(self, profile_id) -> None:
        """select a profile."""
        _LOGGER.debug("Send select profile command id=%s", profile_id)
        message = [0x0D, 0x06, 0xA9, 0xF0, profile_id, 0xD7, 0xC0]
        await self.send_command(message)

    async def set_auto_power_off(self, power_off_interval) -> None:
        """Set auto power off time."""
        message = copy.deepcopy(BYTES_AUTOPOWEROFF_COMMAND)
        message[9] = power_off_interval
        await self.send_command(message)

    async def set_water_hardness(self, hardness_level) -> None:
        """Set water hardness"""
        message = copy.deepcopy(BYTES_WATER_HARDNESS_COMMAND)
        message[9] = hardness_level
        await self.send_command(message)

    async def set_water_temperature(self, temperature_level) -> None:
        """Set water temperature"""
        message = copy.deepcopy(BYTES_WATER_TEMPERATURE_COMMAND)
        message[9] = temperature_level
        await self.send_command(message)

    async def common_command(self, command: str) -> None:
        """Send custom BLE command"""
        message = [int(x, 16) for x in command.split(' ')]
        await self.send_command(message)

    async def send_command(self, message, retries=3) -> bool:
        """Send a command and report whether a reply arrived.

        Correlation is only exact for statistics (0xA2), which are matched
        on the requested start address. Every other command still uses the
        original "first frame after the write wins" rule, so an unrelated
        monitor frame can satisfy the wait. The return value is therefore
        only meaningful for 0xA2; ``get_statistics`` is its sole consumer.
        Do not treat True as an acknowledgement for other commands without
        adding per-answer-id correlation first (see PR #255).
        """
        async with self._lock:
            message_to_send = copy.deepcopy(message)
            last_error = None
            for attempt in range(retries):
                written = 0
                try:
                    await self._connect()
                    if (
                        self.checksum_mode == CHECKSUM_XOR
                        and len(message_to_send) > 2
                        and message_to_send[2] == 0xA2
                    ):
                        # These machines only answer the contiguous form
                        message_to_send[2] = STATISTICS_CONTIGUOUS
                    if (
                        self.checksum_mode == CHECKSUM_XOR
                        and list(message_to_send) == BYTES_POWER
                    ):
                        # These machines ignore AppControl power-on
                        message_to_send = list(BYTES_POWER_ON_XOR)
                    wire = self._to_wire(message_to_send)
                    _LOGGER.info(
                        'Send command: %s',
                        hexlify(wire, " ")
                    )

                    self._response_event = asyncio.Event()
                    if (
                        len(message_to_send) > 5
                        and message_to_send[2] in (
                            0xA2, STATISTICS_CONTIGUOUS
                        )
                    ):
                        self._expected_statistics_start = (
                            message_to_send[4] << 8
                        ) | message_to_send[5]
                        self._expected_statistics_count = (
                            message_to_send[6]
                            if len(message_to_send) > 6
                            else None
                        )
                    else:
                        self._expected_statistics_start = None
                        self._expected_statistics_count = None

                    response_received = False
                    try:
                        # The machine ignores any write longer than 20 bytes
                        # (ATT MTU 23). Coffee Link splits longer frames into
                        # 20-byte writes and the machine reassembles them by
                        # the frame's length byte, so do the same.
                        data = wire
                        step = MAX_WRITE_LENGTH
                        try:
                            for start in range(0, len(data), step):
                                written += 1
                                await self._client.write_gatt_char(
                                    CONTROLL_CHARACTERISTIC,
                                    data[start:start + step],
                                )
                        except BaseException as error:
                            if (len(data) > step
                                    and not isinstance(error, BleakError)):
                                # Stopped partway through a frame: drop the
                                # connection, or the machine would take the
                                # next command as the rest of this one.
                                # (BleakError disconnects below anyway.)
                                self.connected = False
                                await self._drop_client()
                            raise
                        try:
                            await asyncio.wait_for(
                                self._response_event.wait(),
                                timeout=10,
                            )
                            response_received = True
                        except asyncio.TimeoutError:
                            _LOGGER.warning(
                                'Timeout waiting for a reply to the %s '
                                'command: %s',
                                describe_command(message_to_send),
                                hexlify(wire, " ")
                            )
                    finally:
                        self._response_event = None
                        self._expected_statistics_start = None
                        self._expected_statistics_count = None

                    return response_received
                except BleakError as error:
                    self.connected = False
                    last_error = error
                    _LOGGER.log(
                        logging.DEBUG
                        if isinstance(error, DeviceNotVisible)
                        else logging.WARNING,
                        'BleakError: %s (attempt %d)',
                        error,
                        attempt + 1
                    )
                    await self._drop_client()
                    if written and _is_unsafe_to_repeat(message_to_send):
                        # The machine may already have the whole frame, and
                        # this command is not safe to repeat
                        _LOGGER.warning(
                            'Not retrying the %s command: a write failed '
                            'after sending began, so the machine may '
                            'already have it',
                            describe_command(message_to_send),
                        )
                        return False
                    await asyncio.sleep(2)

            _LOGGER.error(
                'Failed to send the %s command to %s (%s) after %d '
                'attempts: %s',
                describe_command(message_to_send),
                self.name or DEFAULT_DEVICE_NAME,
                self.mac,
                retries,
                last_error,
            )
            return False

    async def _drop_client(self) -> None:
        """Disconnect and forget the BLE client."""
        if self._client is not None:
            try:
                await asyncio.wait_for(
                    self._client.disconnect(),
                    timeout=5,
                )
            except Exception:  # noqa: BLE001
                pass
        self._client = None

    async def _parse_statistics(self, data: bytes) -> None:
        """Parse statistics response"""
        if len(data) < 12:
            return

        hex_data = hexlify(data, " ").decode('utf-8')
        _LOGGER.debug("Statistics Parser. Raw: %s", hex_data)

        # The first parameter ID is implicit from bytes 4-5
        pid = (data[4] << 8) | data[5]
        val = int.from_bytes(data[6:10], byteorder='big')
        self.statistics[pid] = val
        _LOGGER.debug(
            "Statistics Parser.Parsed (Implicit): ID %s = %s", pid, val
        )

        # Subsequent parameters are in the format [ID 2B] + [Value 4B]
        current_offset = 10

        # Check if there is at least one more [ID 2B] + [Val 4B] block before
        # CRC (last 2 bytes)
        while current_offset + 6 <= len(data) - 2:
            pid = (data[current_offset] << 8) | data[current_offset + 1]
            val = int.from_bytes(
                data[current_offset + 2:current_offset + 6],
                byteorder='big'
            )
            self.statistics[pid] = val
            _LOGGER.debug(
                "Statistics Parser.Parsed (Explicit): ID %s = %s", pid, val
            )
            current_offset += 6

        self._update_derived_statistics()

    def _parse_contiguous_statistics(self, data: bytes) -> None:
        """Parse a 0xA1 statistics reply.

        Layout (CRC-16 layout, see to_crc16_frame): d0 <len> a1 <bank>
        <start hi> <start lo>, then one 4-byte big-endian value for each
        parameter from start onwards, then the CRC.
        """
        if len(data) < 12:
            return
        _LOGGER.debug(
            "Statistics Parser. Raw: %s", hexlify(data, " ").decode('utf-8')
        )
        pid = (data[4] << 8) | data[5]
        for offset in range(6, len(data) - 2 - 3, 4):
            self.statistics[pid] = int.from_bytes(
                data[offset:offset + 4], byteorder='big'
            )
            pid += 1
        self._update_derived_statistics()

    def _update_derived_statistics(self) -> None:
        """Recalculate the statistics combined from several counters."""
        if self.checksum_mode == CHECKSUM_XOR:
            self._update_xor_statistics()
            return
        if 111 in self.statistics:
            self.statistics[STATISTIC_MILK_CLEANING] = self.statistics[111]
        if 3001 in self.statistics:
            self.statistics[STATISTIC_COFFEE_WITH_MILK] = (
                self.statistics[3001])

        # Calculate combined values for total coffee
        if 3000 in self.statistics or 3077 in self.statistics:
            total = self.statistics.get(3000, 0) + self.statistics.get(3077, 0)
            self.statistics[-3077] = total

        # Calculate combined values for total coffee with milk
        if 3001 in self.statistics or 3003 in self.statistics:
            total = self.statistics.get(3001, 0) + self.statistics.get(3003, 0)
            self.statistics[-3003] = total

        # Convert water quantity to liters (divide by 2000).
        # Use float division to preserve precision.
        if 106 in self.statistics:
            water_ml = self.statistics.get(106, 0)
            self.statistics[10106] = round(water_ml / 2000.0, 2)

    def _update_xor_statistics(self) -> None:
        """Derived statistics on one-byte checksum machines (#189)."""
        stats = self.statistics
        if XOR_MILK_CLEANING_STATISTIC in stats:
            stats[STATISTIC_MILK_CLEANING] = stats[
                XOR_MILK_CLEANING_STATISTIC]
        # Totals only once every counter in them has been read
        if all(i in stats for i in XOR_COFFEE_STATISTICS):
            stats[-3077] = sum(stats[i] for i in XOR_COFFEE_STATISTICS)
        if all(i in stats for i in XOR_MILK_BEVERAGE_STATISTICS):
            stats[STATISTIC_COFFEE_WITH_MILK] = sum(
                stats[i] for i in XOR_MILK_BEVERAGE_STATISTICS)
        if 106 in stats:
            stats[10106] = round(stats[106] / 2000.0, 2)

    async def update_statistics(self) -> None:
        """Update statistics with throttling."""
        # Prevent concurrent updates from multiple sensors
        if self._stats_lock.locked():
            return

        async with self._stats_lock:
            current_time = time.monotonic()
            # Attempt statistics polling at most once every 60 seconds,
            # including failed attempts, to avoid repeated BLE retries.
            if current_time - self._last_stats_request < 60:
                return

            self._last_stats_request = current_time
            # The counters to read depend on the machine
            await self._ensure_checksum_mode()
            if self.checksum_mode == CHECKSUM_XOR:
                for start, count in XOR_STATISTICS_REQUESTS:
                    if not await self.get_statistics(start, count):
                        return
                    await asyncio.sleep(0.3)
                return

            # Start sparse statistics sequence at parameter 100
            if not await self.get_statistics(100, 10):
                return
            await asyncio.sleep(0.3)

            # Extended maintenance counters. Kept at 110 as on master:
            # 110-119 covers 111, the milk cleaning counter that
            # sensor.py actually reads. The PR moved the start to 111
            # without explanation, which drops 110 and gains nothing.
            if not await self.get_statistics(110, 10):
                return
            await asyncio.sleep(0.3)

            # Coffee beverage totals (3000-3009)
            if not await self.get_statistics(3000, 10):
                return
            await asyncio.sleep(0.3)

            # Request cold milk, choco and tea statistics
            # Covers: 3017-3026 (3017=cold milk, 3021=choco, 3025=tea)
            if not await self.get_statistics(3017, 10):
                return
            await asyncio.sleep(0.3)

            # Request optional additional coffee totals range
            # Covers: 3077-3080 (3077 is combined with 3000 for total coffee)
            if not await self.get_statistics(3077, 4):
                return
            await asyncio.sleep(0.3)

    async def get_statistics(self, start_index: int, count: int) -> bool:
        """Get statistics from the machine"""
        message = copy.deepcopy(BYTES_STATISTICS_COMMAND)
        message[4] = (start_index >> 8) & 0xFF
        message[5] = start_index & 0xFF
        message[6] = count

        return await self.send_command(message)
