"""The firmware version comes from SYSInfoPB?: the one in ``*IDN?`` is a fixed 01-02."""

from unittest.mock import MagicMock, patch

import pytest

from daqifi import DeviceFinder, NyquistDevice
from daqifi._internal.proto.DaqifiOutMessage_pb2 import DaqifiOutMessage

IDN = "DAQiFi,Nq1,1234567890123456,01-02"


def info_reply(**fields) -> bytes:
    payload = DaqifiOutMessage(**fields).SerializeToString()
    assert len(payload) < 128  # so its length is one byte
    return bytes([len(payload)]) + payload


def comm(idn=IDN, info=b""):
    port = MagicMock()
    port.open.return_value = port.is_open.return_value = True
    port.send_query.return_value = idn
    if isinstance(info, Exception):
        port.query_binary.side_effect = info
    else:
        port.query_binary.return_value = info
    return port


CASES = [
    (info_reply(device_pn="Nq1", device_fw_rev="3.10.0"), "3.10.0"),
    # Without an answer, the field of *IDN? is all there is.
    (b"", "01-02"),
    (b"\xff\xff\xff", "01-02"),
    (info_reply(device_pn="Nq1"), "01-02"),
    (RuntimeError("Serial port not open"), "01-02"),
]


@pytest.mark.parametrize("info, expected", CASES)
def test_a_connected_device(info, expected):
    device = NyquistDevice("/dev/ttyACM0")
    device._comm = comm(info=info)

    device._connect()

    assert device.firmware_version == expected


@pytest.mark.parametrize("info, expected", CASES)
def test_a_found_device(info, expected):
    port = comm(info=info)
    with patch("daqifi._internal.comm.SerialInterface", return_value=port):
        found = DeviceFinder._identify_device("/dev/ttyACM0")

    assert (found.model, found.firmware_version) == ("Nq1", expected)
    port.close.assert_called_once()


def test_only_a_daqifi_board_is_asked_for_its_version():
    port = comm(idn="ACME,X1,7,2.0")
    with patch("daqifi._internal.comm.SerialInterface", return_value=port):
        found = DeviceFinder._identify_device("/dev/ttyACM0")

    assert found.firmware_version == "2.0"
    port.query_binary.assert_not_called()
