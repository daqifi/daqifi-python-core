"""#335: the CRLF after the SYSInfoPB? status reply cost the first sample.

The firmware ends a binary reply with CRLF, so the status reply connect()
reads leaves ``0d 0a`` in the stream consumer's buffer. The protobuf parser
held it as a plausible partial frame (length 13, tag ``0x0a``) until START's
first frame arrived. Then the 13-byte reading failed to decode, the parser
stepped one byte, and ``0a`` plus the first 10 bytes of the real frame could
decode as a message with timestamp 0, which the protocol handler drops. The
real first frame was gone.

The two frames below are the first two of a stream recorded from a board
(1 kHz, 16 channels, all values 0) in which the first sample was lost: with
the CRLF in front, these exact bytes reproduce the loss.
"""
from __future__ import annotations

import ast
import random
from pathlib import Path

import pytest
from google.protobuf.descriptor import FieldDescriptor as FD

from daqifi._internal.proto.DaqifiOutMessage_pb2 import DaqifiOutMessage
from daqifi.communication import ProtobufMessageParser
from daqifi.protocol import ProtobufMessageType, ProtobufProtocolHandler

FIRST = bytes.fromhex("1808c0efc8ac0a121000000000000000000000000000000000")
SECOND = bytes.fromhex("1808d0b7cbac0a121000000000000000000000000000000000")
CRLF = b"\r\n"


def _ts(frame: bytes) -> int:
    return DaqifiOutMessage.FromString(frame[1:]).msg_time_stamp


def _frame(message: DaqifiOutMessage) -> bytes:
    body = message.SerializeToString()
    assert len(body) < 0x80
    return bytes([len(body)]) + body


def _frame_with_body_length(n: int) -> bytes:
    """A real frame whose body is ``n`` bytes and begins with tag 0x08."""
    k = n - 4                       # 08 01 | 12 <k> | k zero values
    frame = _frame(DaqifiOutMessage(msg_time_stamp=1, analog_in_data=[0] * k))
    assert frame[0] == n and frame[1] == 0x08
    return frame


def _parser(quiet: bool) -> ProtobufMessageParser:
    parser = ProtobufMessageParser(
        message_factory=DaqifiOutMessage.FromString, line_end_is_noise=True
    )
    if quiet:
        # The state connect() leaves: echo disabled and its echo drained.
        parser.expect_console_echo(b"SYSTem:ECHO -1\r\n")
        parser.parse_messages(b"SYSTem:ECHO -1\r\n")
        assert parser._console_is_quiet()
    return parser


def _feed(parser: ProtobufMessageParser, *reads: bytes):
    """Feed reads the way StreamMessageConsumer does: unconsumed bytes stay
    buffered in front of the next read. Returns (messages, leftover)."""
    buf, out = b"", []
    for chunk in reads:
        buf += chunk
        msgs, consumed = parser.parse_messages(buf)
        out.extend(getattr(m, "data", m) for m in msgs)
        buf = buf[consumed:]
    return out, buf


def _stream_ts(messages) -> list:
    return [m.msg_time_stamp for m in messages
            if ProtobufProtocolHandler.detect_message_type(m)
            is ProtobufMessageType.STREAM]


def test_the_recorded_frames_are_what_this_file_says() -> None:
    # Control: both decode on their own, and the CRLF-plus-first-frame
    # bytes really do decode into a timestamp-0 message from offset 1,
    # which is the loss the rest of this file is about.
    assert _stream_ts(_feed(_parser(False), FIRST + SECOND)[0]) == [
        _ts(FIRST), _ts(SECOND)]
    bogus = DaqifiOutMessage.FromString((CRLF + FIRST)[2:12])
    assert bogus.msg_time_stamp == 0


