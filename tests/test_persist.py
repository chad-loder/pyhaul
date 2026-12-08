"""Tests for pyhaul.persist — checkpoint serialization and atomic writes."""

from __future__ import annotations

from pathlib import Path

import pytest

from pyhaul._types import EMPTY_ETAG, ControlFileError, ETag
from pyhaul.checkpoint import LATEST_VERSION, Checkpoint, registry
from pyhaul.persist import (
    ctrl_path_for,
    write_atomic,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_checkpoint(**overrides: object) -> Checkpoint:
    defaults: dict[str, object] = {
        "version": LATEST_VERSION,
        "start": 0,
        "extent": 104857600,
        "valid_length": 67108864,
        "etag": ETag.from_canonical("abc123"),
        "block_size": 8 * 1024 * 1024,
        "hashes": [b"h" * 32] * 8,
        "reported_length": 104857600,
    }
    defaults.update(overrides)
    return Checkpoint(**defaults)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# ctrl_path_for
# ---------------------------------------------------------------------------


class TestCtrlPathFor:
    def test_appends_ctrl_suffix(self, tmp_path: Path) -> None:
        part = tmp_path / "file.bin.part"
        assert ctrl_path_for(part) == tmp_path / "file.bin.part.ctrl"

    def test_double_suffix(self, tmp_path: Path) -> None:
        part = tmp_path / "archive.tar.gz.part"
        assert ctrl_path_for(part) == tmp_path / "archive.tar.gz.part.ctrl"


# ---------------------------------------------------------------------------
# Round-trip: serialize → deserialize
# ---------------------------------------------------------------------------


class TestRoundTrip:
    def test_known_total(self) -> None:
        cp = _make_checkpoint()
        raw = registry.dump(cp)
        restored = registry.load(raw)
        assert restored == cp

    def test_null_extent(self) -> None:
        cp = _make_checkpoint(extent=None)
        raw = registry.dump(cp)
        restored = registry.load(raw)
        assert restored.extent is None
        assert restored == cp

    def test_null_reported_length(self) -> None:
        cp = _make_checkpoint(reported_length=None)
        raw = registry.dump(cp)
        restored = registry.load(raw)
        assert restored.reported_length is None

    def test_empty_etag(self) -> None:
        cp = _make_checkpoint(etag=EMPTY_ETAG)
        raw = registry.dump(cp)
        restored = registry.load(raw)
        assert restored.etag == EMPTY_ETAG

    def test_zero_valid_length(self) -> None:
        cp = _make_checkpoint(valid_length=0, hashes=[])
        raw = registry.dump(cp)
        restored = registry.load(raw)
        assert restored.valid_length == 0

    def test_nonzero_start(self) -> None:
        cp = _make_checkpoint(start=1048576, extent=1048576)
        raw = registry.dump(cp)
        restored = registry.load(raw)
        assert restored.start == 1048576

    def test_with_hashes(self) -> None:
        hashes = [b"\x00" * 32, b"\xff" * 32]
        cp = _make_checkpoint(valid_length=2 * 8 * 1024 * 1024, hashes=hashes)
        raw = registry.dump(cp)
        restored = registry.load(raw)
        assert restored.hashes == hashes
        assert restored == cp

    @pytest.mark.parametrize("reported_length", [104857600, None])
    @pytest.mark.parametrize("etag_length", range(1, 9))
    def test_tail_hash_at_every_alignment(self, etag_length: int, reported_length: int | None) -> None:
        """Eight consecutive ETag lengths cover every padding size, including none."""
        cp = _make_checkpoint(
            valid_length=9437184,
            etag=ETag.from_canonical("x" * etag_length),
            hashes=[b"h" * 32],
            tail_hash=b"t" * 32,
            reported_length=reported_length,
        )
        raw = registry.dump(cp)
        header_size = int.from_bytes(raw[6:8], "little")
        assert header_size % 8 == 0
        assert registry.load(raw) == cp

    def test_loads_stray_tail_hash_written_by_1_0_0(self) -> None:
        """pyhaul 1.0.0 wrote a second tail hash, without a CRC, after the padding.

        This file has no padding, so the stray copy directly follows the valid records.
        """
        raw = bytes.fromhex(
            "4841554c01009b00000090000000000000008000000000000040754f000000000000000000000000"
            "0113002236623065663166302d346637353430303022c4af91aa0208000040754f000000004a6e7b"
            "e5032000747474747474747474747474747474747474747474747474747474747474747402422188"
            "03200074747474747474747474747474747474747474747474747474747474747474746868686868"
            "686868686868686868686868686868686868686868686868686868"
        )
        assert registry.load(raw) == _make_checkpoint(
            extent=1333084160,
            valid_length=9437184,
            etag=ETag.from_canonical('"6b0ef1f0-4f754000"'),
            hashes=[b"h" * 32],
            tail_hash=b"t" * 32,
            reported_length=1333084160,
        )


# ---------------------------------------------------------------------------
# Corrupt / invalid input
# ---------------------------------------------------------------------------


class TestDeserializeErrors:
    def test_empty_bytes(self) -> None:
        with pytest.raises(ControlFileError, match="empty"):
            registry.load(b"")

    def test_unrecognized_not_haul(self) -> None:
        with pytest.raises(ControlFileError, match="unrecognized"):
            registry.load(b"INVALID")

    def test_wrong_magic(self) -> None:
        with pytest.raises(ControlFileError, match="unrecognized"):
            registry.load(b"NOTH" + b"\x04" + b"\x00" * 32)

    def test_wrong_version(self) -> None:
        with pytest.raises(ControlFileError, match="unsupported"):
            registry.load(b"HAUL" + b"\xff" + b"\x00" * 32)

    @pytest.mark.parametrize(
        ("offset", "size", "value", "match"),
        [
            pytest.param(6, 2, 8, "header size", id="header-too-small"),
            pytest.param(6, 2, 60000, "header size", id="header-past-the-end"),
            pytest.param(16, 8, 0, "block size", id="block-size-zero"),
            pytest.param(16, 8, 1 << 40, "block size", id="block-size-huge"),
            pytest.param(16, 8, 1 << 20, "full blocks", id="block-size-wrong"),
            pytest.param(8, 8, 1 << 20, "full blocks", id="cursor-in-another-block"),
            pytest.param(8, 8, 67108864 + 4096, "tail hash", id="cursor-past-a-full-block"),
        ],
    )
    def test_damaged_header(self, offset: int, size: int, value: int, match: str) -> None:
        raw = bytearray(registry.dump(_make_checkpoint()))
        raw[offset : offset + size] = value.to_bytes(size, "little")
        with pytest.raises(ControlFileError, match=match):
            registry.load(bytes(raw))


# ---------------------------------------------------------------------------
# Atomic write / read_checkpoint
# ---------------------------------------------------------------------------


class TestAtomicWriteAndRead:
    def test_write_and_read_round_trip(self, tmp_path: Path) -> None:
        cp = _make_checkpoint()
        ctrl = tmp_path / "file.bin.part.ctrl"
        write_atomic(ctrl, registry.dump(cp))
        restored = registry.load(ctrl.read_bytes())
        assert restored == cp

    def test_write_is_atomic_no_partial_file(self, tmp_path: Path) -> None:
        """The .tmp file should not linger after a successful write."""
        ctrl = tmp_path / "file.bin.part.ctrl"
        write_atomic(ctrl, registry.dump(_make_checkpoint()))
        assert not ctrl.with_suffix(".ctrl.tmp").exists()

    def test_overwrite_preserves_atomicity(self, tmp_path: Path) -> None:
        ctrl = tmp_path / "file.bin.part.ctrl"
        write_atomic(ctrl, registry.dump(_make_checkpoint(extent=100)))
        write_atomic(ctrl, registry.dump(_make_checkpoint(extent=200)))
        restored = registry.load(ctrl.read_bytes())
        assert restored.extent == 200


# ---------------------------------------------------------------------------
# Checkpoint is immutable
# ---------------------------------------------------------------------------


class TestCheckpointImmutable:
    def test_frozen(self) -> None:
        cp = _make_checkpoint()
        with pytest.raises(Exception, match=r"frozen|cannot assign"):
            cp.valid_length = 999  # type: ignore[misc]
