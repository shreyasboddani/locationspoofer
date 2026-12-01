import asyncio
from types import SimpleNamespace

import pytest

from backend import device_bridge
from backend.models import DeviceTarget


def test_discovers_paired_bonjour_iphone_without_usbmux(monkeypatch):
    mac_observations = []

    class WifiPhone:
        paired = True
        udid = "ABC-123"
        all_values = {"DeviceClass": "iPhone"}
        display_name = "Test iPhone"
        product_version = "27.2.1"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            mac_observations.append("closed")

        async def get_developer_mode_status(self):
            return True

    async def browse(*, only_paired, timeout):
        assert only_paired and timeout > 0
        unpaired = WifiPhone()
        unpaired.paired = False
        yield "unpaired.local", unpaired
        yield "iphone.local", WifiPhone()

    async def unavailable():
        raise OSError("usbmuxd unavailable")

    monkeypatch.setattr(device_bridge, "get_mobdev2_lockdowns", browse)
    monkeypatch.setattr(device_bridge.usbmux, "list_devices", unavailable)

    async def verify():
        bridge = device_bridge.DeviceBridge()
        devices = await bridge.discover()
        assert [(phone.name, phone.connection, phone.developer_mode) for phone in devices] == [
            ("Test iPhone", "Wi-Fi", True),
        ]
        link = await bridge._find(DeviceTarget(udid="abc-123", connection="Wi-Fi"))
        assert link.hostname == "iphone.local"
        assert link.mux is None
        with pytest.raises(device_bridge.DeviceError):
            await bridge._find(DeviceTarget(udid="abc-123", connection="USB"))

    asyncio.run(verify())
    assert mac_observations == ["closed", "closed"]


def test_wifi_bootstrap_reuses_pairing_and_only_sets_when_needed(monkeypatch, tmp_path):
    phone = SimpleNamespace(wifi=False, pair_record={"HostID": "test-host", "HostPrivateKey": b"test-only"})

    class Lockdown:
        paired = True
        all_values = {"DeviceClass": "iPhone"}
        pair_record = phone.pair_record

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def get_enable_wifi_connections(self):
            return phone.wifi

        async def set_enable_wifi_connections(self, value):
            assert phone.wifi is False
            phone.wifi = value

    async def usb_records():
        return [device_bridge.usbmux.MuxDevice(1, "ABC-123", "USB")]

    async def open_usb(**request):
        assert request["connection_type"] == "USB" and request["autopair"] is False
        return Lockdown()

    monkeypatch.setattr(device_bridge.usbmux, "list_devices", usb_records)
    monkeypatch.setattr(device_bridge, "create_using_usbmux", open_usb)
    monkeypatch.setattr(device_bridge, "get_home_folder", lambda: tmp_path)

    async def verify():
        bridge = device_bridge.DeviceBridge()
        for _ in range(2):
            assert "enabled" in await bridge.enable_wifi(DeviceTarget(udid="ABC-123", connection="USB"))
        with pytest.raises(device_bridge.DeviceError):
            await bridge.enable_wifi(DeviceTarget(udid="ABC-123", connection="Wi-Fi"))

    asyncio.run(verify())
    cache = tmp_path / "ABC-123.plist"
    assert phone.wifi and cache.stat().st_mode & 0o777 == 0o600
