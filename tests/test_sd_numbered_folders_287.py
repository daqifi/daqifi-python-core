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
import threading
from types import SimpleNamespace

import pytest

from daqifi._internal.comm import ScpiMessage
from daqifi._internal.proto.DaqifiOutMessage_pb2 import DaqifiOutMessage
from daqifi.devices import _may_change_sd_files
from daqifi.exceptions import (
    DeviceNotConnectedError,
    FeatureNotSupportedError,
    SdCardFileNotFoundException,
    SdCardOperationException,
)
from daqifi.sdcard import END_OF_FILE_MARKER, SdCardFileInfo, parse_sd_card_file_list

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
        self.runs(version)
        self.errors = []
        self.asked = []

    def runs(self, version):
        self.version = version
        self.strips = version != "3.7.0"  # firmware #747
        self.reports = version in ("3.9.0", "3.9.1")  # firmware #914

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
            rows = [f"{p} {len(b)}" for p, b in self.files.items()
                    if p.startswith(self.directory + "/")]
            self.feed("\r\n".join(rows + ["__END_OF_LIST__ OK", ""]).encode())
        elif "SYSInfoPB?" in line:
            body = DaqifiOutMessage(
                device_pn="Nq1", device_sn=1, device_fw_rev=self.version,
                digital_port_num=16, timestamp_freq=50_000_000,
            ).SerializeToString()
            self.feed(bytes([len(body)]) + body)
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


def _report_version(device, version):
    """The connection's reader handles a status message with this version."""
    done = threading.Event()

    def _handle(_):
        device._on_status_message_received(SimpleNamespace(device_fw_rev=version))
        done.set()

    consumer = device._consumer
    consumer.add_message_received(_handle)
    body = DaqifiOutMessage(device_fw_rev=version, device_sn=1).SerializeToString()
    device._transport.stream.feed(bytes([len(body)]) + body)
    assert done.wait(5)
    consumer.remove_message_received(_handle)


def _device(files=CARD, version="3.9.1", listed=True, known=True, **kw):
    transport = _fakes._ScriptedTransport()
    transport.stream = card = _Card(files, version, **kw)
    device = _fakes._UsbLikeStreamingDevice(name="sd-test", transport=transport)
    device.connect()
    if known:
        _report_version(device, version)
    device._SD_INTERFACE_SETTLE_DELAY_S = 0
    device._SD_DOWNLOAD_IDLE_TIMEOUT_S = 0.5
    # A listing is read until nothing has come for 3 s. This card answers at once.
    capture = device._execute_raw_text_capture
    device._execute_raw_text_capture = (
        lambda send_action, response_timeout_s: capture(send_action, 0.1)
    )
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


def _call(device, call, name):
    if call == "delete":
        return device.delete_sd_card_file(name)
    return _download(device, name)[0]


@pytest.mark.parametrize("version", ["3.8.0", "3.9.1"])
def test_a_listed_path_or_a_bare_name_downloads_the_file(version) -> None:
    device, _ = _device(version=version)
    for name, content in (
        ("DAQiFi/P001/log.csv", b"in P001"),
        ("log.csv", b"in P001"),
        ("LOG.CSV", b"in P001"),
        ("DAQiFi/old.csv", b"old"),
        ("old.csv", b"old"),
    ):
        got, result = _download(device, name)
        assert (name, got) == (name, content)
        assert result.file_name == name and result.size_verified


def test_only_the_exact_path_is_taken() -> None:
    device, card = _device()
    for name in ("P001/log.csv", "daqifi/P001/log.csv", "DAQiFi//P001/log.csv",
                 "DAQiFi/P001/LOG.CSV", "DAQiFi/gone.csv"):
        with pytest.raises(ValueError, match="exactly as it is listed"):
            _download(device, name)
    assert card.asked == [] and card.files == CARD


def test_a_path_needs_a_current_listing() -> None:
    device, card = _device(listed=False)
    with pytest.raises(ValueError, match="List the files first"):
        _download(device, "DAQiFi/P001/log.csv")
    assert card.asked == [] and card.files == CARD