@pytest.mark.parametrize("quiet", [False, True], ids=["echo-unknown", "echo-off"])
def test_crlf_left_by_the_status_reply_does_not_cost_the_first_frame(quiet) -> None:
    # The CRLF sits alone in the buffer (it arrived with the status reply),
    # then the stream starts.
    messages, leftover = _feed(_parser(quiet), CRLF, FIRST + SECOND)
    assert _stream_ts(messages) == [_ts(FIRST), _ts(SECOND)]
    assert leftover == b""
    assert len(messages) == 2, "a message was fabricated from the line end"


@pytest.mark.parametrize("quiet", [False, True], ids=["echo-unknown", "echo-off"])
def test_crlf_arriving_with_the_first_frame_does_not_cost_it(quiet) -> None:
    messages, _ = _feed(_parser(quiet), CRLF + FIRST + SECOND)
    assert _stream_ts(messages) == [_ts(FIRST), _ts(SECOND)]
    assert len(messages) == 2


@pytest.mark.parametrize("quiet", [False, True], ids=["echo-unknown", "echo-off"])
def test_crlf_split_from_its_line_feed_does_not_cost_the_first_frame(quiet) -> None:
    messages, _ = _feed(_parser(quiet), b"\r", b"\n" + FIRST, SECOND)
    assert _stream_ts(messages) == [_ts(FIRST), _ts(SECOND)]
    assert len(messages) == 2


@pytest.mark.parametrize("quiet", [False, True], ids=["echo-unknown", "echo-off"])
def test_crlf_between_two_frames_mid_stream(quiet) -> None:
    # The same parser sees a line end between frames, e.g. after a binary
    # reply sent while streaming: the frame after it must survive too.
    messages, _ = _feed(_parser(quiet), FIRST + CRLF + SECOND)
    assert _stream_ts(messages) == [_ts(FIRST), _ts(SECOND)]
    assert len(messages) == 2


@pytest.mark.parametrize("quiet", [False, True], ids=["echo-unknown", "echo-off"])
def test_a_real_13_byte_frame_still_decodes_even_when_its_length_byte_arrives_alone(
        quiet) -> None:
    frame = _frame_with_body_length(13)
    assert frame[0] == 0x0D                    # same length byte as CR
    whole, _ = _feed(_parser(quiet), frame)
    assert [m.msg_time_stamp for m in whole] == [1]

    parser = _parser(quiet)
    first, leftover = _feed(parser, frame[:1])
    assert first == [] and leftover == b"\x0d", (
        "a lone 0x0d at the end of the buffer must stay buffered")
    split, _ = _feed(parser, frame[:1], frame[1:])
    assert [m.msg_time_stamp for m in split] == [1]


@pytest.mark.parametrize("quiet", [False, True], ids=["echo-unknown", "echo-off"])
def test_a_bare_line_feed_is_not_taken_because_a_real_10_byte_frame_starts_with_it(
        quiet) -> None:
    frame = _frame_with_body_length(10)
    assert frame[0] == 0x0A                    # same byte as LF
    messages, _ = _feed(_parser(quiet), frame + FIRST)
    assert [m.msg_time_stamp for m in messages] == [1, _ts(FIRST)]


def test_no_real_frame_body_can_begin_with_a_line_feed() -> None:
    """⛔ THE GUARD ON taking ``0d 0a`` at a frame boundary.

    A real frame starting ``0d 0a`` needs length 13 and a body whose first
    byte, the first TAG, is ``0x0a``: field 1 with wire type 2. Field 1 is
    ``msg_time_stamp``, a scalar varint, so its tag is ``0x08``; and no other
    field can yield ``0x0a``, because a tag byte encodes its field number.
    If field 1 ever becomes length-delimited (a string, bytes, a message or
    a packed repeated scalar), a real 13-byte frame can begin with CRLF and
    taking it would destroy that frame. This test fails on that day.
    """
    field = DaqifiOutMessage.DESCRIPTOR.fields_by_number[1]
    assert field.name == "msg_time_stamp"
    assert field.type not in (FD.TYPE_STRING, FD.TYPE_BYTES,
                              FD.TYPE_MESSAGE, FD.TYPE_GROUP)
    is_repeated = getattr(field, "is_repeated", None)
    repeated = is_repeated() if callable(is_repeated) else (
        field.label == FD.LABEL_REPEATED)
    assert not repeated
    # The encoder agrees: field 1's tag byte is 0x08, not 0x0a.
    assert DaqifiOutMessage(msg_time_stamp=1).SerializeToString()[0] == 0x08


