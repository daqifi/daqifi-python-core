"""SD listings leave out the firmware's manifest while its recording is
listed (#302), by daqifi-core's pairing rules (daqifi/daqifi-core#1325).

Firmware v3.10.0 writes ``<recording>.mfst`` next to each SD recording, and
the listing returns it like any other file.
"""
import importlib.util
import os
from unittest import mock

import pytest

from daqifi._internal.sd_manifest import possible_paths, without_paired_manifests
from daqifi.device import NyquistDevice

_spec = importlib.util.spec_from_file_location(
    "_sd_by_path_302",
    os.path.join(os.path.dirname(__file__), "test_sd_download_by_path_287.py"),
)
_by_path = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_by_path)


# ---- the rules ---------------------------------------------------------------


def test_the_places_a_files_manifest_can_be_are_nearest_first() -> None:
    assert possible_paths("DAQiFi/P001/exp-2.csv") == [
        "DAQiFi/P001/exp-2.csv.mfst",
        "DAQiFi/exp-2.csv.mfst",
        "DAQiFi/P001/exp.csv.mfst",
        "DAQiFi/exp.csv.mfst",
    ]
    assert possible_paths("DAQiFi/exp.csv") == ["DAQiFi/exp.csv.mfst"]
    assert possible_paths("DAQiFi/exp.csv.mfst") == []


@pytest.mark.parametrize(
    "listing, shown",
    [
        # A recording and its manifest.
        (["DAQiFi/exp.csv", "DAQiFi/exp.csv.mfst"], ["DAQiFi/exp.csv"]),
        # Its recording is gone: the manifest blocks the name, so it is shown.
        (["DAQiFi/exp.csv.mfst"], ["DAQiFi/exp.csv.mfst"]),
        # A part is enough, beside it or in a bucket folder.
        (["DAQiFi/exp-1.csv", "DAQiFi/exp.csv.mfst"], ["DAQiFi/exp-1.csv"]),
        (["DAQiFi/P001/exp-2.csv", "DAQiFi/exp.csv.mfst"], ["DAQiFi/P001/exp-2.csv"]),
        # The nearest name only: exp-1.csv with its own manifest is a recording.
        (
            ["DAQiFi/exp-1.csv", "DAQiFi/exp-1.csv.mfst", "DAQiFi/exp.csv.mfst"],
            ["DAQiFi/exp-1.csv", "DAQiFi/exp.csv.mfst"],
        ),
        # Case is ignored, as on the card.
        (["DAQiFi/EXP.CSV", "daqifi/exp.csv.MFST"], ["DAQiFi/EXP.CSV"]),
        # Paths are compared whole: another directory's manifest is not this one's.
        (["DAQiFi/exp.csv", "Lab/exp.csv.mfst"], ["DAQiFi/exp.csv", "Lab/exp.csv.mfst"]),
        # A .mfst with no file of its name is shown.
        (["DAQiFi/notes.mfst"], ["DAQiFi/notes.mfst"]),
        # A part number starts at 1 and has no leading zero.
        (["DAQiFi/exp-0.csv", "DAQiFi/exp.csv.mfst"], ["DAQiFi/exp-0.csv", "DAQiFi/exp.csv.mfst"]),
        (["DAQiFi/exp-01.csv", "DAQiFi/exp.csv.mfst"], ["DAQiFi/exp-01.csv", "DAQiFi/exp.csv.mfst"]),
        # A bucket folder is P and three digits, in any case, also at the root.
        (["DAQiFi/p001/exp-1.csv", "DAQiFi/exp.csv.mfst"], ["DAQiFi/p001/exp-1.csv"]),
        (["DAQiFi/P0001/exp-1.csv", "DAQiFi/exp.csv.mfst"], ["DAQiFi/P0001/exp-1.csv", "DAQiFi/exp.csv.mfst"]),
        (["P001/exp-1.csv", "exp.csv.mfst"], ["P001/exp-1.csv"]),
        # The extension is the last dot's, and a part's name has a stem.
        (["DAQiFi/my.run-1.csv", "DAQiFi/my.run.csv.mfst"], ["DAQiFi/my.run-1.csv"]),
        (["DAQiFi/exp-1.tar.gz", "DAQiFi/exp.tar.gz.mfst"], ["DAQiFi/exp-1.tar.gz", "DAQiFi/exp.tar.gz.mfst"]),
        (["DAQiFi/-1.csv", "DAQiFi/.csv.mfst"], ["DAQiFi/-1.csv", "DAQiFi/.csv.mfst"]),
        # The firmware's part numbers run from 1 to 10063 (audit round 2).
        (["DAQiFi/run-10063.csv", "DAQiFi/run.csv.mfst"], ["DAQiFi/run-10063.csv"]),
        (["DAQiFi/run-10064.csv", "DAQiFi/run.csv.mfst"], ["DAQiFi/run-10064.csv", "DAQiFi/run.csv.mfst"]),
        (["DAQiFi/run-20261101.csv", "DAQiFi/run.csv.mfst"], ["DAQiFi/run-20261101.csv", "DAQiFi/run.csv.mfst"]),
        # The number runs up to the last dot, or to the end with no dot.
        (["DAQiFi/data.backup-1", "DAQiFi/data.backup.mfst"], ["DAQiFi/data.backup-1", "DAQiFi/data.backup.mfst"]),
        (["DAQiFi/exp-1", "DAQiFi/exp.mfst"], ["DAQiFi/exp-1"]),
    ],
)
def test_a_manifest_is_left_out_while_its_recording_is_listed(listing, shown) -> None:
    assert without_paired_manifests(listing) == shown


# ---- DaqifiStreamingDevice -------------------------------------------------

CARD = {
    "DAQiFi/exp.csv": b"t,a\n",
    "DAQiFi/exp.csv.mfst": b"DAQiFi/exp.csv,4,0x00000000\n",
    "DAQiFi/old.csv.mfst": b"DAQiFi/old.csv,4,0x00000000\n",
}


def test_the_streaming_device_leaves_a_paired_manifest_out_and_it_still_downloads() -> None:
    device, _ = _by_path._device(CARD, version="3.10.0", listed=False)
    try:
        listed = [f.path for f in device.get_sd_card_files()]
        assert listed == ["DAQiFi/exp.csv", "DAQiFi/old.csv.mfst"]
        assert [f.path for f in device.sd_card_files] == listed
        data, _ = _by_path._download(device, "DAQiFi/exp.csv.mfst")
        assert data == CARD["DAQiFi/exp.csv.mfst"]
    finally:
        device.disconnect()


# ---- NyquistDevice -----------------------------------------------------------


def test_the_nyquist_listing_still_shows_every_manifest() -> None:
    # NyquistDevice has no delete cascade, so hiding a paired manifest there
    # would leave it behind after a "delete every listed file" loop. Its
    # listing stays as before #313; #302 stays open for this class.
    device = NyquistDevice("/dev/null-fake")
    device._comm = mock.MagicMock()
    device._comm.send_command.return_value = (
        "DAQiFi/exp.csv 4\r\nDAQiFi/exp.csv.mfst 28\r\nDAQiFi/old.csv.mfst 28\r\n"
        "__END_OF_LIST__ OK"
    )
    assert device.sd_list_files() == [
        "DAQiFi/exp.csv", "DAQiFi/exp.csv.mfst", "DAQiFi/old.csv.mfst"
    ]
    assert device.sd_get_file_size("DAQiFi/exp.csv.mfst") == 28