@pytest.mark.parametrize("version, known, hint", [
    ("3.7.0", True, "Update the firmware"), ("3.9.1", False, "initialize"),
])
def test_a_folder_needs_firmware_known_to_take_it(version, known, hint) -> None:
    device, card = _device(version=version, known=known)
    for name in ("DAQiFi/P001/log.csv", "DAQiFi/old.csv"):
        with pytest.raises(FeatureNotSupportedError, match=hint):
            _download(device, name)
    assert card.asked == []
    assert _download(device, "old.csv")[0] == b"old"


def test_a_bare_name_on_older_firmware_is_sent_as_it_is() -> None:
    device, card = _device(version="3.7.0")
    with pytest.raises(SdCardOperationException):
        _download(device, "log.csv")  # only in P001
    assert card.asked == ["log.csv"]


def test_a_card_with_only_numbered_folders() -> None:
    device, card = _device({"DAQiFi/P001/log.csv": b"x1"}, version="3.8.0")
    assert _download(device, "log.csv")[0] == b"x1"
    assert _download(device, "DAQiFi/P001/log.csv")[0] == b"x1"
    # The listing doesn't show that P001 is not the SD directory.
    with pytest.raises(SdCardOperationException,
                       match="refused.*DAQiFi/P001/log.csv.*subfolder.*can't delete"):
        device.delete_sd_card_file("log.csv")
    assert list(card.files) == ["DAQiFi/P001/log.csv"]


@pytest.mark.parametrize("version", ["3.7.0", "3.8.0", "3.9.1"])
@pytest.mark.parametrize("directory", ["a/b", "DAQiFi/P001", "P001", "P001/P002"])
def test_files_directly_in_any_sd_directory_are_reached_by_bare_name(
    directory, version
) -> None:
    files = {f"{directory}/x.csv": b"direct", f"{directory}/P001/x.csv": b"archive",
             f"{directory}/P002/x.csv": b"archive 2", f"{directory}/y.csv": b"why"}
    device, card = _device(files, version=version, directory=directory)
    for name, content in (("x.csv", b"direct"), ("X.csv", b"direct"), ("y.csv", b"why")):
        got, result = _download(device, name)
        assert got == content and result.size_verified
    device.delete_sd_card_file("x.csv")
    device.delete_sd_card_file("y.csv")
    assert list(card.files) == [f"{directory}/P001/x.csv", f"{directory}/P002/x.csv"]
    assert "archive" not in repr(card.asked)


@pytest.mark.parametrize("version", ["3.7.0", "3.8.0", "3.9.1"])
@pytest.mark.parametrize("directory", ["a/b", "DAQiFi/P001"])
@pytest.mark.parametrize("more", [{}, {"y.csv": b"y"}, {"c/e.csv": b"other"}])
def test_an_empty_file_in_a_nested_sd_directory(version, more, directory) -> None:
    files = {f"{directory}/{name}": data for name, data in {"e.csv": b"", **more}.items()}
    device, _ = _device(files, version=version, directory=directory)
    for kw in ({}, {"expected_size": 0}):
        got, result = _download(device, "e.csv", **kw)
        assert got == b"" and result.file_size == 0


@pytest.mark.parametrize("version", ["3.7.0", "3.8.0", "3.9.1"])
def test_one_folder_left_below_the_sd_directory(version) -> None:
    """Its listing looks like that of a nested SD directory."""
    files = {"a/b/x.csv": b"one", "a/b/c/x.csv": b"two", "a/b/z.csv": b"z"}
    device, card = _device(files, version=version, directory="a")
    with pytest.raises(SdCardOperationException):
        _download(device, "x.csv")
    with pytest.raises(SdCardOperationException, match="listed as a/b/x.csv"):
        device.delete_sd_card_file("x.csv")
    device.get_sd_card_files()
    if version == "3.7.0":
        with pytest.raises(SdCardOperationException):
            _download(device, "z.csv")
    else:
        assert _download(device, "z.csv")[0] == b"z"
    assert card.files == files


