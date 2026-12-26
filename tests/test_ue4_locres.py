"""Tests for UE4 `.locres` binary parser and serializer across versions 0, 1, 2, 3."""

import pytest

from jfo_filter.ue4_locres import (
    LOCRES_MAGIC,
    LocResEntry,
    LocResFile,
    LocResNamespace,
    LocResVersion,
)


@pytest.mark.parametrize(
    "version",
    [
        LocResVersion.LEGACY,
        LocResVersion.COMPACT,
        LocResVersion.OPTIMIZED,
        LocResVersion.OPTIMIZED_CITYHASH64_UTF16,
    ],
)
def test_locres_round_trip_all_versions(version: LocResVersion):
    ns1 = LocResNamespace(
        name="Subtitles",
        name_hash=0x11223344,
        entries=[
            LocResEntry("Subtitles", "CAL_001", "Damn, that bridge is out!", 0xAAAA0001, 0x1001),
            LocResEntry("Subtitles", "CAL_002", "Repeated line", 0xAAAA0002, 0x1002),
            LocResEntry("Subtitles", "CAL_003", "Repeated line", 0xAAAA0003, 0x1003),
            LocResEntry("Subtitles", "CAL_UNI", "Caf\u00e9 \u2014 Obi-Wan\u2019s holocron", 0xAAAA0004, 0x1004),
        ],
    )
    ns2 = LocResNamespace(
        name="UI",
        name_hash=0x55667788,
        entries=[
            LocResEntry("UI", "EMPTY", "", 0x0, 0x2001),
        ],
    )
    original = LocResFile(version=version, namespaces=[ns1, ns2])

    blob = original.to_bytes()
    if version != LocResVersion.LEGACY:
        assert blob[:16] == LOCRES_MAGIC

    parsed = LocResFile.from_bytes(blob)
    assert parsed.version == version
    assert parsed.entry_count() == 5
    assert parsed.get("Subtitles", "CAL_001") == "Damn, that bridge is out!"
    assert parsed.get("Subtitles", "CAL_002") == "Repeated line"
    assert parsed.get("Subtitles", "CAL_003") == "Repeated line"
    assert parsed.get("Subtitles", "CAL_UNI") == "Caf\u00e9 \u2014 Obi-Wan\u2019s holocron"
    assert parsed.get("UI", "EMPTY") == ""

    # Verify hashes preserved on v2/v3
    if version >= LocResVersion.OPTIMIZED:
        assert parsed.namespaces[0].name_hash == 0x11223344
        assert parsed.namespaces[0].entries[0].key_hash == 0x1001
        assert parsed.namespaces[0].entries[0].source_string_hash == 0xAAAA0001
