"""Detect private names in public text without writing those names in this public repo.

The names come from private repositories whose reviews taught Bug Sweeper its rules.
Only their SHA-256 hashes live here, so `git grep` finds none of them. To add one, hash
its lowercase form: `python -c "import hashlib; print(hashlib.sha256(b'name').hexdigest())"`.
Hash a whole token (`some-repo`, `file.py`), a part of one, a pair of hyphen-joined parts,
an 8-character SHA prefix, or `pr<number>` for a pull request number.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Iterator
from itertools import pairwise

PRIVATE_NAME_HASHES = frozenset(
    {
        # repository names
        "a59ae44831425244d60ddd5856e26aa06214f4da3d31762c530f16e63756b27c",
        "347b43fb2cb1d69dee4e164b0d38677ac8e835bc441fc5331872965c08cee502",
        "74c9e8c3e1ce5fb77b173e0029536ff0b4fdded6c5bbf316f44c7a7d9e191f09",
        # agent and identifier names
        "0ffa7a2762a5f472a1671ad08871b7fe62a50853ea0a60b5a28f7b9c4bba1c61",
        "144ac86d05c00f559949c5db9d12a6c477292f690606ac2e8bdb2c9f9ee03406",
        "2c3f1ac66e8b2a77ec70fd84a20327dd25e17f04dda55f13acc55cc9a2ece0eb",
        "f8eb31164222d7342e12b949e43fb4cc5e6bf2de3a16fc484e1e04d078de2cea",
        "78f664d6d490909697bba61d655f9247b0f7e45148998ed8036cc784d6836821",
        # file names
        "774baf9f15dcf9401bdb4d589f4beb324ed61435a60cc448752e0597b310d239",
        "90e9a3bdcaf3920cabde22bc5c483e8fcaa8d3ac3085f5d0a48fe221b016b4dd",
        # commit SHA prefix and pull request number
        "09450a3dcefd98a8067d9141d1bb503a183e6660b61f5c58abb9e8d5ba3b9fec",
        "4645b398d3c91ab2de8156d9516c40921968a02f127907a699b7fe64204b6276",
    }
)

_TOKEN = re.compile(r"[a-z0-9_.\-/#@]+")
_SEPARATORS = re.compile(r"[-_./#@]")
_HEX = re.compile(r"[0-9a-f]{8,40}")
_PULL_NUMBER = re.compile(r"(?:\bpr|\bpull|#)\s*#?\s*(\d+)\b")


def term_hash(term: str) -> str:
    return hashlib.sha256(term.encode("utf-8")).hexdigest()


def _candidates(text: str) -> Iterator[str]:
    lowered = text.lower()
    for raw in _TOKEN.findall(lowered):
        token = raw.strip("-_./#@")
        yield token
        yield token.rsplit("/", 1)[-1]
        parts = [part for part in _SEPARATORS.split(token) if part]
        yield from parts
        yield from (f"{left}-{right}" for left, right in pairwise(parts))
        yield from (part[:8] for part in parts if _HEX.fullmatch(part))
    for match in _PULL_NUMBER.finditer(lowered):
        yield f"pr{match.group(1)}"


def leaks(text: str, hashes: Collection[str] = PRIVATE_NAME_HASHES) -> set[str]:
    """The candidate terms in `text` whose hash is on the private list."""
    return {term for term in _candidates(text) if term_hash(term) in hashes}