def test_a_refused_delete_gets_no_hint_about_folders_without_a_reason() -> None:
    device, card = _device({"DAQiFi/x.csv": b"x"})
    card.files.clear()  # by another program
    with pytest.raises(SdCardOperationException) as caught:
        device.delete_sd_card_file("x.csv")
    assert "subfolder" not in str(caught.value)


def test_another_sd_directory() -> None:
    files = {"run 7/a.csv": b"top", "run 7/P001/b.csv": b"below"}
    device, _ = _device(files, directory="run 7")
    assert _download(device, "a.csv")[0] == b"top"
    assert _download(device, "b.csv")[0] == b"below"
    assert _download(device, device.sd_card_files[1].path)[0] == b"below"


def test_the_file_in_the_directory_itself_wins_over_a_numbered_folder() -> None:
    device, card = _device({"DAQiFi/P001/log.csv": b"folder", "DAQiFi/log.csv": b"top"})
    assert _download(device, "log.csv")[0] == b"top"
    assert _download(device, "DAQiFi/P001/log.csv")[0] == b"folder"
    device.delete_sd_card_file("log.csv")
    assert card.asked[-1] == "log.csv" and list(card.files) == ["DAQiFi/P001/log.csv"]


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


@pytest.mark.parametrize("name", ["log.csv", "LOG.csv"])
def test_delete_never_looks_a_bare_name_up_in_a_folder(name) -> None:
    device, card = _device()
    with pytest.raises(ValueError, match="DAQiFi/P001/log.csv.*can't delete files in"):
        device.delete_sd_card_file(name)
    assert card.asked == [] and card.files == CARD


def test_a_nested_sd_directory() -> None:
    files = {"a/b/x.csv": b"x", "a/b/b/x.csv": b"evil", "a/b/P001/y.csv": b"y"}
    device, card = _device(files, directory="a/b")
    assert _download(device, "y.csv")[0] == b"y"
    with pytest.raises(ValueError):
        _download(device, "b/x.csv")
    assert _download(device, "x.csv")[0] == b"x"
    for name in list(files):
        assert _download(device, name)[0] == files[name]
    with pytest.raises(ValueError, match="only listed in a subfolder"):
        device.delete_sd_card_file("y.csv")
    device.delete_sd_card_file("x.csv")
    assert list(card.files) == ["a/b/b/x.csv", "a/b/P001/y.csv"]


@pytest.mark.parametrize("version, known", [("3.7.0", True), ("3.9.1", False)])
def test_a_listing_does_not_stop_a_bare_name_in_a_nested_sd_directory(version, known) -> None:
    """Without a subfolder to look in, the name means one file, listed or not."""
    files = {"a/b/x.csv": b"direct", "a/b/c/x.csv": b"other file"}
    device, card = _device(files, version=version, known=known, directory="a/b",
                           listed=False)
    assert _download(device, "x.csv")[0] == b"direct"
    device.get_sd_card_files()
    assert _download(device, "x.csv")[0] == b"direct"
    device.delete_sd_card_file("x.csv")
    assert card.asked == ["x.csv"] * 3 and list(card.files) == ["a/b/c/x.csv"]


@pytest.mark.parametrize("version, known", [("3.7.0", True), ("3.9.1", False)])
def test_a_cut_download_in_a_nested_sd_directory_is_noticed(version, known) -> None:
    device, card = _device({"a/b/x.csv": b"x" * 100}, version=version, known=known,
                           directory="a/b")
    card.files["a/b/x.csv"] = b"x" * 50
    with pytest.raises(Exception, match="100"):
        _download(device, "x.csv")


