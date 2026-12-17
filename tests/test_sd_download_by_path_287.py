"""Downloading a file by the path the SD listing gives it (#287).

Once the SD directory has 64 entries, the firmware records into ``P001``,
``P002``, ... in it (firmware #689, v3.8.0), and lists such a file as
``DAQiFi/P001/log.csv``. The card here answers by the firmware's rules, so a
wrong name fails as on a board.
"""
import importlib.util
import io
import os
import re
import threading
from types import SimpleNamespace

import pytest

from daqifi._internal.proto.DaqifiOutMessage_pb2 import DaqifiOutMessage
from daqifi.exceptions import DeviceNotConnectedError, SdCardListIncompleteException
from daqifi.sdcard import END_OF_FILE_MARKER, SdCardFileInfo, parse_sd_card_file_list

_spec = importlib.util.spec_from_file_location(
    "_sd_fakes_287",
    os.path.join(os.path.dirname(__file__), "portomatic-generated",
                 "test_sd_card_operations_impl.py"),
)
_fakes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_fakes)

NOT_FOUND = '-256,"File name not found"'
LOG = "DAQiFi/P001/log.csv"
CARD = {"DAQiFi/old.csv": b"old", LOG: b"in P001", "DAQiFi/P002/log.csv": b"in P002"}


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


def _refused(device, card, name, why):
    before = len(card.written)
    with pytest.raises(ValueError, match=why):
        _download(device, name)
    assert len(card.written) == before  # nothing was sent


# ---- the listing -----------------------------------------------------------


@pytest.mark.parametrize("line, name, size, path, path_size", [
    ("DAQiFi/P001/a.csv 12", "a.csv", 12, "DAQiFi/P001/a.csv", 12),
    ("DAQiFi/a.csv\t12", "a.csv", 12, "DAQiFi/a.csv", 12),
    ("a.csv", "a.csv", None, "a.csv", None),
    # file_name and size are read as before, also where that cuts a name short.
    ("DAQiFi/my log.csv 12", "my", None, "DAQiFi/my log.csv", 12),
    ("DAQiFi/my 7 12", "my", None, "DAQiFi/my 7", 12),
])
def test_a_listed_file_has_its_path(line, name, size, path, path_size) -> None:
    (entry,) = parse_sd_card_file_list([line])
    assert (entry.file_name, entry.size) == (name, size)
    assert (entry.path, entry.path_size) == (path, path_size)


def test_an_entry_made_without_a_path_has_its_name_as_path() -> None:
    assert SdCardFileInfo("a.csv", size=3).path == "a.csv"


# ---- download by path ------------------------------------------------------


@pytest.mark.parametrize("version", ["3.8.0", "3.9.1"])
def test_every_listed_file_is_downloaded_by_its_path(version) -> None:
    files = {**CARD, "DAQiFi/my log.csv": b"with a space", "DAQiFi/P001/empty.csv": b""}
    device, card = _device(files, version=version)
    for entry in device.sd_card_files:
        got, result = _download(device, entry.path)
        assert got == files[entry.path] and result.file_name == entry.path
        assert result.size_verified
    assert card.asked == list(files)


def test_a_listed_file_is_downloaded_to_a_temporary_file() -> None:
    device, _ = _device()
    result = device.download_sd_card_file_to_temp(LOG)
    try:
        assert result.file_path.endswith(".csv")
        with open(result.file_path, "rb") as f:
            assert f.read() == CARD[LOG]
    finally:
        os.unlink(result.file_path)


@pytest.mark.parametrize("call", ["get", "request", "delete"])
def test_every_listing_gives_paths(call) -> None:
    device, _ = _device(listed=False)
    if call == "get":
        device.get_sd_card_files()
    elif call == "request":
        device.request_sd_card_file_list()
    else:
        device.delete_sd_card_file("old.csv")
    assert _download(device, LOG)[0] == CARD[LOG]


@pytest.mark.parametrize("name", [
    "P001/log.csv", "daqifi/P001/log.csv", "DAQiFi//P001/log.csv",
    "DAQiFi/P001/LOG.CSV", "DAQiFi/P001/log.csv/", "DAQiFi/gone.csv", "/log.csv",
])
def test_a_path_that_is_not_listed_exactly_is_refused(name) -> None:
    device, card = _device()
    _refused(device, card, name, "not in the last SD listing")


