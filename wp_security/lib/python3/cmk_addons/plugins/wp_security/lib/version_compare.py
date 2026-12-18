#!/usr/bin/env python3
"""Semantic and WordPress/PHP version comparison and range matching utilities.

Implements PHP ``version_compare()``-compatible ordering as used by WordPress
and the Wordfence Intelligence Vulnerability Feed, including:
- Numeric normalization (e.g., ``1.2`` == ``1.2.0``)
- Pre-release and patch-level qualifiers (``dev`` < ``alpha``/``a`` < ``beta``/``b``
  < ``rc`` < stable < ``pl``/``p``)
- Wildcard bounds (``*``) with inclusive/exclusive flags.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

# PHP version_compare() special string ordering.
# Stable releases (no qualifier) have rank 4, above RC (3) and below pl/p (5).
_QUALIFIER_RANK: dict[str, int] = {
    "dev": 0,
    "alpha": 1,
    "a": 1,
    "beta": 2,
    "b": 2,
    "rc": 3,
    "pl": 5,
    "p": 5,
}
_STABLE_RANK = 4

_TOKEN_RE = re.compile(r"(\d+|[a-zA-Z]+)")


def _split_version(version: str) -> tuple[list[int], list[tuple[int, int | str]]]:
    """Split a version string into normalized numeric prefix and qualifier tail.

    Examples:
        ``"1.2.0"`` -> ``([1, 2], [])``
        ``"1.2.3-beta1"`` -> ``([1, 2, 3], [(2, 2), (0, 1)])``
        ``"6.5-RC2"`` -> ``([6, 5], [(3, 3), (0, 2)])``
    """
    cleaned = version.strip()
    if cleaned.startswith(("v", "V")) and len(cleaned) > 1 and cleaned[1].isdigit():
        cleaned = cleaned[1:]

    raw_tokens = _TOKEN_RE.findall(cleaned)
    numeric_parts: list[int] = []
    tail_tokens: list[str] = []

    in_tail = False
    for tok in raw_tokens:
        if not in_tail and tok.isdigit():
            numeric_parts.append(int(tok))
        else:
            in_tail = True
            tail_tokens.append(tok)

    # Normalize trailing zeros in the numeric prefix so 1.2 == 1.2.0
    while len(numeric_parts) > 1 and numeric_parts[-1] == 0:
        numeric_parts.pop()

    if not numeric_parts:
        numeric_parts = [0]

    qualifiers: list[tuple[int, int | str]] = []
    for tok in tail_tokens:
        if tok.isdigit():
            qualifiers.append((1, int(tok)))
        else:
            low = tok.lower()
            if low in _QUALIFIER_RANK:
                qualifiers.append((0, _QUALIFIER_RANK[low]))
            else:
                # Unknown string qualifier sorts before dev (like PHP version_compare)
                qualifiers.append((-1, low))

    return numeric_parts, qualifiers


def compare_versions(ver_a: str, ver_b: str) -> int:
    """Compare two WordPress/PHP version strings.

    Returns:
        ``-1`` if ``ver_a < ver_b``, ``0`` if equal, ``1`` if ``ver_a > ver_b``.
    """
    num_a, qual_a = _split_version(ver_a)
    num_b, qual_b = _split_version(ver_b)

    # Compare numeric prefix segment by segment
    max_num_len = max(len(num_a), len(num_b))
    for idx in range(max_num_len):
        a_val = num_a[idx] if idx < len(num_a) else 0
        b_val = num_b[idx] if idx < len(num_b) else 0
        if a_val < b_val:
            return -1
        if a_val > b_val:
            return 1

    # Numeric prefixes are equal; compare qualifiers.
    if not qual_a and not qual_b:
        return 0

    # If one is stable (no qualifier) and the other has a qualifier, compare
    # against _STABLE_RANK based on the first qualifier token.
    if not qual_a:
        first_kind, first_val = qual_b[0]
        if first_kind == 0 and isinstance(first_val, int):
            if _STABLE_RANK < first_val:
                return -1
            if _STABLE_RANK > first_val:
                return 1
            return 0
        # Unknown string qualifier sorts before stable; trailing number sorts after
        return 1 if first_kind < 0 else -1

    if not qual_b:
        first_kind, first_val = qual_a[0]
        if first_kind == 0 and isinstance(first_val, int):
            if first_val < _STABLE_RANK:
                return -1
            if first_val > _STABLE_RANK:
                return 1
            return 0
        return -1 if first_kind < 0 else 1

    # Both have qualifiers: compare element by element.
    max_q_len = max(len(qual_a), len(qual_b))
    for idx in range(max_q_len):
        if idx >= len(qual_a):
            return -1
        if idx >= len(qual_b):
            return 1
        kind_a, val_a = qual_a[idx]
        kind_b, val_b = qual_b[idx]
        if kind_a != kind_b:
            return -1 if kind_a < kind_b else 1
        if val_a != val_b:
            return -1 if val_a < val_b else 1  # type: ignore[operator]

    return 0


def is_version_in_range(
    version: str,
    from_version: str | None,
    from_inclusive: bool,
    to_version: str | None,
    to_inclusive: bool,
) -> bool:
    """Check whether ``version`` falls within a Wordfence version range.

    A bound of ``"*"``, ``""``, or ``None`` indicates an unbounded side.
    """
    if not version or not version.strip():
        return False

    if from_version and from_version.strip() != "*":
        cmp_from = compare_versions(version, from_version)
        if from_inclusive:
            if cmp_from < 0:
                return False
        elif cmp_from <= 0:
            return False

    if to_version and to_version.strip() != "*":
        cmp_to = compare_versions(version, to_version)
        if to_inclusive:
            if cmp_to > 0:
                return False
        elif cmp_to >= 0:
            return False

    return True


def is_version_affected(
    version: str,
    affected_versions: Mapping[str, Mapping[str, Any]] | None,
) -> bool:
    """Return True if ``version`` matches any range in ``affected_versions``."""
    if not version or not affected_versions:
        return False

    for range_spec in affected_versions.values():
        if not isinstance(range_spec, Mapping):
            continue
        if is_version_in_range(
            version=version,
            from_version=range_spec.get("from_version", "*"),
            from_inclusive=bool(range_spec.get("from_inclusive", True)),
            to_version=range_spec.get("to_version", "*"),
            to_inclusive=bool(range_spec.get("to_inclusive", True)),
        ):
            return True

    return False
