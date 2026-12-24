"""SD listings leave out the firmware's manifest while its recording is
listed (#302), by daqifi-core's pairing rules (daqifi/daqifi-core#1325).

Firmware v3.10.0 writes ``<recording>.mfst`` next to each SD recording, and
the listing returns it like any other file.
"""
import importlib.util
import threading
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


# ---- the delete cascade (DaqifiStreamingDevice) -------------------------------

REC = b"DAQiFi/exp.csv,4,0x00000000\n"
TWO_PARTS = b"DAQiFi/exp.csv,4,0x00000000\nDAQiFi/exp-1.csv,4,0x00000000\n"


def _delete(card_files, name, version="3.10.0", **kw):
    """Delete ``name`` and return the device's files and the commands sent."""
    device, card = _by_path._device(card_files, version=version, listed=False, **kw)
    try:
        device.delete_sd_card_file(name)
        return sorted(card.files), card.asked
    finally:
        device.disconnect()


def test_deleting_a_recording_deletes_its_manifest() -> None:
    files, asked = _delete({"DAQiFi/exp.csv": b"t,a\n", "DAQiFi/exp.csv.mfst": REC}, "exp.csv")
    assert files == []
    assert asked == ["exp.csv", "exp.csv.mfst", "exp.csv.mfst"]  # DELete, GET, DELete


def test_deleting_every_listed_file_leaves_nothing_behind() -> None:
    # The audit's round-2 case: the listing hides paired manifests, so a loop
    # over it only deletes the recordings.
    card_files = {
        "DAQiFi/exp.csv": b"t,a\n", "DAQiFi/exp.csv.mfst": REC,
        "DAQiFi/run.csv": b"t,a\n",
        "DAQiFi/run.csv.mfst": b"DAQiFi/run.csv,4,0x00000000\n",
    }
    device, card = _by_path._device(card_files, version="3.10.0", listed=False)
    try:
        for f in device.get_sd_card_files():
            device.delete_sd_card_file(f.file_name)
        assert card.files == {}
        assert device.sd_card_files == ()
    finally:
        device.disconnect()


def test_a_manifest_that_still_describes_a_listed_part_stays() -> None:
    files, asked = _delete(
        {"DAQiFi/exp.csv": b"t,a\n", "DAQiFi/exp-1.csv": b"t,a\n", "DAQiFi/exp.csv.mfst": TWO_PARTS},
        "exp.csv",
    )
    assert files == ["DAQiFi/exp-1.csv", "DAQiFi/exp.csv.mfst"]
    assert asked == ["exp.csv", "exp.csv.mfst"]  # read, not deleted


def test_deleting_the_last_part_deletes_the_recordings_manifest() -> None:
    files, _ = _delete({"DAQiFi/exp-1.csv": b"t,a\n", "DAQiFi/exp.csv.mfst": TWO_PARTS}, "exp-1.csv")
    assert files == []


@pytest.mark.parametrize(
    "contents",
    [
        b"my own notes\n",                                  # not a record
        REC + b"notes\n",                                   # one line is not a record
        REC + b"DAQiFi/x.csv,4,0x0000\n",                   # one record is malformed
        REC + b"DAQiFi/exp-1.csv,4,0x00000000",             # text after the last line end
        b"DAQiFi/other.csv,4,0x00000000\n",                 # does not describe the file
        b"\n",                                              # no records
    ],
)
def test_a_file_that_is_not_this_files_manifest_stays(contents) -> None:
    files, asked = _delete({"DAQiFi/exp.csv": b"t,a\n", "DAQiFi/exp.csv.mfst": contents}, "exp.csv")
    assert files == ["DAQiFi/exp.csv.mfst"]
    assert asked == ["exp.csv", "exp.csv.mfst"]  # read, not deleted


def test_an_empty_manifest_is_not_read() -> None:
    files, asked = _delete({"DAQiFi/exp.csv": b"t,a\n", "DAQiFi/exp.csv.mfst": b""}, "exp.csv")
    assert files == ["DAQiFi/exp.csv.mfst"]
    assert asked == ["exp.csv"]


