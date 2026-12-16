"""Files in the numbered folders of a full SD directory (#287).

Once the SD directory has 64 entries, the firmware records into ``P001``,
``P002``, ... in it (firmware #689, v3.8.0). ``SD:LISt?`` prints such a file as
``DAQiFi/P001/log.csv``. Asked for ``log.csv``, the device finds nothing: the
reply is a bare end marker, and from v3.9.0 on a ``-256`` waits in the error
queue (firmware #914).

The card here answers by those rules, so a wrong name fails as on a board.
"""
import importlib.util
import io
import itertools
import os
import re

import pytest

from daqifi.device import NyquistDevice
from daqifi.exceptions import (
    DeviceNotConnectedError,
    FeatureNotSupportedError,
    SdCardFileNotFoundException,
    SdCardOperationException,
)
from daqifi.sdcard import (
    END_OF_FILE_MARKER,
    SdCardFileInfo,
    parse_sd_card_file_list,
    path_inside_sd_directory,
)

_spec = importlib.util.spec_from_file_location(
    "_sd_fakes_287",
    os.path.join(os.path.dirname(__file__), "portomatic-generated",
                 "test_sd_card_operations_impl.py"),
)
_fakes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_fakes)

NOT_FOUND = '-256,"File name not found"'
CARD = {
    "DAQiFi/old.csv": b"old",
    "DAQiFi/P001/log.csv": b"in P001",
    "DAQiFi/P002/new.csv": b"in P002",
}


class _Card(_fakes._ScriptedSerialStream):
    """A board with a card: ``files`` maps listed paths to their content."""

    def __init__(self, files, version="3.9.1", directory="DAQiFi"):
        super().__init__()
        self.files = dict(files)
        self.directory = directory
        self.strips = version not in ("3.7.0", "")  # firmware #747
        self.reports = version in ("3.9.0", "3.9.1")  # firmware #914
        self.errors = []
        self.asked = []

    def _find(self, operand):
        if self.strips and operand.startswith(self.directory + "/"):
            operand = operand[len(self.directory):].lstrip("/")
        wanted = f"{self.directory}/{operand}".lower()
        return next((p for p in self.files if p.lower() == wanted), None)

    def write(self, data):
        self.written.append(bytes(data))
        for line in bytes(data).decode("ascii").splitlines():
            self._answer(line)
        return len(data)

    def _answer(self, line):
        operand = re.search(r'"(.*)"', line)
        if "SYSTem:ERRor?" in line:
            reply = self.errors.pop(0) if self.errors else '0,"No error"'
            self.feed(reply.encode() + b"\r\n")
        elif "SD:LIST?" in line:
            rows = [f"{p} {len(b)}" for p, b in self.files.items()]
            self.feed("\r\n".join(rows + ["__END_OF_LIST__ OK", ""]).encode())
        elif "SD:GET" in line:
            self.asked.append(operand[1])
            path = self._find(operand[1])
            if path is None and self.reports:
                self.errors.append(NOT_FOUND)
            self.feed((self.files[path] if path else b"") + END_OF_FILE_MARKER)
        elif "SD:DELete" in line:
            self.asked.append(operand[1])
            path = self._find(operand[1])
            if path is None:
                self.errors.append('-200,"Execution error"')
            else:
                del self.files[path]


def _device(files=CARD, version="3.9.1", listed=True, known=True, **kw):
    transport = _fakes._ScriptedTransport()
    transport.stream = card = _Card(files, version, **kw)
    device = _fakes._UsbLikeStreamingDevice(name="sd-test", transport=transport)
    device.connect()
    device._metadata.firmware_version = version if known else ""
    device._SD_INTERFACE_SETTLE_DELAY_S = 0
    device._SD_DOWNLOAD_IDLE_TIMEOUT_S = 0.5
    if listed:
        device.get_sd_card_files()
    return device, card


