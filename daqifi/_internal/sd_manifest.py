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
# A part's name: the recording's, with -N ahead of the extension.
_PART_NUMBER = re.compile(r"^(.*[^/])-[1-9][0-9]*(\.[^./]*)?$")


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
    recording = _PART_NUMBER.sub(r"\1\2", path)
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


def _without_bucket_folder(path: str) -> str:
    return _BUCKET_FOLDER.sub(r"\1\2", path)