@pytest.mark.parametrize("name", [
    "../log.csv", "DAQiFi/../log.csv", "DAQiFi/a;b.csv", 'DAQiFi/a"b.csv',
    "DAQiFi/a\nb.csv", "DAQiFi\\log.csv", "/", " DAQiFi/a.csv",
])
def test_what_no_name_may_have_is_refused_in_a_path_too(name) -> None:
    device, card = _device()
    device._sd_card_files = [SdCardFileInfo("x", path=name)]
    _refused(device, card, name, "must not|invalid characters")


def test_a_path_without_a_listing_is_refused() -> None:
    device, card = _device(listed=False)
    _refused(device, card, LOG, "List the files first")


@pytest.mark.parametrize("version, known, why", [
    ("3.7.0", True, "reports 3.7.0. Update the firmware"),
    ("3.7.0", False, "has not reported its version"),
    ("3.9.1", False, "has not reported its version"),
])
def test_a_path_needs_firmware_known_to_take_it(version, known, why) -> None:
    device, card = _device(version=version, known=known)
    _refused(device, card, LOG, why)


# ---- another connection ----------------------------------------------------


def test_neither_listing_nor_version_outlive_the_connection() -> None:
    device, card = _device()
    device.disconnect()
    device.connect()
    _refused(device, card, LOG, "List the files first")
    device.get_sd_card_files()
    _refused(device, card, LOG, "has not reported its version")
    _report_version(device, "3.9.1")
    assert _download(device, LOG)[0] == CARD[LOG]


def test_a_listing_that_ends_after_a_reconnect_is_not_used() -> None:
    device, card = _device(listed=False)
    read = device._read_sd_listing

    def _late(*args, **kw):
        files = read(*args, **kw)
        device._connect_generation += 1  # what connect() does on another thread
        return files

    for listing in (device.get_sd_card_files, device.request_sd_card_file_list,
                    lambda: device.delete_sd_card_file("old.csv")):
        device._read_sd_listing = _late
        listing()
        device._read_sd_listing = read
        _refused(device, card, LOG, "List the files first")


def test_a_reconnect_during_the_call_sends_nothing() -> None:
    device, card = _device()
    stop = device._stop_streaming_for_sd

    def _stop_then_reconnect(operation):
        stop(operation)
        device.disconnect()
        device.connect()

    device._stop_streaming_for_sd = _stop_then_reconnect
    with pytest.raises(DeviceNotConnectedError, match="reconnected"):
        _download(device, LOG)
    assert card.asked == []


@pytest.mark.parametrize("known", [True, False])
def test_a_late_status_message_from_the_old_connection_does_not_count(known) -> None:
    """The old connection's reader is still busy with it when the next device is
    connected, longer than closing the old connection waits."""
    device, card = _device()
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
    _refused(device, card, LOG, "reports 3.7.0" if known else "has not reported")


def test_the_old_version_is_dropped_when_the_new_connection_is_there() -> None:
    """Until then the old reader can still report it."""
    device, _ = _device()
    discard = device._discard_consumer
    seen = []

    def _look(consumer):
        seen.append(device._reported_firmware_version)
        discard(consumer)

    device._discard_consumer = _look
    device.connect()  # without a disconnect()
    assert seen == ["3.9.1"] and device._reported_firmware_version == ""


# ---- nothing received ------------------------------------------------------


@pytest.mark.parametrize("path", [LOG, "DAQiFi/P001/my log.csv"])
@pytest.mark.parametrize("size", [1, 5, 14, 15, 16, 400])
@pytest.mark.parametrize("kw", [{}, {"expected_size": 0}])
def test_nothing_received_for_a_file_listed_with_content_raises(size, kw, path) -> None:
    device, card = _device({path: b"x" * size})
    card.files.clear()  # by another program
    with pytest.raises((IOError, TimeoutError)):
        _download(device, path, **kw)
    assert card.asked == [path]