def test_the_card_root_as_the_sd_directory() -> None:
    """Only firmware before v3.8.0 lets it be that."""
    files = {"/y.csv": b"top", "/f.csv": b"", "/a/e.csv": b""}
    device, card = _device(files, version="3.7.0", directory="")
    assert _download(device, "y.csv")[0] == b"top"
    assert _download(device, "f.csv")[0] == b""
    with pytest.raises(SdCardOperationException, match="look the same"):
        _download(device, "e.csv")


@pytest.mark.parametrize("version, known", [("3.7.0", True), ("3.9.1", False)])
def test_an_empty_file_in_a_folder_does_not_hide_a_missing_one(version, known) -> None:
    files = {"DAQiFi/o.csv": b"o", "DAQiFi/P001/e.csv": b""}
    device, card = _device(files, version=version, known=known)
    with pytest.raises(SdCardOperationException, match="look the same"):
        _download(device, "e.csv")


def test_a_given_size_of_0_does_not_hide_a_missing_file() -> None:
    device, card = _device({"DAQiFi/e.csv": b""}, version="3.8.0")
    assert _download(device, "e.csv", expected_size=0)[1].file_size == 0
    with pytest.raises(SdCardOperationException, match="look the same"):
        _download(device, "gone.csv", expected_size=0)


def test_the_last_error_is_this_downloads() -> None:
    device, card = _device({"DAQiFi/a.csv": b"a" * 10})
    card.files.clear()
    storage = '-250,"Mass storage error"'
    find = card._find
    card._find = lambda o: (card.errors.append(storage), setattr(card, "reports", False),
                            find(o))[-1]
    card.errors = [NOT_FOUND]  # an older one
    with pytest.raises(SdCardOperationException, match="-250") as caught:
        _download(device, "a.csv")
    assert not isinstance(caught.value, SdCardFileNotFoundException)


@pytest.mark.parametrize("version, known", [
    ("3.7.0", True), ("3.7.0", False), ("3.8.0", True), ("3.8.0", False),
])
def test_every_name_reaches_the_file_it_means_and_no_other(version, known) -> None:
    """Every card with up to 3 files called x.csv, in folders a and P001 up to 3
    deep, below each SD directory that can be, with and without another file;
    and every name for them."""
    device, _ = _device({}, version=version, known=known, listed=False)
    state = device._sd_listing_state = device._sd_state()
    below = ["/".join(p) for n in range(4)
             for p in itertools.product(("a", "P001"), repeat=n)]
    names = ["x.csv", "X.CSV"] + [f"{b}/x.csv" for b in below if b]
    paths_reached = set()
    # The card root: only firmware before v3.8.0 lets it be the SD directory.
    for directory in ("a", "a/a", "P001", "a/P001") + (("",) if version == "3.7.0" else ()):
        direct = f"{directory}/x.csv"
        places = [f"{directory}/{b}/x.csv" if b else direct for b in below]
        cards = (c for count in (1, 2, 3) for c in itertools.combinations(places, count))
        others = ((), (f"{directory}/y.csv",), (f"{directory}/P001/y.csv",))
        for paths, other in itertools.product(cards, others):
            card = _Card(dict.fromkeys(paths, b""), version, directory)
            listing = [SdCardFileInfo("x.csv", size=n, path=p)
                       for n, p in enumerate(paths, start=1)]
            device._sd_card_files = listing + [
                SdCardFileInfo("y.csv", size=9, path=p) for p in other
            ]
            for name in names + list(paths):
                where = (directory, paths, other, name)
                reached = size = None
                try:
                    operand, size = device._find_sd_file_to_download(name, state)
                    reached = card._find(operand)
                except (FeatureNotSupportedError, ValueError):
                    pass
                if reached:  # never with the size of another file
                    assert size == paths.index(reached) + 1, where
                if "/" in name:  # delete refuses these
                    assert reached in (None, name), where
                    paths_reached |= {reached} - {None}
                    continue
                try:
                    device._check_sd_file_to_delete(name, state)
                    deletes = card._find(name)
                except ValueError:
                    deletes = None
                assert deletes == (direct if direct in paths else None), where
                if direct in paths:
                    assert reached == direct, where
                elif known and version == "3.8.0" and len(paths) == 1:
                    assert reached == paths[0], where
                else:
                    assert reached is None, where
    assert bool(paths_reached) is (known and version == "3.8.0")


