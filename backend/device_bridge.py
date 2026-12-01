"""Persistent Apple developer services using the pinned pymobiledevice3 API."""

import asyncio
import inspect
import logging
import plistlib
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
from typing import Literal

from packaging.version import Version
from pymobiledevice3 import usbmux
from pymobiledevice3.common import get_home_folder
from pymobiledevice3.exceptions import (
    AlreadyMountedError, DeveloperDiskImageNotFoundError, DeveloperModeIsNotEnabledError,
    InvalidServiceError, PairingError, PyMobileDevice3Exception, TunneldConnectionError,
)
from pymobiledevice3.lockdown import (
    LockdownClient, create_using_mobdev2, create_using_usbmux, get_mobdev2_lockdowns,
)
from pymobiledevice3.remote.remote_service_discovery import RemoteServiceDiscoveryService
from pymobiledevice3.remote.tunnel_service import CoreDeviceTunnelProxy
from pymobiledevice3.remote.userspace_tunnel import TunnelProvider, UserspaceRsdTunnel
from pymobiledevice3.services.amfi import AmfiService
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
from pymobiledevice3.services.mobile_image_mounter import (
    CRYPTEX_IMAGE_MIN_VERSION, MobileImageMounterService, auto_mount, image_type_for_device,
)
from pymobiledevice3.tunneld.api import get_tunneld_device_by_udid

from backend.models import ConnectRequest, Coordinate, Device, DeviceTarget, TunnelMode

LOG = logging.getLogger(__name__)
TUNNELD_ADDRESS = ("127.0.0.1", 49151)
TRANSPORT_ERRORS = (OSError, EOFError, PyMobileDevice3Exception)
DEVELOPER_MODE_INSTRUCTIONS = (
    "Developer Mode is off. On the iPhone, open Settings → Privacy & Security → Developer Mode, "
    "turn it on, restart, and confirm. Use Reveal Developer Mode in Device Setup if the switch is missing."
)


class DeviceError(RuntimeError):
    def __init__(self, message: str, status_code: int = 503):
        super().__init__(message)
        self.status_code = status_code


class DeviceLost(DeviceError):
    def __init__(self, message: str = "iPhone connection lost. Reconnect to restore or resume the simulation."):
        super().__init__(message)


def verify_device_api() -> None:
    """Check the frozen executable can import the specific APIs used by the bridge."""
    from pmd_pytcp.socket import socket as userspace_socket

    if userspace_socket is None or not inspect.isasyncgenfunction(get_mobdev2_lockdowns) or not all(map(inspect.iscoroutinefunction, (
        usbmux.list_devices, create_using_usbmux, create_using_mobdev2, LockdownClient.get_developer_mode_status,
        LockdownClient.set_enable_wifi_connections,
        UserspaceRsdTunnel.__aenter__, CoreDeviceTunnelProxy.create, DvtProvider.__aenter__,
        LocationSimulation.__aenter__, LocationSimulation.set, LocationSimulation.clear,
        MobileImageMounterService.is_image_mounted, AmfiService.reveal_developer_mode_option_in_ui,
        auto_mount, get_tunneld_device_by_udid,
    ))):
        raise RuntimeError("The installed device library does not match the GeoSim Mac bridge.")


@dataclass(frozen=True)
class DeviceLink:
    udid: str
    connection: Literal["USB", "Wi-Fi"]
    mux: usbmux.MuxDevice | None = None
    hostname: str | None = None

    @classmethod
    def from_mux(cls, record: usbmux.MuxDevice) -> "DeviceLink":
        return cls(record.serial, "USB" if record.is_usb else "Wi-Fi", mux=record)


@asynccontextmanager
async def open_lockdown(link: DeviceLink, *, autopair: bool = False) -> AsyncIterator[LockdownClient]:
    if link.mux is not None:
        client = await create_using_usbmux(
            serial=link.mux.serial, connection_type=link.mux.connection_type, label="GeoSim Mac",
            autopair=autopair and link.mux.is_usb, pair_timeout=15,
        )
    else:
        # The hostname came from paired Bonjour discovery. Check its UDID again when connecting.
        client = await create_using_mobdev2(hostname=link.hostname, udid=link.udid)
    async with client:
        yield client


