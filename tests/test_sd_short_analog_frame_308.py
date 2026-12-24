"""A protobuf SD log's short analog frame (#308).

Firmware leaves a channel out of a frame when it has no valid sample on that
tick. From 3.10.0 it says which enabled channels the frame holds, in
``analog_in_data_mask`` (field 76): bit j is the j-th ENABLED channel in
ascending order, not channel j. Read by position, a short frame's values
landed on the next channels with those channels' calibration, and nothing
said so.

Ported from daqifi-core's ``SdCardShortAnalogFrameTests`` (daqifi/daqifi-core
#1272) so both libraries read a file the same way. Every channel has its own
calibration here, so a value read as another channel's comes out a different
number. python-core does not yet read the channels the file header names
(#290), so the header-named variants of those tests are covered here by the
caller naming the channels; the log-width tests have no counterpart (no
export width is computed here).
"""
import dataclasses
import io
import warnings

import pytest
from google.protobuf.internal.encoder import _VarintBytes

from daqifi._internal.proto.DaqifiOutMessage_pb2 import DaqifiOutMessage
from daqifi.sdcard import (
    SdCardDeviceConfiguration,
    SdCardFileParser,
    SdCardParseOptions,
)

FULL_SCALE = 1000


def volts_for(channel: int, raw: int) -> float:
    return raw / FULL_SCALE * (10 + channel) * (1.5 + channel) + channel * 0.01


def _options(*channels: int) -> SdCardParseOptions:
    return SdCardParseOptions(
        configuration_override=SdCardDeviceConfiguration(
            analog_port_count=16,
            digital_port_count=16,
            timestamp_frequency=1000,
            calibration_values=tuple((1.5 + ch, ch * 0.01) for ch in range(16)),
            resolution=FULL_SCALE,
            port_range=tuple(10.0 + ch for ch in range(16)),
            internal_scale_m=(1.0,) * 16,
        ),
        integer_units="raw",
        analog_channels=list(channels) if channels else None,
    )


def _frame(ts: int, codes, mask: int = 0, digital=None) -> DaqifiOutMessage:
    m = DaqifiOutMessage(msg_time_stamp=ts, analog_in_data=list(codes))
    if mask:
        m.analog_in_data_mask = mask
    if digital is not None:
        m.digital_data = bytes([digital, 0])
    return m


def _log(*frames: DaqifiOutMessage) -> bytes:
    out = b""
    for m in (DaqifiOutMessage(timestamp_freq=1000, analog_in_port_num=16),) + frames:
        body = m.SerializeToString()
        out += _VarintBytes(len(body)) + body
    return out


def _parse(data: bytes, options: SdCardParseOptions):
    session = SdCardFileParser().parse_stream(io.BytesIO(data), "log.bin", options)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        entries = list(session.samples)
    return session, entries, [str(w.message) for w in caught]


def _assert_reads(entry, *expected) -> None:
    assert entry.analog_channels == tuple(ch for ch, _ in expected)
    assert entry.analog_values == pytest.approx(
        tuple(volts_for(ch, code) for ch, code in expected), abs=1e-9
    )


def test_masked_short_frame_puts_each_value_on_its_own_channel() -> None:
    # Bit j is the j-th enabled channel, not channel j: 0b110 is AI5 and AI7.
    data = _log(
        _frame(1000, [100, 200, 300]),
        _frame(1010, [201, 301], mask=0b110),
        _frame(1020, [102, 302], mask=0b101),
        _frame(1030, [103, 203, 303]),
    )
    session, entries, warned = _parse(data, _options(0, 5, 7))
    assert len(entries) == 4
    _assert_reads(entries[0], (0, 100), (5, 200), (7, 300))
    _assert_reads(entries[1], (5, 201), (7, 301))
    _assert_reads(entries[2], (0, 102), (7, 302))
    _assert_reads(entries[3], (0, 103), (5, 203), (7, 303))
    assert session.rows_skipped == 0
    assert not [w for w in warned if "#308" in w]


