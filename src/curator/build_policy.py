"""Features switched off in this build.

These are constants on purpose. No setting, environment variable or command
line option reads or changes them; turning one on takes a reviewed code change.
"""

from __future__ import annotations

NETWORK_FEATURES: bool = False
"""Google Drive and the online music lookup."""

CLAUDE_CONNECTION: bool = False
"""``curator-mcp``. Its answers contain file names and paths."""

OFF_MESSAGE = "{feature} is off in this build of Curator."


class FeatureOffError(RuntimeError):
    """A switched-off feature was asked to run."""


def require_network(feature: str) -> None:
    """Raise :class:`FeatureOffError` unless network features are built in."""
    if not NETWORK_FEATURES:
        raise FeatureOffError(OFF_MESSAGE.format(feature=feature))
