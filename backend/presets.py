"""Atomic JSON storage for location and route presets."""

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from uuid import UUID, uuid4

from backend.models import Preset, PresetInput, PresetStore

ROOT = Path(__file__).resolve().parent.parent


def presets_path() -> Path:
    if custom := os.environ.get("GEOSIM_DATA_DIR"):
        return Path(custom).expanduser() / "presets.json"
    if getattr(sys, "frozen", False):
        return Path.home() / "Library" / "Application Support" / "GeoSim Mac" / "data" / "presets.json"
    return ROOT / "data" / "presets.json"


class Presets:
    def __init__(self, path: Path):
        self.path = path
        self.lock = asyncio.Lock()

    def _read(self) -> PresetStore:
        try:
            return PresetStore.model_validate_json(self.path.read_bytes())
        except FileNotFoundError:
            return PresetStore()

    def _write(self, data: PresetStore) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=self.path.parent, prefix=".presets-", delete=False, mode="w", encoding="utf-8"
        ) as file:
            temporary = Path(file.name)
            try:
                file.write(data.model_dump_json(indent=2) + "\n")
                file.flush()
                os.fsync(file.fileno())
                temporary.replace(self.path)
            finally:
                temporary.unlink(missing_ok=True)

    async def list(self) -> list[Preset]:
        async with self.lock:
            return self._read().presets

    async def create(self, values: PresetInput) -> Preset:
        async with self.lock:
            data = self._read()
            preset = Preset(**values.model_dump(), id=uuid4())
            data.presets.append(preset)
            self._write(data)
            return preset

    async def rename(self, preset_id: UUID, name: str) -> Preset:
        async with self.lock:
            data = self._read()
            for index, preset in enumerate(data.presets):
                if preset.id == preset_id:
                    updated = preset.model_copy(update={"name": name})
                    data.presets[index] = updated
                    self._write(data)
                    return updated
            raise KeyError(preset_id)

    async def delete(self, preset_id: UUID) -> None:
        async with self.lock:
            data = self._read()
            for index, preset in enumerate(data.presets):
                if preset.id == preset_id:
                    del data.presets[index]
                    self._write(data)
                    return
            raise KeyError(preset_id)
