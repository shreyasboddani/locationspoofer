"""Persistent Apple developer services using the pinned pymobiledevice3 API."""

import asyncio
import inspect
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress

from packaging.version import Version
from pymobiledevice3 import usbmux
from pymobiledevice3.exceptions import (
    AlreadyMountedError, DeveloperDiskImageNotFoundError, DeveloperModeIsNotEnabledError,
    InvalidServiceError, PairingError, PyMobileDevice3Exception, TunneldConnectionError,
)
from pymobiledevice3.lockdown import UsbmuxLockdownClient, create_using_usbmux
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

    if userspace_socket is None or not all(map(inspect.iscoroutinefunction, (
        usbmux.list_devices, create_using_usbmux, UsbmuxLockdownClient.get_developer_mode_status,
        UserspaceRsdTunnel.__aenter__, CoreDeviceTunnelProxy.create, DvtProvider.__aenter__,
        LocationSimulation.__aenter__, LocationSimulation.set, LocationSimulation.clear,
        MobileImageMounterService.is_image_mounted, AmfiService.reveal_developer_mode_option_in_ui,
        auto_mount, get_tunneld_device_by_udid,
    ))):
        raise RuntimeError("The installed device library does not match the GeoSim Mac bridge.")


@asynccontextmanager
async def open_lockdown(
    mux: usbmux.MuxDevice, *, autopair: bool = False,
) -> AsyncIterator[UsbmuxLockdownClient]:
    async with await create_using_usbmux(
        serial=mux.serial, connection_type=mux.connection_type, label="GeoSim Mac",
        autopair=autopair and mux.is_usb, pair_timeout=15,
    ) as lockdown:
        yield lockdown