def test_an_end_marker_inside_a_file_with_a_space_does_not_end_it() -> None:
    path, content = "DAQiFi/P001/my log.bin", b"first\n__END_OF_FILE__\nlast\n"
    device, card = _device({path: content})
    feed = card.feed
    whole = content + END_OF_FILE_MARKER
    late = threading.Timer(0.6, lambda: feed(whole[21:]))  # after the settle time
    card.feed = lambda data: (feed(data[:21]), late.start()) if data == whole else feed(data)
    device._SD_DOWNLOAD_IDLE_TIMEOUT_S = 5
    got, result = _download(device, path)
    assert got == content and result.size_verified


def test_a_recording_drops_the_size_of_a_path_too() -> None:
    device, card = _device()
    device.enable_sd_card_logging()
    device.disable_sd_card_logging()
    card.files[LOG] += b", and more since"
    got, result = _download(device, LOG)
    assert got == card.files[LOG] and not result.size_verified


# ---- characters outside ASCII ----------------------------------------------


@pytest.mark.parametrize("call", ["get", "request", "delete"])
@pytest.mark.parametrize("first", [0, 1])
@pytest.mark.parametrize("altered", [b"caf\x82.csv 3", b"caf\xc3\xa9.csv 3", b"caf\x82.csv 33"])
def test_a_name_with_dropped_characters_is_not_taken_for_another(altered, first, call) -> None:
    """The listing is read as ASCII. Two names can then look the same."""
    device, card = _device({"DAQiFi/P001/caf.csv": b"two", "DAQiFi/o.csv": b"o"}, listed=False)
    lines = [b"DAQiFi/P001/caf.csv 3", b"DAQiFi/P001/" + altered]
    lines = b"\r\n".join([*(lines if first else lines[::-1]), b"__END_OF_LIST__ OK", b""])
    feed = card.feed
    card.feed = lambda data: feed(lines if b"__END_OF_LIST__" in data else data)
    if call == "get":
        device.get_sd_card_files()
    elif call == "request":
        device.request_sd_card_file_list()
    else:
        device.delete_sd_card_file("o.csv")
    card.asked.clear()
    paths = [f.path for f in device.sd_card_files]
    paths.remove("DAQiFi/P001/caf.csv")
    (other,) = paths
    _refused(device, card, other, "characters that can't be read")
    assert _download(device, "DAQiFi/P001/caf.csv")[0] == b"two"
    assert card.asked == ["DAQiFi/P001/caf.csv"]


@pytest.mark.parametrize("call", ["get", "request"])
@pytest.mark.parametrize("before", [b"", b"DAQIFI> "])
@pytest.mark.parametrize("directory", [" Logs", "   Logs"])
def test_an_sd_directory_with_a_leading_space(directory, before, call) -> None:
    """Without the space, the path of the first file is that of the second."""
    files = {f"{directory}/a.csv": b"one", f"{directory}/Logs/a.csv": b"two"}
    device, card = _device(files, directory=directory, listed=False)
    feed = card.feed
    card.feed = lambda data: feed(before + data if b"__END_OF_LIST__" in data else data)
    if call == "get":
        device.get_sd_card_files()
    else:
        device.request_sd_card_file_list()
    assert [(f.file_name, f.path) for f in device.sd_card_files] == [
        ("a.csv", path) for path in files]
    for path in files:
        _refused(device, card, path, "leading or trailing whitespace")
    _refused(device, card, "Logs/a.csv", "not in the last SD listing")
    assert _download(device, "a.csv")[0] == b"one"


@pytest.mark.parametrize("call", ["get", "request"])
@pytest.mark.parametrize("name", [LOG, "DAQiFi/P001/my log.csv"])
def test_a_prompt_in_front_of_a_path_is_not_part_of_it(name, call) -> None:
    device, card = _device({name: b"x"}, listed=False)
    feed = card.feed
    card.feed = lambda data: feed(
        b"DAQIFI> " + data if b"__END_OF_LIST__" in data else data)
    if call == "get":
        device.get_sd_card_files()
    else:
        device.request_sd_card_file_list()
    assert [f.path for f in device.sd_card_files] == [name]
    assert _download(device, name)[0] == b"x"


