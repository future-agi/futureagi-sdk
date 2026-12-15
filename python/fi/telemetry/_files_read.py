"""Per-file read evidence: version ordinals of managed files only, never paths."""
from __future__ import annotations

import hashlib
from typing import NamedTuple

FILES_READ_MAX = 32
# Mirrors fi.context.snapshot.MAX_FILES (a test keeps them equal); telemetry does not
# import fi.context at module load.
MAX_FILES = 1000
FILES_READ_PREFIX = "fi.skill.files_read."
ORDINAL = FILES_READ_PREFIX + "ordinal"
DROPPED = FILES_READ_PREFIX + "dropped_count"
UNMANAGED = FILES_READ_PREFIX + "unmanaged_count"
_KEYS = (DROPPED, ORDINAL, UNMANAGED)
_SAFE_MAX = 2**53 - 1


class Built(NamedTuple):
    attrs: dict
    kept_bits: int
    # Digests (unmanaged_key) of the unmanaged paths new in this batch, never paths.
    new_unmanaged: frozenset


def unmanaged_key(path):
    """The stable digest kept in memory for an unmanaged path; the path is not kept."""
    return hashlib.sha256(path.encode("utf-8", "surrogatepass")).hexdigest()


def version_paths(files, mount=""):
    """The version's paths in code-point order; ordinal = index."""
    return tuple(sorted(
        item.path[len(mount):] for item in files if item.path.startswith(mount)
    ))


def valid_ordinals(ordinals, size):
    return (isinstance(ordinals, tuple) and 1 <= len(ordinals) <= FILES_READ_MAX
            and all(type(item) is int and 0 <= item < size for item in ordinals)
            and len(set(ordinals)) == len(ordinals))


def _valid_version(version):
    return (isinstance(version, tuple) and 1 <= len(version) <= MAX_FILES
            and all(isinstance(path, str) for path in version)
            and all(a < b for a, b in zip(version, version[1:])))


def files_read_attrs(version, reads, recorded=0, unmanaged_seen=frozenset()):
    """One read batch -> Built, or None when nothing new or the input is malformed.

    ``unmanaged_seen`` holds the unmanaged_key digests already counted.
    """
    reads = tuple(reads)
    if (not _valid_version(version) or type(recorded) is not int or recorded < 0
            or not all(isinstance(path, str) for path in reads)):
        return None
    index = {path: ordinal for ordinal, path in enumerate(version)}
    entries, batch, unmanaged = [], 0, set()
    for path in reads:
        ordinal = index.get(path)
        if ordinal is None:
            digest = unmanaged_key(path)
            if digest not in unmanaged_seen:
                unmanaged.add(digest)
            continue
        bit = 1 << ordinal
        if (recorded | batch) & bit:
            continue
        batch |= bit
        entries.append(ordinal)
    kept = tuple(entries[:FILES_READ_MAX])
    if kept and not valid_ordinals(kept, len(version)):
        return None
    if not kept and not unmanaged:
        return None
    attrs = {}
    if kept:
        attrs[ORDINAL] = kept
    if len(entries) > len(kept):
        attrs[DROPPED] = len(entries) - len(kept)
    if unmanaged:
        attrs[UNMANAGED] = len(unmanaged)
    kept_bits = 0
    for ordinal in kept:
        kept_bits |= 1 << ordinal
    return Built(attrs, kept_bits, frozenset(unmanaged))


def checked_files_read(attrs):
    """Exact-name, per-key check.

    {} when absent, None when malformed, else the values to write.
    """
    found = {key: value for key, value in attrs.items()
             if isinstance(key, str) and key.startswith(FILES_READ_PREFIX)}
    if not found:
        return {}
    if any(key not in _KEYS for key in found):
        return None
    result = {}
    if ORDINAL in found:
        value = found[ORDINAL]
        value = tuple(value) if isinstance(value, (tuple, list)) else None
        if value is None or not valid_ordinals(value, MAX_FILES):
            return None
        result[ORDINAL] = value
    for key in (DROPPED, UNMANAGED):
        if key in found:
            value = found[key]
            if type(value) is not int or not 1 <= value <= _SAFE_MAX:
                return None
            result[key] = value
    if ORDINAL not in result and UNMANAGED not in result:
        return None
    if DROPPED in result and len(result.get(ORDINAL, ())) != FILES_READ_MAX:
        return None
    return result