def _download(device, name, **kw):
    out = io.BytesIO()
    result = device.download_sd_card_file(name, out, **kw)
    return out.getvalue(), result


# ---- the listing -----------------------------------------------------------


def test_the_listing_keeps_the_folder() -> None:
    device, _ = _device()
    assert [(f.file_name, f.path) for f in device.sd_card_files] == [
        ("old.csv", "DAQiFi/old.csv"),
        ("log.csv", "DAQiFi/P001/log.csv"),
        ("new.csv", "DAQiFi/P002/new.csv"),
    ]


@pytest.mark.parametrize("line, name, path, size", [
    ("DAQiFi/P001/a.csv 12", "a.csv", "DAQiFi/P001/a.csv", 12),
    ("DAQiFi/my log.csv 12", "my log.csv", "DAQiFi/my log.csv", 12),
    ("DAQiFi/a.csv\t12", "a.csv", "DAQiFi/a.csv", 12),
    ("a.csv", "a.csv", "a.csv", None),
    ("a.csv 12 x", "a.csv", "a.csv", None),
])
def test_a_listing_line(line, name, path, size) -> None:
    (entry,) = parse_sd_card_file_list([line])
    assert (entry.file_name, entry.path, entry.size) == (name, path, size)


def test_an_entry_made_without_a_path_has_its_name_as_path() -> None:
    assert SdCardFileInfo("a.csv", size=3).path == "a.csv"


# ---- download --------------------------------------------------------------


@pytest.mark.parametrize("version", ["3.7.0", "3.8.0", "3.9.1", ""])
def test_every_spelling_of_a_listed_file_downloads_it(version) -> None:
    device, _ = _device(version=version)
    for name, content in (
        ("DAQiFi/P001/log.csv", b"in P001"),  # as listed
        ("P001/log.csv", b"in P001"),
        ("log.csv", b"in P001"),
        ("LOG.CSV", b"in P001"),
        ("DAQiFi/old.csv", b"old"),
        ("old.csv", b"old"),
    ):
        got, result = _download(device, name)
        assert (name, got) == (name, content)
        assert result.file_name == name and result.size_verified


def test_a_path_works_without_a_listing() -> None:
    device, _ = _device(listed=False)
    got, result = _download(device, "P001/log.csv")
    assert got == b"in P001" and not result.size_verified


def test_a_card_with_only_numbered_folders() -> None:
    device, _ = _device({"DAQiFi/P001/log.csv": b"x1"}, version="3.8.0")
    assert _download(device, "log.csv")[0] == b"x1"
    assert _download(device, "P001/log.csv")[0] == b"x1"


def test_another_sd_directory() -> None:
    files = {"run 7/a.csv": b"top", "run 7/P001/b.csv": b"below"}
    device, _ = _device(files, directory="run 7")
    assert _download(device, "a.csv")[0] == b"top"
    assert _download(device, "b.csv")[0] == b"below"
    assert _download(device, device.sd_card_files[1].path)[0] == b"below"


def test_the_file_in_the_directory_itself_wins_over_a_numbered_folder() -> None:
    device, _ = _device({"DAQiFi/P001/log.csv": b"folder", "DAQiFi/log.csv": b"top"})
    assert _download(device, "log.csv")[0] == b"top"
    assert _download(device, "P001/log.csv")[0] == b"folder"


@pytest.mark.parametrize("call", ["download", "delete"])
def test_a_name_in_several_folders_is_not_guessed(call) -> None:
    files = {"DAQiFi/o.csv": b"o", "DAQiFi/P001/log.csv": b"1", "DAQiFi/P002/log.csv": b"2"}
    device, card = _device(files)
    with pytest.raises(ValueError, match="DAQiFi/P001/log.csv, DAQiFi/P002/log.csv"):
        if call == "download":
            _download(device, "log.csv")
        else:
            device.delete_sd_card_file("log.csv")
    assert card.asked == [] and card.files == files


