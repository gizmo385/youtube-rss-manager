"""Tests build their sessions as production does (``db.make_session_factory``).

A bare ``sessionmaker`` autoflushes, so a query sees rows still pending in the
session; production's sessions don't, and the difference hid a backfill that
inserted the same ``video_shorts`` row twice in one commit.
"""

from __future__ import annotations

import re
from pathlib import Path

_BARE = re.compile(r"(?<![.\w])sessionmaker\(")


def test_tests_use_the_production_session_factory():
    offenders = [
        f"{path.name}:{n}"
        for path in sorted(Path(__file__).parent.glob("*.py"))
        if path.name != Path(__file__).name
        for n, line in enumerate(path.read_text().splitlines(), 1)
        if _BARE.search(line)
    ]
    assert not offenders, f"use make_session_factory(engine) instead of sessionmaker(): {offenders}"