def test_a_listing_that_finishes_after_a_reconnect_is_not_used() -> None:
    device, card = _device({"DAQiFi/P001/log.csv": b"first card"})
    read = device._read_sd_listing

    def _late(*args, **kw):
        files = read(*args, **kw)
        device._connect_generation += 1  # what connect() does on another thread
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
    device, card = _device({"DAQiFi/o.csv": b"o", "DAQiFi/P001/log.csv": b"old"})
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
    device, card = _device({"DAQiFi/P001/log.csv": b"first card", "DAQiFi/a.csv": b"a"})
    stop = device._stop_streaming_for_sd

    def _stop_then_reconnect(operation):
        stop(operation)
        device.disconnect()
        device.connect()
        card.files = dict(SECOND_CARD)

    device._stop_streaming_for_sd = _stop_then_reconnect
    with pytest.raises(DeviceNotConnectedError, match="reconnected"):
        _call(device, call, "a.csv" if call == "delete" else "DAQiFi/P001/log.csv")
    assert card.asked == [] and card.files == SECOND_CARD


def test_initialize_brings_the_version() -> None:
    device, card = _device(known=False, listed=False)
    assert device._current_firmware_version() == ""
    device.initialize()
    assert device._current_firmware_version() == "3.9.1"
    device.get_sd_card_files()
    assert _download(device, "DAQiFi/P001/log.csv")[0] == b"in P001"


TWO_LOGS = {"DAQiFi/log.csv": b"ROOT", "DAQiFi/DAQiFi/log.csv": b"SUB"}


@pytest.mark.parametrize("first, second", [("3.9.1", "3.7.0"), ("3.7.0", "3.9.1")])
def test_another_device_on_the_same_object(first, second) -> None:
    device, card = _device(TWO_LOGS, version=first)
    device.disconnect()
    card.runs(second)
    device.connect()
    for listed in (False, True):
        if listed:
            device.get_sd_card_files()
        for name in TWO_LOGS:
            with pytest.raises(FeatureNotSupportedError, match="initialize"):
                _download(device, name)
    _report_version(device, second)
    for name, content in TWO_LOGS.items():
        if second == "3.7.0":
            with pytest.raises(FeatureNotSupportedError, match="Update the firmware"):
                _download(device, name)
        else:
            assert _download(device, name)[0] == content
    assert card.asked == ([] if second == "3.7.0" else list(TWO_LOGS))


@pytest.mark.parametrize("known", [True, False])
def test_a_status_message_handled_after_a_reconnect_is_discarded(known) -> None:
    """The old connection's reader is still busy with it when the next device is
    connected, longer than closing the old connection waits."""
    device, card = _device(TWO_LOGS)
    reading, go_on = threading.Event(), threading.Event()

    def _slow(_):
        reading.set()
        go_on.wait(30)
        device._on_status_message_received(SimpleNamespace(device_fw_rev="3.9.1"))

    device._consumer.add_message_received(_slow)
    old_reader = device._consumer._thread
    body = DaqifiOutMessage(device_sn=1).SerializeToString()
    card.feed(bytes([len(body)]) + body)
    assert reading.wait(5)
    device.disconnect()
    card.runs("3.7.0")
    device.connect()
    if known:
        _report_version(device, "3.7.0")
    device.get_sd_card_files()
    assert old_reader.is_alive()
    go_on.set()
    old_reader.join(5)
    assert not old_reader.is_alive()
    assert device.metadata.firmware_version == "3.9.1"  # it was handled
    assert device._current_firmware_version() == ("3.7.0" if known else "")
    for name in TWO_LOGS:
        with pytest.raises(FeatureNotSupportedError):
            _download(device, name)
    assert card.asked == []