@pytest.mark.parametrize("call", ["download", "delete"])
def test_a_user_folder_is_not_taken_for_the_sd_directory(call) -> None:
    files = {"DAQiFi/archive/log.csv": b"1", "DAQiFi/archive/P001/log.csv": b"2"}
    device, card = _device(files)
    with pytest.raises(ValueError, match="archive/log.csv, DAQiFi/archive/P001"):
        if call == "download":
            _download(device, "log.csv")
        else:
            device.delete_sd_card_file("log.csv")
    assert card.asked == [] and card.files == files


def test_a_nested_sd_directory() -> None:
    files = {"a/b/x.csv": b"x", "a/b/P001/y.csv": b"y"}
    device, _ = _device(files, directory="a/b")
    for name, body in (("x.csv", b"x"), ("y.csv", b"y"), ("a/b/P001/y.csv", b"y")):
        assert _download(device, name)[0] == body


# Firmware before v3.8.0 puts the SD directory in front of every name, so a
# wrong guess at that directory, or at the version, means another file.
ROOT_AND_SUB = {"DAQiFi/log.csv": b"ROOT", "DAQiFi/DAQiFi/log.csv": b"SUB"}
NESTED = {"a/b/x.csv": b"good", "a/b/b/x.csv": b"evil"}


@pytest.mark.parametrize("call", ["download", "delete"])
@pytest.mark.parametrize("files, kw, name", [
    (NESTED, {"version": "3.7.0", "directory": "a/b"}, "a/b/x.csv"),
    (NESTED, {"version": "3.7.0", "directory": "a/b"}, "b/x.csv"),
    (ROOT_AND_SUB, {"known": False}, "DAQiFi/DAQiFi/log.csv"),
    (ROOT_AND_SUB, {"version": "3.7.0"}, "DAQiFi/DAQiFi/log.csv"),
    (ROOT_AND_SUB, {"version": "3.7.0", "listed": False}, "DAQiFi/log.csv"),
    (ROOT_AND_SUB, {"version": "3.7.0"}, "DAQiFi/new.csv"),
    ({"/a/x.csv": b"1", "/x.csv": b"2"}, {"version": "3.7.0", "directory": ""}, "/a/x.csv"[1:]),
    ({"/a/x.csv": b"1", "/a/a/x.csv": b"2"}, {"version": "3.7.0", "directory": ""}, "a/a/x.csv"),
])
def test_an_uncertain_folder_is_refused(files, kw, name, call) -> None:
    device, card = _device(files, **kw)
    with pytest.raises(FeatureNotSupportedError, match="v3.8.0"):
        if call == "download":
            _download(device, name)
        else:
            device.delete_sd_card_file(name)
    assert card.asked == [] and card.files == files


@pytest.mark.parametrize("version", ["3.7.0", ""])
def test_the_listed_file_is_meant_whatever_its_case(version) -> None:
    files = {"DAQiFi/log.csv": b"ROOT", "DAQiFi/daqifi/log.csv": b"SUB"}
    device, card = _device(files, version=version)
    assert _download(device, "daqifi/LOG.CSV")[0] == b"ROOT"
    device.delete_sd_card_file("daqifi/LOG.CSV")
    assert list(card.files) == ["DAQiFi/daqifi/log.csv"]


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("version", ["3.7.0", "3.8.0"])
def test_a_listed_path_never_means_another_file(version, known) -> None:
    """Every card with up to 3 files called x.csv, in folders a and b up to 3
    deep, below each SD directory that can be."""
    device, _ = _device({}, version=version, known=known, listed=False)
    device._sd_listing_generation = device._connect_generation
    below = ["/".join(p) for n in range(4) for p in itertools.product("ab", repeat=n)]
    sent = refused = 0
    for directory in ("a", "a/b", "a/a", ""):
        places = [f"{directory}/{b}/x.csv" if b else f"{directory}/x.csv" for b in below]
        for count in (1, 2, 3):
            for paths in itertools.combinations(places, count):
                card = _Card(dict.fromkeys(paths, b""), version, directory)
                device._sd_card_files = [SdCardFileInfo("x.csv", path=p) for p in paths]
                for path in paths:
                    try:
                        operand, _ = device._resolve_sd_file(path)
                    except FeatureNotSupportedError:
                        refused += 1
                        continue
                    sent += 1
                    assert card._find(operand) == path, (directory, paths)
    assert sent and bool(refused) is not (known and version == "3.8.0")