# ---- round 2 (audit of the first version) ----------------------------------


@pytest.mark.parametrize("quiet", [False, True], ids=["echo-unknown", "echo-off"])
def test_crlf_in_the_same_read_as_an_11_byte_first_frame_does_not_cost_it(
        quiet) -> None:
    # The first version took the CRLF only once the frame reading had
    # failed. Here it does not fail: 0d = 13, and "0a 0b + 11 bytes" is all
    # buffered and decodes (field 1 as an unknown length-delimited field,
    # timestamp 0). Two real 3-channel frames, body 11, from the audit.
    first = bytes.fromhex("0b08f8acd191011203000000")
    second = bytes.fromhex("0b08b8e5d391011203000000")
    assert first[0] == 11 and len(first) == 12
    assert _stream_ts(_feed(_parser(quiet), CRLF + first + second)[0]) == [
        _ts(first), _ts(second)]


@pytest.mark.parametrize("quiet", [False, True], ids=["echo-unknown", "echo-off"])
def test_coalesced_crlf_costs_no_first_frame_for_any_channel_count(quiet) -> None:
    # Which frames the coalesced case used to lose depends on the frame's
    # SIZE, so sweep 1-16 channels across value magnitudes (zeros, small,
    # up to the 24-bit range) and random timestamps.
    rng = random.Random(335)
    losses = []
    for channels in range(1, 17):
        for top in (1, 1 << 7, 1 << 14, 1 << 24):
            for _ in range(40):
                frame = _frame(DaqifiOutMessage(
                    msg_time_stamp=rng.randrange(1, 1 << 32),
                    analog_in_data=[rng.randrange(top) for _ in range(channels)]))
                got = _stream_ts(_feed(_parser(quiet), CRLF + frame)[0])
                if got != [_ts(frame)]:
                    losses.append((channels, top, frame.hex(), got))
    assert losses == []


def test_without_the_option_a_custom_schema_frame_starting_crlf_survives_a_split(
        ) -> None:
    # The CRLF rule is a property of the DAQiFi schema, so it is opt-in. A
    # schema whose real frame starts 0d 0a -- this BytesValue does -- must
    # behave as before the rule existed, also when the read splits after
    # those two bytes.
    from google.protobuf.wrappers_pb2 import BytesValue
    frame = bytes.fromhex("0d0a0b0a09616263646566676869")
    assert BytesValue.FromString(frame[1:]).value == b"\n\tabcdefghi"
    parser = ProtobufMessageParser(message_factory=BytesValue.FromString)
    parser.expect_console_echo(b"SYSTem:ECHO -1\r\n")
    parser.parse_messages(b"SYSTem:ECHO -1\r\n")
    msgs, leftover = _feed(parser, frame[:2], frame[2:])
    assert [m.value for m in msgs] == [b"\n\tabcdefghi"] and leftover == b""


def test_every_parser_this_library_builds_declares_the_daqifi_wire_format(
        ) -> None:
    # The fix only reaches a stream whose parser has the option on. Every
    # ProtobufMessageParser(...) built in the package must pass
    # line_end_is_noise=True; a new one without it fails here.
    root = Path(__file__).resolve().parents[1] / "daqifi"
    sites, missing = [], []
    for path in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call)
                    and getattr(node.func, "id", getattr(node.func, "attr", None))
                    == "ProtobufMessageParser"):
                where = f"{path.relative_to(root.parent)}:{node.lineno}"
                sites.append(where)
                if not any(k.arg == "line_end_is_noise"
                           and isinstance(k.value, ast.Constant)
                           and k.value.value is True for k in node.keywords):
                    missing.append(where)
    assert len(sites) >= 4, sites
    assert missing == []