def test_a_lookup_during_a_reconnect_does_not_hold_after_it() -> None:
    """The old version still counts until the new connection is there."""
    device, card = _device()
    discard = device._discard_consumer
    seen = []

    def _look(consumer):
        seen.append((device._current_firmware_version(), device._sd_state()))
        discard(consumer)

    device._discard_consumer = _look
    device.connect()  # without a disconnect()
    ((version, state),) = seen
    assert version == "3.9.1" and device._sd_state() != state
    assert device._current_firmware_version() == ""


def test_a_missing_file_is_not_called_empty_after_a_reconnect() -> None:
    device, card = _device(listed=False)
    capture = device._execute_raw_capture

    def _capture_then_reconnect(*args, **kw):
        got = capture(*args, **kw)
        device.disconnect()
        device.connect()
        card.errors = []  # the new device's
        return got

    device._execute_raw_capture = _capture_then_reconnect
    with pytest.raises(DeviceNotConnectedError, match="reconnected"):
        _download(device, "gone.csv")


# ---- commands that change the card or its directory ----------------------------


@pytest.mark.parametrize("line", [
    'SYSTem:STORage:SD:DIRectory "OTHER"',
    'SYST:STOR:SD:DIR "OTHER"',
    'syst:stor:sd:dir "OTHER"',
    ":SYST:STOR:SD:DIR 'OTHER'",
    'SYST:STOR:SD:DIR\t"OTHER"',
    '*IDN?;:SYST:STOR:SD:DIR "OTHER"',
    'SYST:STOR:SD:MAXSize 0;DIR "OTHER"',
    'SYST:STOR:SD:MAXSize 0 ; dir "OTHER"',
    'SYST:STOR:SD:GET "a;b";DIR "OTHER"',
    'SYST:STOR:SD:LISt? "OTHER"',
    "SYSTem:STORage:SD:LIST? OTHER",
    "SYST:STOR:SD:LIS? OTHER",
    "SYSTem:STORage:SD:FORmat", "syst:stor:sd:for",
    'SYST:STOR:SD:DELete "log.csv"', 'SYST:STOR:SD:DEL "log.csv"',
    'SYST:STOR:SD:FILE "log.csv",1',
    "SYST:STOR:SD:BENCHmark 1000", "SYST:STOR:SD:BENCH 1000",
    "SYST:STR:START 100", "SYSTem:STReam:START", "SYST:STR:FOR 1;START 100",
    "SYSTem:StartStreamData 100", "SYST:S 100",
    "SYST:REboot", "SYST:RE", "*RST",
])
def test_a_command_that_may_change_the_card_outdates_the_listing(line) -> None:
    assert _may_change_sd_files((line + "\r\n").encode())


@pytest.mark.parametrize("line", [
    "*IDN?", "SYSTem:ERRor?", "*CLS", "SYSTem:ECHO -1", "SYSTem:POWer:STATe 1",
    "SYSTem:STReam:STOP", "SYSTem:STReam:FORmat 0", "SYST:STR:FOR 2",
    "SYSTem:STReam:INTerface 0", "SYSTem:STORage:SD:ENAble 1",
    "SYSTem:STORage:SD:LIST?", 'SYSTem:STORage:SD:GET "DIR/FILE"',
    "SYSTem:STORage:SD:GET 'START;DIR'", "SYSTem:STORage:SD:DIRectory?",
    "SYSTem:STORage:SD:FORmat?", "SYSTem:STORage:SD:SPACe?",
    "SYSTem:COMMunicate:LAN:ENAbled 1", "ENAble:VOLTage:DC 1",
])
def test_other_commands_leave_the_listing_alone(line) -> None:
    assert not _may_change_sd_files((line + "\r\n").encode())


