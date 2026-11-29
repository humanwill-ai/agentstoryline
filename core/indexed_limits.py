"""Capacity policy for the local indexed Artex v3 plain-tar path.

The selected ceiling bounds every incoming archive, including a cached reopen.
Reads of already-retained evidence use the supported maximum and its verified
receipt and hashes.
"""
import os

MIB = 1024 * 1024
DEFAULT_INDEXED_TAR_LIMIT_MIB = 600
SUPPORTED_INDEXED_TAR_LIMITS_MIB = (192, 600)
MAX_INDEXED_TAR_BYTES = max(SUPPORTED_INDEXED_TAR_LIMITS_MIB) * MIB


def indexed_tar_limit_bytes():
    value = os.environ.get('AGENTSTORYLINE_INDEXED_TAR_LIMIT_MIB')
    if value is None:
        return DEFAULT_INDEXED_TAR_LIMIT_MIB * MIB
    if value not in {str(limit) for limit in SUPPORTED_INDEXED_TAR_LIMITS_MIB}:
        raise ValueError('AGENTSTORYLINE_INDEXED_TAR_LIMIT_MIB must be 192 or 600')
    return int(value) * MIB