@pytest.mark.parametrize("paths, inside", [
    (["DAQiFi/a.csv", "DAQiFi/P001/b.csv"], ["a.csv", "P001/b.csv"]),
    (["DAQiFi/a.csv", "daqifi/P001/b.csv"], ["a.csv", "P001/b.csv"]),
    (["DAQiFi/a.csv", "DAQiFi/daqifi/b.csv"], ["a.csv", None]),
    (["a/b/x.csv", "a/B/y.csv"], [None, None]),
    (["a/x.csv", "b/x.csv"], [None, None]),
    (["x.csv"], [None]),
])
def test_the_path_inside_the_sd_directory(paths, inside) -> None:
    files = [SdCardFileInfo("x.csv", path=p) for p in paths]
    assert [path_inside_sd_directory(p, files) for p in paths] == inside


def test_a_bare_name_still_works_without_a_certain_directory() -> None:
    files = {"a/b/x.csv": b"x", "a/b/y.csv": b"y"}
    device, card = _device(files, version="3.7.0", directory="a/b")
    assert _download(device, "x.csv")[0] == b"x"
    device.delete_sd_card_file("x.csv")
    assert list(card.files) == ["a/b/y.csv"]


def test_a_listing_that_finishes_after_a_reconnect_is_not_used() -> None:
    device, card = _device({"DAQiFi/P001/log.csv": b"first card"})
    read = device._read_sd_listing

    def _late(*args, **kw):
        files = read(*args, **kw)
        device._connect_generation += 1  # what connect() does on another thread
        device._sd_listing_generation = None
        card.files = {"DAQiFi/log.csv": b"second", "DAQiFi/P001/log.csv": b"archive"}
        return files

    for listing in (device.get_sd_card_files, device.request_sd_card_file_list):
        card.files = {"DAQiFi/P001/log.csv": b"first card"}
        device._read_sd_listing = _late
        listing()
        device._read_sd_listing = read
        assert _download(device, "log.csv")[0] == b"second"


@pytest.mark.parametrize("change", ["record", "format"])
def test_a_listing_from_before_a_recording_or_format_is_not_used(change) -> None:
    device, card = _device({"DAQiFi/P001/log.csv": b"old"})
    if change == "record":
        device.enable_sd_card_logging()
        device.disable_sd_card_logging()
    else:
        device.format_sd_card()
    card.files = {"DAQiFi/log.csv": b"new", "DAQiFi/P001/log.csv": b"old"}
    device.delete_sd_card_file("log.csv")
    assert card.files == {"DAQiFi/P001/log.csv": b"old"}


SECOND_CARD = {"DAQiFi/log.csv": b"new", "DAQiFi/P001/log.csv": b"archive"}


def test_a_listing_from_before_a_reconnect_is_not_used() -> None:
    device, card = _device()
    device.disconnect()
    device.connect()
    card.files = dict(SECOND_CARD)
    assert _download(device, "log.csv")[0] == b"new"
    device.delete_sd_card_file("log.csv")
    assert card.asked == ["log.csv", "log.csv"]
    assert list(card.files) == ["DAQiFi/P001/log.csv"]


