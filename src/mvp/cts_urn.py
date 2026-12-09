"""Splitting CTS URNs into their version and passage parts.

A CTS URN is ``urn:cts:<namespace>:<textgroup.work.version>:<passage>``.
The passage is everything after the fourth colon, and it may contain
colons of its own. A citeStructure with ``delim=":"`` makes them, as in
biblical chapter:verse or the Iliad's book:card ("urn:cts:...:2:35").
Taking the text after the *last* colon would drop the leading components
("35" instead of "2:35"), so split on the fourth colon instead.
"""

from __future__ import annotations

import re

# urn, cts, namespace, work -- the passage follows the fourth colon.
_WORK_PARTS = 4

# Separators between a passage's hierarchical components (e.g. book.line,
# chapter:verse).
PASSAGE_DELIMITERS = re.compile(r"[.:]")


def split_passage(urn: str) -> tuple[str, str]:
    """Return ``(version_urn, passage)``; passage is "" when the URN has none.

    >>> split_passage("urn:cts:greekLit:tlg0012.tlg001.perseus-grc2:2:35")
    ('urn:cts:greekLit:tlg0012.tlg001.perseus-grc2', '2:35')
    """
    parts = urn.split(":", _WORK_PARTS)
    if len(parts) <= _WORK_PARTS:
        return urn, ""
    return ":".join(parts[:_WORK_PARTS]), parts[_WORK_PARTS]


def passage_of(urn: str) -> str:
    """Return the passage part of a CTS URN, colons included ("" if none)."""
    return split_passage(urn)[1]


def version_urn_of(urn: str) -> str:
    """Return a CTS URN with its passage (if any) removed."""
    return split_passage(urn)[0]


def passage_components(passage: str) -> list[str]:
    """Split a passage on "." and ":" (e.g. "2:35" -> ["2", "35"])."""
    return PASSAGE_DELIMITERS.split(passage)