@pytest.mark.parametrize("call", ["download", "delete"])
def test_another_sd_directory_set_by_a_raw_command(call) -> None:
    files = {"DAQiFi/log.csv": b"old", "OTHER/log.csv": b"new",
             "OTHER/DAQiFi/log.csv": b"sub"}
    device, card = _device(files)
    device.send(ScpiMessage('SYST:STOR:SD:DIR "OTHER"'))
    card.directory = "OTHER"
    with pytest.raises(ValueError, match="List the files first|bare name"):
        _call(device, call, "DAQiFi/log.csv")
    _call(device, call, "log.csv")
    assert card.asked == ["log.csv"]
    if call == "delete":
        assert sorted(card.files) == ["DAQiFi/log.csv", "OTHER/DAQiFi/log.csv"]


@pytest.mark.parametrize("call", ["download", "delete"])
def test_a_raw_command_during_the_call_sends_nothing(call) -> None:
    device, card = _device()
    stop = device._stop_streaming_for_sd

    def _stop_then_change(operation):
        stop(operation)
        device.send(ScpiMessage('SYST:STOR:SD:DIR "OTHER"'))

    device._stop_streaming_for_sd = _stop_then_change
    with pytest.raises(RuntimeError, match="List the files again"):
        _call(device, call, "old.csv" if call == "delete" else "DAQiFi/P001/log.csv")
    assert card.asked == [] and card.files == CARD


def test_the_librarys_own_sd_calls_keep_the_listing() -> None:
    device, card = _device()
    for path in ("DAQiFi/P001/log.csv", "DAQiFi/P002/new.csv"):
        assert _download(device, path)[1].size_verified
    device.delete_sd_card_file("old.csv")  # lists again
    assert _download(device, "DAQiFi/P001/log.csv")[1].size_verified
    device.request_sd_card_file_list()
    assert _download(device, "DAQiFi/P001/log.csv")[1].size_verified


def test_paths_that_are_refused() -> None:
    device, card = _device()
    for bad in (
        "/P001/log.csv", "P001/../log.csv", "../log.csv", "./log.csv", "P001/",
        "P001\\log.csv", 'P001/lo"g.csv', 'P0"01/log.csv', "P001/log.csv\n",
        "P0;1/log.csv",
    ):
        for call in ("download", "delete"):
            with pytest.raises(ValueError, match="^file_name "):
                _call(device, call, bad)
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
    device, _ = _device({"DAQiFi/e.csv": b""}, listed=listed)
    got, result = _download(device, "e.csv")
    assert got == b"" and result.file_size == 0 and result.size_verified is listed


def test_an_older_error_is_not_blamed_on_an_empty_file() -> None:
    device, card = _device({"DAQiFi/e.csv": b""})
    card.errors = [NOT_FOUND]
    assert _download(device, "e.csv")[1].file_size == 0


@pytest.mark.parametrize("version, known", [("3.8.0", True), ("3.8.0", False)])
def test_older_firmware_needs_the_listing_to_call_a_file_empty(version, known) -> None:
    device, _ = _device({"DAQiFi/e.csv": b""}, version=version, known=known)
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
        device.download_sd_card_file_to_temp("gone.csv")
    assert list(tmp_path.iterdir()) == []
    device.download_sd_card_file_to_temp("DAQiFi/P001/log.csv")
    (file,) = tmp_path.iterdir()
    assert file.read_bytes() == b"in P001"


# ---- delete ------------------------------------------------------------------


@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("version, known", [
    ("3.7.0", True), ("3.8.0", True), ("3.9.1", True), ("3.9.1", False),
])
def test_delete_refuses_every_name_with_a_folder(version, known, listed) -> None:
    device, card = _device(version=version, known=known, listed=listed)
    for name in (*CARD, "P001/log.csv", "DAQiFi/gone.csv", "old.csv/", "/old.csv"):
        with pytest.raises(ValueError, match="can't delete files in subfolders"):
            device.delete_sd_card_file(name)
    assert card.asked == [] and card.files == CARD
    device.delete_sd_card_file("old.csv")
    assert list(card.files) == ["DAQiFi/P001/log.csv", "DAQiFi/P002/new.csv"]