def test_masked_short_frame_with_no_channel_names_keeps_the_positions_of_a_full_frame() -> None:
    # Nothing names the channels, so a full frame is read by position. A short
    # one uses the same positions for the same channels.
    data = _log(_frame(1000, [100, 200, 300]), _frame(1010, [201, 301], mask=0b110))
    session, entries, _ = _parse(data, _options())
    assert entries[0].analog_channels is None
    _assert_reads(entries[1], (1, 201), (2, 301))
    assert session.rows_skipped == 0


def test_unmasked_short_frame_assigns_nothing_keeps_its_digital_value_and_is_counted() -> None:
    data = _log(
        _frame(1000, [100, 200, 300], digital=0x01),
        _frame(1010, [201, 301], digital=0x02),
        _frame(1020, [102, 202, 302], digital=0x03),
    )
    session, entries, warned = _parse(data, _options(0, 5, 7))
    assert len(entries) == 3
    assert entries[1].analog_values == ()
    assert entries[1].analog_channels == ()
    assert entries[1].analog_timestamps is None
    assert entries[1].digital_data == 0x02
    assert (entries[1].timestamp - entries[0].timestamp).total_seconds() == pytest.approx(0.010)
    _assert_reads(entries[2], (0, 102), (5, 202), (7, 302))
    assert session.rows_skipped == 1
    assert sum("rows_skipped" in w for w in warned) == 1


def test_unmasked_short_frame_with_nothing_else_in_it_yields_no_entry_and_the_clock_goes_on() -> None:
    # The skipped frame carries the device counter across its 32-bit wrap. A
    # frame that is not reported must still move the clock.
    data = _log(
        _frame(0xFFFFFFFF - 1_500_000_000, [100, 200, 300]),
        _frame(0xFFFFFFFF - 100, [201, 301]),
        _frame(1_500_000_000, [102, 202, 302]),
    )
    session, entries, _ = _parse(data, _options(0, 5, 7))
    assert len(entries) == 2
    _assert_reads(entries[1], (0, 102), (5, 202), (7, 302))
    elapsed = (entries[1].timestamp - entries[0].timestamp).total_seconds()
    assert elapsed == pytest.approx(3_000_000_001 / 1000.0, abs=1e-3)
    assert session.rows_skipped == 1


def test_unmasked_frames_when_nothing_names_the_channels_are_read_by_position() -> None:
    # How many values a full frame holds is not known here, so no frame can be
    # called short (daqifi-core reads these by position too). Firmware before
    # 3.10.0 writes no header channel list either (#290 reads it from
    # 3.10.0 on), so only the caller's list catches it. Round 2 and 3 of the audit
    # judged frames against the log's widest frame instead; round 4 showed
    # that one damaged frame then drops every good one.
    data = _log(_frame(1000, [100, 200, 300]), _frame(1010, [101, 201]))
    session, entries, warned = _parse(data, _options())
    assert [len(e.analog_values) for e in entries] == [3, 2]
    assert all(e.analog_channels is None for e in entries)
    assert session.rows_skipped == 0
    assert not [w for w in warned if "#308" in w]


def test_one_over_wide_frame_does_not_drop_the_rest_of_the_log() -> None:
    # Audit round 4: a damaged frame decoding as 4 values.
    data = _log(*[_frame(1000 + 10 * k, [100, 200, 300]) for k in range(5)], _frame(1050, [1, 2, 3, 4]))
    session, entries, _ = _parse(data, _options())
    assert [len(e.analog_values) for e in entries] == [3, 3, 3, 3, 3, 4]
    assert session.rows_skipped == 0


def test_a_log_whose_frames_all_have_one_width_is_read_by_position() -> None:
    data = _log(_frame(1000, [100, 200]), _frame(1010, [101, 201]))
    session, entries, warned = _parse(data, _options())
    assert [len(e.analog_values) for e in entries] == [2, 2]
    assert all(e.analog_channels is None for e in entries)
    assert session.rows_skipped == 0
    assert not [w for w in warned if "#308" in w]


