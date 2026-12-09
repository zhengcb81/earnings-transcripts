"""Shared fixtures for the seven-dimension offline E2E matrix.

The ``world`` fixture lives here (not in each module) so test modules only import
the ``World`` type for annotations and pytest discovers the fixture itself.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.e2e.world import World


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    """An isolated workspace, a real loopback provider and real child processes."""
    instance = World(tmp_path)
    try:
        yield instance
    finally:
        instance.close()