def cache_wifi_pair_record(lockdown: LockdownClient, udid: str) -> None:
    """Keep a local copy for Bonjour after usbmux stops listing the device."""
    record = lockdown.pair_record
    if record is None:
        raise DeviceError("Pair the iPhone with this Mac over USB first.", 409)
    if not udid or any(char not in "0123456789abcdefABCDEF-" for char in udid):
        raise DeviceError("The iPhone returned an invalid device identifier.")
    folder = get_home_folder()
    with NamedTemporaryFile(dir=folder, prefix=".geosim-pair-", delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(plistlib.dumps(record))
            output.close()
            temporary.replace(folder / f"{udid}.plist")
        finally:
            temporary.unlink(missing_ok=True)


class DeviceBridge:
    mock = False

    def __init__(self):
        self.lock = asyncio.Lock()
        self.device: Device | None = None
        self.tunnel: TunnelMode | None = None
        self._rsd: RemoteServiceDiscoveryService | None = None
        self._lockdown: LockdownClient | None = None
        self._wifi_scan_lock = asyncio.Lock()
        self._wifi_results: list[tuple[DeviceLink, Device]] = []
        self._wifi_scanned_until = 0.0
        self._rsd_stack = AsyncExitStack()
        self._dvt_stack = AsyncExitStack()
        self._location: LocationSimulation | None = None
        self._watch: asyncio.Task[None] | None = None
        self._simulation_written = False

    @staticmethod
    async def _mux_devices() -> list[DeviceLink]:
        try:
            async with asyncio.timeout(4):
                return [
                    DeviceLink.from_mux(record)
                    for record in await usbmux.list_devices() if record.connection_type in {"USB", "Network"}
                ]
        except TRANSPORT_ERRORS:
            LOG.debug("usbmux discovery unavailable", exc_info=True)
            return []

    @staticmethod
    async def _details(link: DeviceLink, lockdown: LockdownClient) -> Device:
        enabled = await lockdown.get_developer_mode_status() if lockdown.paired else None
        return Device(
            udid=link.udid, name=lockdown.display_name or "iPhone", version=lockdown.product_version,
            connection=link.connection, developer_mode=enabled,
        )

    async def _describe(self, link: DeviceLink) -> Device | None:
        try:
            async with asyncio.timeout(3), open_lockdown(link) as lockdown:
                if lockdown.all_values.get("DeviceClass") not in (None, "iPhone"):
                    return None
                if link.connection == "Wi-Fi" and not lockdown.paired:
                    return None
                return await self._details(link, lockdown)
        except TRANSPORT_ERRORS:
            LOG.debug("Device details could not be read", exc_info=True)
            if link.connection == "USB":
                return Device(udid=link.udid, name="iPhone", connection=link.connection)
            return None

    async def _discover_wifi(self) -> list[tuple[DeviceLink, Device]]:
        # Several windows can poll simultaneously. Share one short Bonjour browse.
        async with self._wifi_scan_lock:
            if monotonic() < self._wifi_scanned_until:
                return self._wifi_results
            known: list[tuple[DeviceLink, Device]] = []
            try:
                async with asyncio.timeout(3.5), aclosing(
                    get_mobdev2_lockdowns(only_paired=True, timeout=1.4)
                ) as clients:
                    async for hostname, lockdown in clients:
                        async with lockdown:
                            if not lockdown.paired or not lockdown.udid or lockdown.all_values.get("DeviceClass") != "iPhone":
                                continue
                            link = DeviceLink(lockdown.udid, "Wi-Fi", hostname=hostname)
                            try:
                                known.append((link, await self._details(link, lockdown)))
                            except TRANSPORT_ERRORS:
                                LOG.debug("Unable to read wireless iPhone details", exc_info=True)
            except TRANSPORT_ERRORS:
                LOG.debug("Bonjour Wi-Fi discovery unavailable", exc_info=True)
            self._wifi_results = known
            self._wifi_scanned_until = monotonic() + 4
            return known

    async def discover(self) -> list[Device]:
        async def discover_mux() -> list[Device | None]:
            return await asyncio.gather(*(self._describe(link) for link in await self._mux_devices()))

        mux, wifi = await asyncio.gather(discover_mux(), self._discover_wifi())
        unique = {(device.udid.casefold(), device.connection): device for device in mux if device}
        unique.update(((device.udid.casefold(), device.connection), device) for _, device in wifi)
        if self.device:
            unique[(self.device.udid.casefold(), self.device.connection)] = self.device
        return sorted(unique.values(), key=lambda device: (device.connection != "USB", device.name.casefold()))

    async def _find(self, target: DeviceTarget) -> DeviceLink:
        key = target.udid.casefold()
        mux = await self._mux_devices()
        if target.connection in (None, "USB"):
            for link in mux:
                if link.udid.casefold() == key and link.connection == "USB":
                    return link
        if target.connection in (None, "Wi-Fi"):
            for link, _ in await self._discover_wifi():
                if link.udid.casefold() == key:
                    return link
            for link in mux:
                if link.udid.casefold() == key and link.connection == "Wi-Fi":
                    return link
        if target.connection == "Wi-Fi":
            raise DeviceError("Wi-Fi iPhone not found. Keep it unlocked and check that both devices are on the same Wi-Fi.", 404)
        raise DeviceError("The selected iPhone is no longer available. Reconnect and unlock it.", 404)

    async def _open_rsd(
        self, stack: AsyncExitStack, link: DeviceLink, lockdown: LockdownClient, mode: TunnelMode,
    ) -> RemoteServiceDiscoveryService:
        if mode == TunnelMode.TUNNELD:
            try:
                rsd = await get_tunneld_device_by_udid(link.udid, tunneld_address=TUNNELD_ADDRESS)
            except TunneldConnectionError as exc:
                raise DeviceError("No local tunnel daemon at 127.0.0.1:49151. Start tunneld or select Auto No-Root.") from exc
            if rsd is None:
                raise DeviceError("The local tunnel daemon has no tunnel for this iPhone.")
            stack.push_async_callback(rsd.close)
            return rsd

        async def provider() -> TunnelProvider:
            return TunnelProvider(await CoreDeviceTunnelProxy.create(lockdown))

        try:
            return await stack.enter_async_context(UserspaceRsdTunnel(provider_factory=provider))
        except InvalidServiceError:
            if link.connection == "USB":
                raise
            return await stack.enter_async_context(UserspaceRsdTunnel(serial=link.udid, remotepairing=True))

    async def _open_dvt(self) -> None:
        if self._location is not None:
            return
        if self._rsd is None:
            raise DeviceError("Connect an iPhone first.", 409)
        async with AsyncExitStack() as stack:
            dvt = await stack.enter_async_context(DvtProvider(self._rsd))
            location = await stack.enter_async_context(LocationSimulation(dvt))
            self._watch = asyncio.create_task(dvt.dtx.wait_disconnected(), name="GeoSim DVT disconnect")
            self._location = location
            self._dvt_stack = stack.pop_all()

    @staticmethod
    async def _ddi_status(rsd: RemoteServiceDiscoveryService) -> bool | None:
        try:
            async with asyncio.timeout(4), MobileImageMounterService(rsd) as mounter:
                return await mounter.is_image_mounted(image_type_for_device(rsd))
        except TRANSPORT_ERRORS:
            LOG.debug("Image mounter did not report DDI status", exc_info=True)
            return None

    async def connect(self, request: ConnectRequest) -> Device:
        async with self.lock:
            if (self.device and self.device.udid.casefold() == request.udid.casefold()
                    and request.connection in (None, self.device.connection)
                    and request.tunnel == self.tunnel and not (self._watch and self._watch.done())):
                return self.device

            try:
                link = await self._find(request)
                async with AsyncExitStack() as stack:
                    async with asyncio.timeout(24):
                        lockdown = await stack.enter_async_context(open_lockdown(link, autopair=True))
                        if not lockdown.paired:
                            raise DeviceError("Unlock the iPhone and trust this Mac over USB first.", 409)
                        if lockdown.all_values.get("DeviceClass") != "iPhone":
                            raise DeviceError("Select a paired iPhone.", 422)
                        if Version(lockdown.product_version) < Version("17.4"):
                            raise DeviceError("GeoSim Mac requires iOS 17.4 or later.", 409)
                        device = await self._details(link, lockdown)
                        if not device.developer_mode:
                            raise DeviceError(DEVELOPER_MODE_INSTRUCTIONS, 409)
                    await self._close_unlocked()
                    async with asyncio.timeout(18):
                        self._rsd = await self._open_rsd(stack, link, lockdown, request.tunnel)
                        try:
                            await self._open_dvt()
                        except (InvalidServiceError, DeveloperDiskImageNotFoundError, KeyError) as exc:
                            if await self._ddi_status(self._rsd) is not True:
                                raise DeviceError(
                                    "DVT is unavailable. Open Device Setup, choose Mount DDI, then reconnect.",
                                    409,
                                ) from exc
                            raise
                        except BaseException:
                            await self._close_dvt()
                            raise
                        finally:
                            if self._location is None:
                                self._rsd = None
                        self._rsd_stack = stack.pop_all()
                        self._lockdown = lockdown
            except DeveloperModeIsNotEnabledError as exc:
                raise DeviceError(DEVELOPER_MODE_INSTRUCTIONS, 409) from exc
            except PairingError as exc:
                raise DeviceError("Unlock the iPhone and tap Trust when prompted, then reconnect.", 409) from exc
            except (*TRANSPORT_ERRORS, KeyError) as exc:
                LOG.info("Device connection could not be opened", exc_info=True)
                if request.connection == "Wi-Fi":
                    self._wifi_scanned_until = 0
                    raise DeviceError("Could not open DVT over Wi-Fi. Keep the iPhone unlocked and check the shared network.") from exc
                raise DeviceError("Could not open DVT. Unlock the iPhone, check the connection and try Mount DDI.") from exc

            self.device, self.tunnel = device, request.tunnel
            return device

    async def enable_wifi(self, target: DeviceTarget) -> str:
        if target.connection != "USB":
            raise DeviceError("Select the USB iPhone to enable Wi-Fi connections.", 409)
        try:
            async with self.lock, asyncio.timeout(12):
                link = await self._find(target)
                async with open_lockdown(link) as lockdown:
                    if not lockdown.paired or lockdown.all_values.get("DeviceClass") != "iPhone":
                        raise DeviceError("Unlock the iPhone and trust this Mac over USB first.", 409)
                    cache_wifi_pair_record(lockdown, link.udid)
                    if not await lockdown.get_enable_wifi_connections():
                        await lockdown.set_enable_wifi_connections(True)
                self._wifi_scanned_until = 0
        except TRANSPORT_ERRORS as exc:
            raise DeviceError("Could not enable Wi-Fi connections. Unlock and reconnect the USB iPhone.") from exc
        return "Wi-Fi is enabled. On the same network, select the Wi-Fi entry and click Connect."

    @asynccontextmanager
    async def _setup_lockdown(self, link: DeviceLink) -> AsyncIterator[LockdownClient]:
        if (self.device and self._lockdown and self.device.udid.casefold() == link.udid.casefold()
                and self.device.connection == link.connection):
            yield self._lockdown
        else:
            async with open_lockdown(link) as lockdown:
                yield lockdown

    async def reveal(self, target: DeviceTarget) -> str:
        try:
            async with self.lock, asyncio.timeout(12), self._setup_lockdown(await self._find(target)) as lockdown:
                if not lockdown.paired:
                    raise DeviceError("Unlock the iPhone and trust this Mac over USB first.", 409)
                if await lockdown.get_developer_mode_status():
                    return "Developer Mode is already enabled."
                await AmfiService(lockdown).reveal_developer_mode_option_in_ui()
        except TRANSPORT_ERRORS as exc:
            raise DeviceError("Could not reveal Developer Mode. Unlock the iPhone and try again.") from exc
        return "Developer Mode is visible in Settings → Privacy & Security. Turn it on, restart, and confirm."

    async def mount(self, target: ConnectRequest) -> str:
        try:
            link = await self._find(target)
            async with self.lock, asyncio.timeout(180), self._setup_lockdown(link) as lockdown:
                if not lockdown.paired:
                    raise DeviceError("Unlock the iPhone and trust this Mac over USB first.", 409)
                if lockdown.has_developer_mode and not await lockdown.get_developer_mode_status():
                    raise DeviceError(DEVELOPER_MODE_INSTRUCTIONS, 409)
                if Version(lockdown.product_version) < CRYPTEX_IMAGE_MIN_VERSION:
                    await auto_mount(lockdown)
                elif self._rsd and self.device and self.device.udid.casefold() == link.udid.casefold():
                    await auto_mount(self._rsd)
                else:
                    if self.device:
                        raise DeviceError("Restore GPS and quit the active connection before mounting on another iPhone.", 409)
                    async with AsyncExitStack() as stack:
                        rsd = await self._open_rsd(stack, link, lockdown, target.tunnel)
                        await auto_mount(rsd)
        except AlreadyMountedError:
            return "Developer Disk Image is already available."
        except TRANSPORT_ERRORS as exc:
            LOG.info("Developer Disk Image mount failed", exc_info=True)
            raise DeviceError("Could not mount the Developer Disk Image. Keep the iPhone unlocked and check its connection.") from exc
        return "Developer Disk Image is available. Connect to begin testing."

    async def probe(self) -> None:
        async with self.lock:
            if self.device is None:
                return
            try:
                if self._watch and self._watch.done():
                    raise ConnectionError("DVT session closed")
                if self.device.connection == "Wi-Fi" and self._lockdown:
                    async with asyncio.timeout(3):
                        await self._lockdown.get_developer_mode_status()
                elif self.device.connection == "USB":
                    await self._find(DeviceTarget(udid=self.device.udid, connection="USB"))
            except (*TRANSPORT_ERRORS, DeviceError) as exc:
                await self._close_unlocked(restore=False)
                raise DeviceLost() from exc

    async def set_location(self, coordinate: Coordinate) -> None:
        async with self.lock:
            if self.device is None:
                raise DeviceLost()
            try:
                async with asyncio.timeout(5):
                    await self._open_dvt()
                    assert self._location is not None
                    self._simulation_written = True
                    await self._location.set(coordinate.lat, coordinate.lon)
            except (*TRANSPORT_ERRORS, KeyError) as exc:
                LOG.info("DVT coordinate write failed", exc_info=True)
                await self._close_unlocked(restore=False)
                raise DeviceLost() from exc

    async def clear_location(self) -> None:
        async with self.lock:
            if self.device is None:
                return
            try:
                async with asyncio.timeout(5):
                    await self._open_dvt()
                    assert self._location is not None
                    await self._location.clear()
                    self._simulation_written = False
                await self._close_dvt()
            except (*TRANSPORT_ERRORS, KeyError) as exc:
                LOG.info("DVT location clear failed", exc_info=True)
                await self._close_unlocked(restore=False)
                raise DeviceLost("The iPhone disconnected before GPS reset could be confirmed.") from exc

    async def _close_dvt(self) -> None:
        if self._watch:
            self._watch.cancel()
            with suppress(asyncio.CancelledError):
                await self._watch
            self._watch = None
        self._location = None
        await self._dvt_stack.aclose()

    async def _close_unlocked(self, *, restore: bool = True) -> None:
        if restore and self._simulation_written and self._location:
            try:
                async with asyncio.timeout(3):
                    await self._location.clear()
            except TRANSPORT_ERRORS:
                LOG.debug("DVT was unavailable during location cleanup", exc_info=True)
        self._simulation_written = False
        self.device = self.tunnel = self._rsd = self._lockdown = None
        try:
            await self._close_dvt()
        except Exception:
            LOG.debug("DVT transport closed with an error", exc_info=True)
        try:
            await self._rsd_stack.aclose()
        except Exception:
            LOG.debug("RSD transport closed with an error", exc_info=True)

    async def close(self) -> None:
        async with self.lock:
            await self._close_unlocked()


class MockDeviceBridge:
    mock = True
    test_device = Device(
        udid="geosim-mock", name="GeoSim Test iPhone", version="26.0",
        connection="Mock", developer_mode=True,
    )

    def __init__(self):
        self.device: Device | None = None
        self.tunnel: TunnelMode | None = None
        self.location: Coordinate | None = None

    async def discover(self) -> list[Device]:
        return [self.test_device]

    def _verify_target(self, target: DeviceTarget) -> None:
        if target.udid != self.test_device.udid or target.connection not in (None, "Mock"):
            raise DeviceError("Mock iPhone not found.", 404)

    async def connect(self, request: ConnectRequest) -> Device:
        self._verify_target(request)
        self.device, self.tunnel = self.test_device, request.tunnel
        return self.device

    async def enable_wifi(self, target: DeviceTarget) -> str:
        self._verify_target(target)
        return "Wi-Fi setup is simulated in Mock Mode."

    async def reveal(self, target: DeviceTarget) -> str:
        self._verify_target(target)
        return "Developer Mode is enabled in Mock Mode."

    async def mount(self, target: ConnectRequest) -> str:
        self._verify_target(target)
        return "Developer Disk Image is available in Mock Mode."

    async def probe(self) -> None:
        if self.device is None:
            raise DeviceLost()

    async def set_location(self, coordinate: Coordinate) -> None:
        await self.probe()
        self.location = coordinate

    async def clear_location(self) -> None:
        self.location = None

    async def close(self) -> None:
        self.device = self.tunnel = self.location = None