@pytest.mark.parametrize("call", ["download", "delete"])
def test_a_reconnect_during_the_call_sends_nothing(call) -> None:
    device, card = _device({"DAQiFi/P001/log.csv": b"first card"})
    stop = device._stop_streaming_for_sd

    def _stop_then_reconnect(operation):
        stop(operation)
        device.disconnect()
        device.connect()
        card.files = dict(SECOND_CARD)

    device._stop_streaming_for_sd = _stop_then_reconnect
    with pytest.raises(DeviceNotConnectedError, match="reconnected"):
        if call == "download":
            _download(device, "log.csv")
        else:
            device.delete_sd_card_file("log.csv")
    assert card.asked == [] and card.files == SECOND_CARD


def test_paths_that_are_refused() -> None:
    device, card = _device()
    for bad in (
        "/P001/log.csv", "P001/../log.csv", "../log.csv", "./log.csv", "P001/",
        "P001\\log.csv", 'P001/lo"g.csv', 'P0"01/log.csv', "P001/log.csv\n",
        "P0;1/log.csv",
    ):
        with pytest.raises(ValueError):
            _download(device, bad)
        with pytest.raises(ValueError):
            device.delete_sd_card_file(bad)
    assert card.asked == []


# ---- a missing file is an error, an empty one is not -------------------------


def test_a_missing_file_is_an_error() -> None:
    device, card = _device()
    with pytest.raises(SdCardFileNotFoundException) as caught:
        _download(device, "gone.csv")
    assert caught.value.file_name == "gone.csv"
    assert caught.value.last_scpi_error == NOT_FOUND
    assert card.errors == []


def test_a_file_deleted_since_the_listing_is_an_error() -> None:
    sizes = (0, 1, 14, 15, 17, 100)  # the marker that comes instead has 15 bytes
    device, card = _device({f"DAQiFi/{n}.csv": b"a" * n for n in sizes})
    card.files.clear()
    for name in (f"{n}.csv" for n in sizes):
        with pytest.raises(SdCardFileNotFoundException):
            _download(device, name)


@pytest.mark.parametrize("listed", [True, False])
def test_an_empty_file_is_a_success(listed) -> None:
    device, _ = _device({"DAQiFi/P001/e.csv": b""}, listed=listed)
    got, result = _download(device, "P001/e.csv")
    assert got == b"" and result.file_size == 0 and result.size_verified is listed


def test_an_older_error_is_not_blamed_on_an_empty_file() -> None:
    device, card = _device({"DAQiFi/e.csv": b""})
    card.errors = [NOT_FOUND]
    assert _download(device, "e.csv")[1].file_size == 0


@pytest.mark.parametrize("version", ["3.8.0", ""])
def test_older_firmware_needs_the_listing_to_call_a_file_empty(version) -> None:
    device, _ = _device({"DAQiFi/e.csv": b""}, version=version)
    assert _download(device, "e.csv")[1].file_size == 0
    with pytest.raises(SdCardOperationException, match="look the same"):
        _download(device, "gone.csv")


def test_older_firmware_and_a_file_deleted_since_the_listing() -> None:
    device, card = _device({"DAQiFi/a.csv": b"a" * 100}, version="3.8.0")
    card.files.clear()
    with pytest.raises(SdCardOperationException, match="gives it 100 bytes"):
        _download(device, "a.csv")


def test_another_open_failure_is_named() -> None:
    device, card = _device()
    card._answer = lambda line, answer=card._answer: (
        answer(line), card.errors.__setitem__(slice(None), ['-250,"Mass storage error"'])
        if "SD:GET" in line else None)
    with pytest.raises(SdCardOperationException, match="-250") as caught:
        _download(device, "gone.csv")
    assert not isinstance(caught.value, SdCardFileNotFoundException)