def test_a_channel_list_longer_than_every_frame_is_named_as_a_cause_in_the_warning() -> None:
    # Audit round 2: every frame looks short when the caller's list is too
    # long. The frames are left out (as daqifi-core does), and the warning
    # says the list may be the cause instead of only blaming the firmware.
    data = _log(_frame(1000, [100, 200, 300]), _frame(1010, [101, 201, 301]))
    session, entries, warned = _parse(data, _options(0, 1, 2, 3))
    assert entries == []
    assert session.rows_skipped == 2
    (warning,) = [w for w in warned if "rows_skipped" in w]
    assert "has 3 analog value(s)" in warning and "names 4" in warning
    assert "more channels than the log holds" in warning


@pytest.mark.parametrize(
    "codes, mask",
    [
        ([201, 301], 0b111),        # three channels named, two values held
        ([201, 301], 0b010),        # one channel named, two values held
        ([201, 301], 0b1010),       # names a fourth enabled channel; there are three
        ([100, 200, 300], 0b011),   # a full frame, but the mask says otherwise
    ],
)
def test_a_mask_that_disagrees_with_the_frame_is_not_trusted(codes, mask) -> None:
    data = _log(_frame(1000, [100, 200, 300]), _frame(1010, codes, mask, digital=0x02))
    session, entries, _ = _parse(data, _options(0, 5, 7))
    assert len(entries) == 2
    assert entries[1].analog_values == ()
    assert entries[1].digital_data == 0x02
    assert session.rows_skipped == 1


def test_masked_short_frame_merged_into_the_digital_frame_of_its_tick_keeps_its_mask() -> None:
    data = _log(
        _frame(1000, [100, 200, 300]),
        _frame(1010, [], digital=0x02),
        _frame(1010, [201, 301], mask=0b110),
    )
    session, entries, _ = _parse(data, _options(0, 5, 7))
    assert len(entries) == 2
    _assert_reads(entries[1], (5, 201), (7, 301))
    assert entries[1].digital_data == 0x02
    assert session.rows_skipped == 0


def test_a_masked_float_frame_is_placed_the_same_way() -> None:
    # USB-era float frames carry no calibration step; only the labels move.
    data = _log(
        DaqifiOutMessage(msg_time_stamp=1000, analog_in_data_float=[1.0, 2.0, 3.0]),
        DaqifiOutMessage(msg_time_stamp=1010, analog_in_data_float=[3.5], analog_in_data_mask=0b100),
    )
    session, entries, _ = _parse(data, _options(0, 5, 7))
    assert entries[1].analog_channels == (7,)
    assert entries[1].analog_values == (3.5,)
    assert session.rows_skipped == 0


def test_the_skip_warning_is_given_once_per_parse() -> None:
    data = _log(
        _frame(1000, [100, 200, 300]),
        _frame(1010, [201, 301]),
        _frame(1020, [202, 302]),
    )
    session, entries, warned = _parse(data, _options(0, 5, 7))
    assert session.rows_skipped == 2
    assert sum("rows_skipped" in w for w in warned) == 1


def test_a_log_of_only_masked_short_frames_keeps_a_correct_channel_list() -> None:
    # Audit round 3: AI0 never converts, so no frame is full.
    data = _log(_frame(1000, [201, 301], mask=0b110), _frame(1010, [202, 302], mask=0b110))
    session, entries, warned = _parse(data, _options(0, 5, 7))
    _assert_reads(entries[0], (5, 201), (7, 301))
    _assert_reads(entries[1], (5, 202), (7, 302))
    assert session.rows_skipped == 0
    assert not warned


def test_a_log_whose_last_channel_never_converts_keeps_a_correct_channel_list() -> None:
    # Audit round 4: the same with AI7, the highest enabled channel, missing.
    data = _log(_frame(1000, [100, 200], mask=0b011), _frame(1010, [101, 201], mask=0b011))
    session, entries, warned = _parse(data, _options(0, 5, 7))
    _assert_reads(entries[0], (0, 100), (5, 200))
    _assert_reads(entries[1], (0, 101), (5, 201))
    assert session.rows_skipped == 0
    assert not warned


