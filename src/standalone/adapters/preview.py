"""Bounded double-slot shared-memory JPEG preview channel (W03/W06)."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
from multiprocessing import shared_memory
import struct
import threading
import time
from typing import Any

MAX_JPEG_BYTES = 1024 * 1024  # 1 MiB hard cap per frame (supports crisp 1080p JPEG)
SLOT_HEADER_FMT = "<4IQI16s"  # magic(4), version(4), generation(4), frame_id(4), mono_ms(8), length(4), sha16(16)
SLOT_HEADER_SIZE = struct.calcsize(SLOT_HEADER_FMT)
SLOT_SIZE = SLOT_HEADER_SIZE + MAX_JPEG_BYTES
CHANNEL_MAGIC = 0x3156554D  # "MUV1"
CHANNEL_VERSION = 1


@dataclass(frozen=True)
class PreviewPacket:
    seq: int
    generation: int
    frame_id: int
    mono_ms: int
    width: int
    height: int
    backend: str
    jpeg_bytes: bytes
    age_ms: int = 0
    corrupted: bool = False

    def to_data_url(self) -> str:
        if not self.jpeg_bytes or self.corrupted:
            return ""
        b64 = base64.b64encode(self.jpeg_bytes).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"

    def to_meta(self, *, include_image: bool = True) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "generation": self.generation,
            "frame_id": self.frame_id,
            "mono_ms": self.mono_ms,
            "width": self.width,
            "height": self.height,
            "backend": self.backend,
            "bytes": len(self.jpeg_bytes),
            "age_ms": self.age_ms,
            "corrupted": self.corrupted,
            "image": self.to_data_url() if include_image else "",
        }


class SharedPreviewChannel:
    """Thread-safe double-slot preview buffer optionally backed by Windows shared memory."""

    def __init__(self, name: str | None = None, *, use_shared_memory: bool = False) -> None:
        self.name = name or ""
        self._lock = threading.Lock()
        self._slots: list[bytearray] = [bytearray(SLOT_SIZE), bytearray(SLOT_SIZE)]
        self._write_idx = 0
        self._seq = 0
        self._latest_meta: dict[str, Any] = {}
        self._shm: shared_memory.SharedMemory | None = None
        if use_shared_memory:
            try:
                self._shm = shared_memory.SharedMemory(
                    name=name or None,
                    create=True,
                    size=SLOT_SIZE * 2,
                )
                self.name = self._shm.name
            except OSError:
                self._shm = None

    @property
    def seq(self) -> int:
        with self._lock:
            return self._seq

    def publish(
        self,
        jpeg_bytes: bytes,
        *,
        generation: int,
        frame_id: int,
        mono_ms: int | None = None,
        width: int = 1920,
        height: int = 1080,
        backend: str = "",
    ) -> tuple[bool, str]:
        if not jpeg_bytes:
            return False, "empty_jpeg"
        if len(jpeg_bytes) > MAX_JPEG_BYTES:
            return False, f"jpeg_too_large:{len(jpeg_bytes)}"
        # Quick JPEG SOI marker check
        if len(jpeg_bytes) < 4 or jpeg_bytes[0:2] != b"\xff\xd8":
            return False, "invalid_jpeg_header"

        ts_ms = int(time.monotonic() * 1000) if mono_ms is None else int(mono_ms)
        digest = hashlib.sha256(jpeg_bytes).digest()[:16]
        hdr = struct.pack(
            SLOT_HEADER_FMT,
            CHANNEL_MAGIC,
            CHANNEL_VERSION,
            int(generation),
            int(frame_id),
            ts_ms,
            len(jpeg_bytes),
            digest,
        )
        with self._lock:
            idx = self._write_idx % 2
            buf = self._slots[idx]
            buf[:SLOT_HEADER_SIZE] = hdr
            buf[SLOT_HEADER_SIZE : SLOT_HEADER_SIZE + len(jpeg_bytes)] = jpeg_bytes
            if self._shm is not None and self._shm.buf is not None:
                base = idx * SLOT_SIZE
                self._shm.buf[base : base + SLOT_HEADER_SIZE] = hdr
                self._shm.buf[base + SLOT_HEADER_SIZE : base + SLOT_HEADER_SIZE + len(jpeg_bytes)] = jpeg_bytes
            self._write_idx = (idx + 1) % 2
            self._seq += 1
            self._latest_meta = {
                "slot": idx,
                "seq": self._seq,
                "generation": int(generation),
                "frame_id": int(frame_id),
                "mono_ms": ts_ms,
                "width": int(width),
                "height": int(height),
                "backend": backend,
            }
        return True, "ok"

    def read_latest(self, *, expected_generation: int | None = None) -> PreviewPacket | None:
        with self._lock:
            if not self._latest_meta:
                return None
            meta = dict(self._latest_meta)
            idx = meta["slot"]
            raw_hdr = bytes(self._slots[idx][:SLOT_HEADER_SIZE])
            magic, ver, gen, fid, ts_ms, length, digest = struct.unpack(SLOT_HEADER_FMT, raw_hdr)
            if magic != CHANNEL_MAGIC or ver != CHANNEL_VERSION or length <= 0 or length > MAX_JPEG_BYTES:
                return PreviewPacket(
                    seq=meta["seq"],
                    generation=gen,
                    frame_id=fid,
                    mono_ms=ts_ms,
                    width=meta["width"],
                    height=meta["height"],
                    backend=meta["backend"],
                    jpeg_bytes=b"",
                    corrupted=True,
                )
            payload = bytes(self._slots[idx][SLOT_HEADER_SIZE : SLOT_HEADER_SIZE + length])

        if expected_generation is not None and gen != expected_generation:
            return None
        actual_digest = hashlib.sha256(payload).digest()[:16]
        corrupted = (actual_digest != digest) or (payload[:2] != b"\xff\xd8")
        age_ms = max(0, int(time.monotonic() * 1000) - int(ts_ms))
        return PreviewPacket(
            seq=meta["seq"],
            generation=gen,
            frame_id=fid,
            mono_ms=ts_ms,
            width=meta["width"],
            height=meta["height"],
            backend=meta["backend"],
            jpeg_bytes=b"" if corrupted else payload,
            age_ms=age_ms,
            corrupted=corrupted,
        )

    def clear(self) -> None:
        with self._lock:
            self._latest_meta.clear()
            for slot in self._slots:
                slot[:SLOT_HEADER_SIZE] = b"\x00" * SLOT_HEADER_SIZE

    def close(self) -> None:
        with self._lock:
            self._latest_meta.clear()
            if self._shm is not None:
                try:
                    self._shm.close()
                    self._shm.unlink()
                except Exception:
                    pass
                self._shm = None
