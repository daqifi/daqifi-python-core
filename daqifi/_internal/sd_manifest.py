"""The integrity manifests firmware v3.10.0 and later writes next to each SD
recording (daqifi-nyquist-firmware#1124), and how they pair with the files of
a listing (#302).

Ports the listing half of daqifi-core's ``SdCardManifest``
(daqifi/daqifi-core#1325). A recording gets one manifest, named
``<recording>.mfst``, which covers every part of a split recording
(``exp.csv``, ``exp-1.csv``). It is always in the log directory, also when
parts are in a bucket folder (``P001/``, firmware #689).

A name pairs a manifest with a file only for display: a manifest whose
recording, or a part of it, is listed is left out of a listing. One with no
part left stays, because the firmware refuses a new recording of that name
while it is there, so it has to be seen to be deleted. Paths are compared as
listed, from the card's root, without case, as the card's FAT filesystem does.
"""
import re
from typing import Callable, List, Sequence, TypeVar

T = TypeVar("T")

# What the firmware appends to a recording's full name to name its manifest.
_EXTENSION = ".mfst"

_BUCKET_FOLDER = re.compile(r"^(.*/)?P[0-9]{3}/([^/]+)$", re.IGNORECASE)

# The highest part index a recording can have: the firmware's
# SDMANIFEST_PART_INDEX_MAX (Util/SdManifest.h).
_PART_INDEX_MAX = 10063


def _key(path: str) -> str:
    return path.lower()


def is_manifest_name(path: str) -> bool:
    return _key(path).endswith(_EXTENSION)


def possible_paths(path: str) -> List[str]:
    """Where the manifest of the file at ``path`` can be, nearest name first:
    its own name and then, as it may be a part, its recording's name, each
    beside the file and in the folder its bucket folder is in. None for a
    manifest."""
    if is_manifest_name(path):
        return []
    recording = _recording_of_part(path)
    out: List[str] = []
    for candidate in (path, _without_bucket_folder(path), recording,
                      _without_bucket_folder(recording)):
        if all(_key(candidate) != _key(seen) for seen in out):
            out.append(candidate)
    return [p + _EXTENSION for p in out]


def without_paired_manifests(
    files: Sequence[T], path: Callable[[T], str] = lambda f: f
) -> List[T]:
    """``files`` without the manifests whose recording, or a part of it, is
    in it. ``path`` gives an entry's listed path.

    A file pairs with the nearest name only: the firmware writes no manifest
    for a part, so ``exp-1.csv`` beside its own ``exp-1.csv.mfst`` is a
    recording and no part of ``exp.csv``."""
    manifests = {_key(path(f)) for f in files if is_manifest_name(path(f))}
    paired = set()
    for f in files:
        for candidate in possible_paths(path(f)):
            if _key(candidate) in manifests:
                paired.add(_key(candidate))
                break
    return [f for f in files if _key(path(f)) not in paired]


def _recording_of_part(path: str) -> str:
    """The recording ``path`` is a part of, or ``path`` when it is not a part.

    A part's name is its recording's with ``-N`` ahead of the extension. This
    follows the firmware's own rule (Util/SdPartScan.h and
    SdManifest_ParsePartIndexDigits): the extension starts at the name's last
    dot, and N is digits only, with no leading zero, from 1 to 10063. It is
    narrower than daqifi-core's pattern, so a name such as
    ``run-20261101.csv`` is not taken for a part, and an orphan manifest it
    would hide stays listed. As in daqifi-core, a part's stem is never empty.
    """
    cut = path.rfind("/") + 1
    folder, leaf = path[:cut], path[cut:]
    dot = leaf.rfind(".")
    stem, ext = (leaf[:dot], leaf[dot:]) if dot != -1 else (leaf, "")
    dash = stem.rfind("-")
    digits = stem[dash + 1:]
    if (dash < 1 or not digits.isascii() or not digits.isdigit()
            or digits[0] == "0" or int(digits) > _PART_INDEX_MAX):
        return path
    return folder + stem[:dash] + ext


def _without_bucket_folder(path: str) -> str:
    return _BUCKET_FOLDER.sub(r"\1\2", path)