def test_a_listing_that_failed_leaves_nothing_behind() -> None:
    device, card = _device({"DAQiFi/P001/caf.csv": b"two"}, listed=False)
    feed = card.feed
    card.feed = lambda data: feed(
        b"DAQiFi/P001/caf\x82.csv 3\r\n__END_OF_LIST__ INCOMPLETE\r\n"
        if b"__END_OF_LIST__" in data else data)
    with pytest.raises(SdCardListIncompleteException):
        device.get_sd_card_files()
    card.feed = feed
    device.get_sd_card_files()
    assert _download(device, "DAQiFi/P001/caf.csv")[0] == b"two"


def test_dropped_characters_change_nothing_but_the_path() -> None:
    device, card = _device({}, listed=False)
    feed = card.feed
    card.feed = lambda data: feed(
        b"\xff\xfe\r\n\x82DAQiFi/caf\x82.csv 3\r\n\x82__END_OF_LIST__ OK\r\n"
        if b"__END_OF_LIST__" in data else data)
    (entry,) = device.get_sd_card_files()
    assert (entry.file_name, entry.size) == ("caf.csv", 3)
    assert entry.path == "\ufffdDAQiFi/caf\ufffd.csv"


def test_the_size_is_the_one_listed_for_this_path() -> None:
    files = {"DAQiFi/log.csv": b"longer than that", LOG: b"", "DAQiFi/P002/log.csv": b"2"}
    device, _ = _device(files)
    for name, content in files.items():
        got, result = _download(device, name)
        assert got == content and result.size_verified


# ---- bare names: as before this change -------------------------------------


SETUP = [b"SYSTem:STReam:STOP", b"SYSTem:COMMunicate:LAN:ENAbled 0",
         b"SYSTem:STORage:SD:ENAble 1"]
RESTORE = [b"SYSTem:STORage:SD:ENAble 0", b"SYSTem:COMMunicate:LAN:ENAbled 1"]


@pytest.mark.parametrize("version", ["3.7.0", "3.8.0", "3.9.1"])
@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("name", ["log.csv", "old.csv", "LONGFI~1.CSV"])
def test_a_bare_name_is_sent_as_before(name, listed, version) -> None:
    """Also one that is only listed in a folder, or that is the short name of
    another file: what it means is up to the device."""
    files = {**CARD, "DAQiFi/P001/LONGFI~1.CSV": b"other"}
    device, card = _device(files, version=version, listed=listed)
    card.written.clear()
    try:
        assert _download(device, name)[0] == (b"old" if name == "old.csv" else b"")
    except OSError:  # nothing came, but a listed file of this name has content
        assert name != "old.csv" and listed
    assert b"".join(card.written).split(b"\r\n")[:-1] == [
        *SETUP, b'SYSTem:STORage:SD:GET "%s"' % name.encode(), *RESTORE]
    assert card.asked == [name]


@pytest.mark.parametrize("name", ["log.csv", "old.csv", "LONGFI~1.CSV"])
def test_a_bare_name_is_deleted_as_before(name) -> None:
    files = {**CARD, "DAQiFi/P001/LONGFI~1.CSV": b"other"}
    device, card = _device(files)
    card.written.clear()
    try:
        device.delete_sd_card_file(name)
    except Exception as e:
        assert name != "old.csv" and "refused to delete" in str(e)
    sent = b"".join(card.written).split(b"\r\n")[:-1]
    assert sent[sent.index(SETUP[1]):] == [
        *SETUP[1:], b'SYSTem:STORage:SD:DELete "%s"' % name.encode(),
        b"SYSTem:ERRor?", b"SYSTem:STORage:SD:LIST?", b"SYSTem:ERRor?", *RESTORE]
    assert set(files) - set(card.files) == ({"DAQiFi/old.csv"} if name == "old.csv" else set())


def test_delete_still_refuses_every_path() -> None:
    device, card = _device()
    with pytest.raises(ValueError, match="invalid characters"):
        device.delete_sd_card_file(LOG)
    assert card.asked == [] and card.files == CARD