def test_a_mask_that_does_not_fit_its_frame_leaves_only_that_frame_out() -> None:
    # An untrusted mask leaves its own frame out, and only that frame.
    data = _log(_frame(1000, [100, 200, 300]), _frame(1010, [201, 301], mask=0b11100), _frame(1020, [102, 202, 302]))
    session, entries, _ = _parse(data, _options())
    assert [len(e.analog_values) for e in entries] == [3, 3]
    assert session.rows_skipped == 1


def test_an_empty_channel_list_warns_once_and_still_places_masked_frames() -> None:
    # Audit round 5: analog_channels=[] was a list of length 0, so every
    # masked short frame failed its fit and was dropped. daqifi-core treats an
    # empty list as no list; the parse says once that it was empty.
    data = _log(_frame(1000, [100, 200, 300]), _frame(1010, [201, 301], mask=0b110), _frame(1020, [202, 302], mask=0b110))
    session, entries, warned = _parse(data, dataclasses.replace(_options(), analog_channels=[]))
    assert [e.analog_channels for e in entries] == [None, (1, 2), (1, 2)]
    assert session.rows_skipped == 0
    assert len([w for w in warned if "analog_channels is empty" in w]) == 1


def test_a_numpy_channel_list_is_read_like_a_list() -> None:
    # Audit round 6: the empty-list check ran on the caller's own object,
    # which for a numpy array has no truth value.
    np = pytest.importorskip("numpy")
    data = _log(_frame(1000, [100, 200, 300]), _frame(1010, [201, 301], mask=0b110))
    session, entries, warned = _parse(data, dataclasses.replace(_options(), analog_channels=np.array([0, 5, 7])))
    assert [e.analog_channels for e in entries] == [(0, 5, 7), (5, 7)]
    assert session.rows_skipped == 0
    assert not warned


def test_a_one_channel_numpy_list_naming_channel_0_is_kept() -> None:
    np = pytest.importorskip("numpy")

    data = _log(_frame(1000, [100]), _frame(1010, [101]))
    _, entries, _ = _parse(data, dataclasses.replace(_options(), analog_channels=np.array([0])))
    assert [e.analog_channels for e in entries] == [(0,), (0,)]


def test_an_iterator_reused_for_a_second_parse_warns() -> None:
    # Audit round 7: the field takes a sequence, not an iterator; reused, an
    # iterator is empty on the second parse, which must say so rather than
    # read the log as if nothing had been named without a word.
    data = _log(_frame(1000, [100, 200, 300]), _frame(1010, [201, 301]))
    options = dataclasses.replace(_options(), analog_channels=map(int, "0,5,7".split(",")))
    _parse(data, options)
    _, entries, warned = _parse(data, options)
    assert [w for w in warned if "analog_channels is empty" in w]
    assert all(e.analog_channels is None for e in entries)


def test_a_channel_list_edited_before_parsing_is_honoured() -> None:
    # Audit round 8: the options are mutable on purpose; round 7's snapshot on
    # assignment made an in-place edit raise or leave a stale list.
    channels = [0, 5, 7, 9]
    options = dataclasses.replace(_options(), analog_channels=channels)
    channels.remove(9)
    data = _log(_frame(1000, [100, 200, 300]), _frame(1010, [201, 301], mask=0b110))
    session, entries, _ = _parse(data, options)
    assert [e.analog_channels for e in entries] == [(0, 5, 7), (5, 7)]
    assert session.rows_skipped == 0
    assert options.analog_channels is channels


def test_an_edit_after_parse_stream_does_not_change_that_session() -> None:
    # Audit round 9: the list was read at the first sample, not at
    # parse_stream(), so editing it in between relabelled the session.
    channels = [0, 5, 7]
    options = dataclasses.replace(_options(), analog_channels=channels)
    data = _log(_frame(1000, [100, 200, 300]), _frame(1010, [201, 301], mask=0b110))
    session = SdCardFileParser().parse_stream(io.BytesIO(data), "log.bin", options)
    channels[:] = [1, 2, 3, 9]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        entries = list(session.samples)
    assert [e.analog_channels for e in entries] == [(0, 5, 7), (5, 7)]
    assert session.rows_skipped == 0
    assert not caught
