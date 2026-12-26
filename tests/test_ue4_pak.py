"""Tests for UE4 `.pak` reader and writer (v4 and v7, uncompressed and Zlib compressed)."""

from pathlib import Path

import pytest

from jfo_filter.ue4_pak import PakReader, PakWriter


@pytest.mark.parametrize("version", [4, 7])
@pytest.mark.parametrize("compress", [False, True])
def test_pak_write_and_read_round_trip(tmp_path: Path, version: int, compress: bool):
    pak_path = tmp_path / f"test_v{version}_{compress}_P.pak"
    writer = PakWriter(mount_point="../../../", version=version, compress=compress)

    small_payload = b"hello jedi"
    large_payload = (b"SwGame localization binary payload 0123456789ABCDEF\n" * 4000)

    writer.add_bytes("SwGame/Content/Localization/Game/en/Game.locres", large_payload)
    writer.add_bytes("SwGame/Content/WwiseAudio/small.txt", small_payload)
    writer.write(pak_path)

    reader = PakReader(pak_path)
    assert reader.info.version == version
    assert reader.info.mount_point == "../../../"
    files = reader.list_files()
    assert files == [
        "SwGame/Content/Localization/Game/en/Game.locres",
        "SwGame/Content/WwiseAudio/small.txt",
    ]
    assert reader.read_file("SwGame/Content/Localization/Game/en/Game.locres") == large_payload
    assert reader.read_file("SwGame/Content/WwiseAudio/small.txt") == small_payload