class DeviceBridge:
    mock = False

    def __init__(self):
        self.lock = asyncio.Lock()
        self.device: Device | None = None
        self.tunnel: TunnelMode | None = None
        self._rsd: RemoteServiceDiscoveryService | None = None
        self._rsd_stack = AsyncExitStack()
        self._dvt_stack = AsyncExitStack()
        self._location: LocationSimulation | None = None
        self._watch: asyncio.Task[None] | None = None
        self._simulation_written = False

    @staticmethod
    async def _mux_devices() -> list[usbmux.MuxDevice]:
        async with asyncio.timeout(4):
            return await usbmux.list_devices()

    @staticmethod
    def _connection(mux: usbmux.MuxDevice):
        return "USB" if mux.is_usb else "Wi-Fi"

    async def _describe(self, mux: usbmux.MuxDevice) -> Device | None:
        device = Device(udid=mux.serial, name="iPhone", connection=self._connection(mux))
        try:
            async with asyncio.timeout(3), open_lockdown(mux) as lockdown:
                if lockdown.all_values.get("DeviceClass") not in (None, "iPhone"):
                    return None
                device = device.model_copy(update={
                    "name": lockdown.display_name or "iPhone",
                    "version": lockdown.product_version,
                })
                if lockdown.paired:
                    enabled = await lockdown.get_developer_mode_status()
                    return device.model_copy(update={"developer_mode": enabled})
        except TRANSPORT_ERRORS:
            LOG.debug("Device details could not be read", exc_info=True)
        return device

    async def discover(self) -> list[Device]:
        try:
            records = await self._mux_devices()
        except TRANSPORT_ERRORS:
            LOG.debug("usbmux discovery unavailable", exc_info=True)
            return []
        devices = await asyncio.gather(*(self._describe(mux) for mux in records))
        unique = {(device.udid.casefold(), device.connection): device for device in devices if device}
        return sorted(unique.values(), key=lambda device: (device.connection != "USB", device.name.casefold()))

    async def _find(self, target: DeviceTarget) -> usbmux.MuxDevice:
        candidates = await self._mux_devices()
        candidates.sort(key=lambda candidate: not candidate.is_usb)
        for mux in candidates:
            if mux.serial.casefold() == target.udid.casefold() and (
                target.connection is None or target.connection == self._connection(mux)
            ):
                return mux
        raise DeviceError("The selected iPhone is no longer available. Reconnect and unlock it.", 404)

    async def _open_rsd(
        self, stack: AsyncExitStack, mux: usbmux.MuxDevice, mode: TunnelMode,
    ) -> RemoteServiceDiscoveryService:
        if mode == TunnelMode.TUNNELD:
            try:
                rsd = await get_tunneld_device_by_udid(mux.serial, tunneld_address=TUNNELD_ADDRESS)
            except TunneldConnectionError as exc:
                raise DeviceError("No local tunnel daemon at 127.0.0.1:49151. Start tunneld or select Auto No-Root.") from exc
            if rsd is None:
                raise DeviceError("The local tunnel daemon has no tunnel for this iPhone.")
            stack.push_async_callback(rsd.close)
            return rsd

        async def provider() -> TunnelProvider:
            # Pin the USB or Wi-Fi transport selected by the user. The RSD tunnel owns the
            # returned proxy. The surrounding stack keeps lockdown alive until RSD closes.
            lockdown = await stack.enter_async_context(open_lockdown(mux))
            return TunnelProvider(await CoreDeviceTunnelProxy.create(lockdown))

        try:
            return await stack.enter_async_context(UserspaceRsdTunnel(provider_factory=provider))
        except InvalidServiceError:
            if mux.is_usb:
                raise
            return await stack.enter_async_context(UserspaceRsdTunnel(serial=mux.serial, remotepairing=True))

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
                mux = await self._find(request)
                async with asyncio.timeout(24), open_lockdown(mux, autopair=True) as lockdown:
                    if not lockdown.paired:
                        raise DeviceError("Unlock the iPhone and trust this Mac over USB first.", 409)
                    if lockdown.all_values.get("DeviceClass") != "iPhone":
                        raise DeviceError("Select a paired iPhone.", 422)
                    version = lockdown.product_version
                    if Version(version) < Version("17.4"):
                        raise DeviceError("GeoSim Mac requires iOS 17.4 or later.", 409)
                    if not await lockdown.get_developer_mode_status():
                        raise DeviceError(DEVELOPER_MODE_INSTRUCTIONS, 409)
                    device = Device(
                        udid=mux.serial, name=lockdown.display_name or "iPhone", version=version,
                        connection=self._connection(mux), developer_mode=True,
                    )
                await self._close_unlocked()
                try:
                    async with AsyncExitStack() as stack, asyncio.timeout(18):
                        self._rsd = await self._open_rsd(stack, mux, request.tunnel)
                        try:
                            await self._open_dvt()
                        except (InvalidServiceError, DeveloperDiskImageNotFoundError, KeyError) as exc:
                            if await self._ddi_status(self._rsd) is not True:
                                raise DeviceError(
                                    "DVT is unavailable. Open Device Setup, choose Mount DDI, then reconnect.",
                                    409,
                                ) from exc
                            raise
                        self._rsd_stack = stack.pop_all()
                except BaseException:
                    await self._close_unlocked()
                    raise
            except (DeveloperModeIsNotEnabledError, PairingError) as exc:
                if isinstance(exc, DeveloperModeIsNotEnabledError):
                    raise DeviceError(DEVELOPER_MODE_INSTRUCTIONS, 409) from exc
                raise DeviceError("Unlock the iPhone and tap Trust when prompted, then reconnect.", 409) from exc
            except TRANSPORT_ERRORS as exc:
                LOG.info("Device connection could not be opened", exc_info=True)
                raise DeviceError("Could not open DVT. Unlock the iPhone, check the connection and try Mount DDI.") from exc

            self.device, self.tunnel = device, request.tunnel
            return device

    async def reveal(self, target: DeviceTarget) -> str:
        try:
            mux = await self._find(target)
            async with asyncio.timeout(12), open_lockdown(mux) as lockdown:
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
            mux = await self._find(target)
            async with self.lock, asyncio.timeout(180), open_lockdown(mux) as lockdown:
                if not lockdown.paired:
                    raise DeviceError("Unlock the iPhone and trust this Mac over USB first.", 409)
                if lockdown.has_developer_mode and not await lockdown.get_developer_mode_status():
                    raise DeviceError(DEVELOPER_MODE_INSTRUCTIONS, 409)
                if Version(lockdown.product_version) < CRYPTEX_IMAGE_MIN_VERSION:
                    await auto_mount(lockdown)
                elif self._rsd and self.device and self.device.udid.casefold() == mux.serial.casefold():
                    await auto_mount(self._rsd)
                else:
                    if self.device:
                        raise DeviceError("Restore GPS and quit the active connection before mounting on another iPhone.", 409)
                    async with AsyncExitStack() as stack:
                        rsd = await self._open_rsd(stack, mux, target.tunnel)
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
                await self._find(DeviceTarget(udid=self.device.udid, connection=self.device.connection))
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
        self.device = self.tunnel = self._rsd = None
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