def test_names_and_records_are_compared_without_case() -> None:
    files, _ = _delete(
        {"DAQiFi/EXP.csv": b"t,a\n", "DAQiFi/exp.CSV.MFST": b"daqifi/exp.csv,4,0x0000abcd,partial\n"},
        "exp.csv",
    )
    assert files == []


def test_a_manifest_too_big_to_be_one_is_not_read() -> None:
    big = REC * (1024 * 1024 // len(REC) + 1)
    files, asked = _delete({"DAQiFi/exp.csv": b"t,a\n", "DAQiFi/exp.csv.mfst": big}, "exp.csv")
    assert files == ["DAQiFi/exp.csv.mfst"]
    assert asked == ["exp.csv"]


def test_a_manifest_name_listed_twice_is_not_read() -> None:
    files, asked = _delete(
        {"DAQiFi/exp.csv": b"t,a\n", "DAQiFi/exp.csv.mfst": REC, "DAQiFi/P001/exp.csv.mfst": REC},
        "exp.csv",
    )
    assert "DAQiFi/exp.csv.mfst" in files
    assert asked == ["exp.csv"]


def test_without_a_marked_listing_nothing_more_is_deleted() -> None:
    # Firmware that has not reported its version: the listing after the
    # delete is not known to be complete, so it is no proof.
    files, asked = _delete(
        {"DAQiFi/exp.csv": b"t,a\n", "DAQiFi/exp.csv.mfst": REC}, "exp.csv", known=False
    )
    assert files == ["DAQiFi/exp.csv.mfst"]
    assert asked == ["exp.csv"]


def test_a_file_of_the_same_name_still_listed_is_no_proof() -> None:
    files, asked = _delete(
        {"DAQiFi/exp.csv": b"t,a\n", "DAQiFi/P001/exp.csv": b"t,a\n", "DAQiFi/exp.csv.mfst": REC},
        "exp.csv",
    )
    assert "DAQiFi/exp.csv.mfst" in files
    assert asked == ["exp.csv"]


class _ManifestReadStalls(_by_path._Card):
    """Sends half of the manifest, then the rest only after ``delay_s``.

    Replies are kept in order: anything asked meanwhile waits behind it."""

    delay_s = 1.0

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.held = None
        self.released = threading.Event()

    def feed(self, data):
        if self.held is not None:
            self.held.append(data)
        else:
            super().feed(data)

    def _release(self, rest):
        held, self.held = self.held, None
        super().feed(rest)
        for d in held:
            super().feed(d)
        self.released.set()

    def _answer(self, line):
        if "SD:GET" in line and ".mfst" in line:
            self.asked.append("GET-stalled")
            body = self.files["DAQiFi/exp.csv.mfst"] + _by_path.END_OF_FILE_MARKER
            half = len(body) // 2
            super().feed(body[:half])
            self.held = []
            threading.Timer(self.delay_s, lambda: self._release(body[half:])).start()
            return
        super()._answer(line)


def test_a_manifest_read_that_times_out_does_not_fail_the_delete(monkeypatch) -> None:
    monkeypatch.setattr(_by_path, "_Card", _ManifestReadStalls)
    device, card = _by_path._device(
        {"DAQiFi/exp.csv": b"t,a\n", "DAQiFi/exp.csv.mfst": REC}, version="3.10.0", listed=False
    )
    try:
        device._SD_DOWNLOAD_IDLE_TIMEOUT_S = 0.2
        device.delete_sd_card_file("exp.csv")  # no exception: the recording is gone
        assert "DAQiFi/exp.csv" not in card.files
        assert "DAQiFi/exp.csv.mfst" in card.files  # not deleted
        assert [f.path for f in device.sd_card_files] == ["DAQiFi/exp.csv.mfst"]
        assert card.asked == ["exp.csv", "GET-stalled"]
        assert card.released.wait(5)
    finally:
        device.disconnect()