@pytest.mark.parametrize("listed", [True, False])
def test_an_unanswered_error_query_is_not_a_success(listed) -> None:
    device, card = _device({"DAQiFi/gone.csv": b""}, listed=listed)
    card.files.clear()
    card._answer = lambda line, answer=card._answer: (
        None if "SYSTem:ERRor?" in line else answer(line))
    import daqifi.devices as devices
    old, devices._SD_EMPTY_DOWNLOAD_REPLY_TIMEOUT_MS = (
        devices._SD_EMPTY_DOWNLOAD_REPLY_TIMEOUT_MS, 50)
    try:
        with pytest.raises(SdCardOperationException, match="reason is unknown"):
            _download(device, "gone.csv")
    finally:
        devices._SD_EMPTY_DOWNLOAD_REPLY_TIMEOUT_MS = old


def test_a_file_with_the_marker_in_it_is_not_taken_for_empty() -> None:
    body = END_OF_FILE_MARKER + b" and more"
    device, _ = _device({"DAQiFi/m.csv": body})
    assert _download(device, "m.csv")[0] == body


def test_a_failed_download_leaves_no_temporary_file(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    device, _ = _device()
    with pytest.raises(SdCardFileNotFoundException):
        device.download_sd_card_file_to_temp("P009/gone.csv")
    assert list(tmp_path.iterdir()) == []


# ---- delete ------------------------------------------------------------------


@pytest.mark.parametrize("version, name", [
    ("3.8.0", "log.csv"), ("3.9.1", "DAQiFi/P001/log.csv"), ("3.9.1", "P001/log.csv"),
])
def test_delete_reaches_a_numbered_folder(version, name) -> None:
    device, card = _device(version=version)
    device.delete_sd_card_file(name)
    assert sorted(card.files) == ["DAQiFi/P002/new.csv", "DAQiFi/old.csv"]
    assert [f.path for f in device.sd_card_files] == list(card.files)


# ---- NyquistDevice -------------------------------------------------------------


def _nyquist(files=CARD, version="3.9.1"):
    device = NyquistDevice("COM41")
    card = _Card(files, version)
    card.is_open, card.out_waiting = True, 0
    card.reset_input_buffer = card.reset_output_buffer = lambda: None
    device._comm._serial = card
    device._device_info["firmware_version"] = version
    return device, card


def test_nyquist_device_gets_a_listed_file_from_a_numbered_folder() -> None:
    device, _ = _nyquist()
    assert device.sd_get_file("DAQiFi/P001/log.csv", timeout=1.0) == "in P001"


@pytest.mark.parametrize("get", ["sd_get_file", "sd_get_file_binary"])
def test_nyquist_device_tells_missing_from_empty(get) -> None:
    device, card = _nyquist({"DAQiFi/e.csv": b""})
    card.errors = [NOT_FOUND]  # an older one
    assert len(getattr(device, get)("e.csv", timeout=1.0)) == 0
    with pytest.raises(SdCardFileNotFoundException):
        getattr(device, get)("gone.csv", timeout=1.0)


def test_nyquist_device_on_older_firmware() -> None:
    device, _ = _nyquist({"DAQiFi/e.csv": b""}, version="3.8.0")
    with pytest.raises(SdCardOperationException, match="look the same"):
        device.sd_get_file("DAQiFi/e.csv", timeout=1.0)
    device._file_sizes = {"DAQiFi/e.csv": 0}
    assert device.sd_get_file("DAQiFi/e.csv", timeout=1.0) == ""


def test_nyquist_device_and_an_unanswered_error_query() -> None:
    device, card = _nyquist({"DAQiFi/e.csv": b""})
    device._file_sizes = {"e.csv": 0}
    device._comm.drain_errors = lambda: ['99999,"DRAIN_INCONCLUSIVE"']
    with pytest.raises(SdCardOperationException, match="reason is unknown"):
        device.sd_get_file_binary("e.csv", timeout=1.0)


def test_nyquist_device_leaves_older_errors_alone_when_data_came() -> None:
    device, card = _nyquist()
    card.errors = [NOT_FOUND]
    assert device.sd_get_file("old.csv", timeout=1.0) == "old"
    assert card.errors == [NOT_FOUND]
