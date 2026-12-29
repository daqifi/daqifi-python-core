"""``analog_in_data_mask`` (protobuf field 76): which channels a short analog
frame holds (#308).

Bit j set means the j-th ENABLED channel, in ascending channel order, has a
value in the frame; it is not channel j. Firmware sends it from 3.10.0, and
only on a frame with fewer values than enabled channels (firmware
``NanoPB_Encoder.c``, #62), so zero means the frame carries no mask. The
counterpart of daqifi-core's ``AnalogDataMask`` (daqifi/daqifi-core#1272).
"""
from typing import List, Optional


def mask_fits(mask: int, value_count: int, enabled: Optional[int]) -> bool:
    """Whether a mask can describe a frame: one set bit per value, and none
    past the last enabled channel when that count is known. A mask that
    cannot says nothing about which channel a value is."""
    return (
        mask > 0
        and bin(mask).count("1") == value_count
        and (enabled is None or mask.bit_length() <= enabled)
    )


def mask_positions(mask: int) -> List[int]:
    """The enabled-channel positions a mask names, in the order of the
    frame's values (lowest bit first)."""
    return [bit for bit in range(mask.bit_length()) if mask >> bit & 1]
