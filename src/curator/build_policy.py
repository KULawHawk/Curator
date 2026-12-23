"""Features switched off in this build.

These are constants on purpose. No setting, environment variable or command
line option reads or changes them; turning one on takes a reviewed code change.
"""

from __future__ import annotations

NETWORK_FEATURES: bool = False
"""Google Drive and the online music lookup."""

CLAUDE_CONNECTION: bool = False
"""``curator-mcp``. Its answers contain file names and paths."""

SHARED_DESTINATIONS: bool = False
"""Moving or copying into a source marked ``public`` or ``team``.

Removing metadata makes a second file, so the uncleaned one would be shared too.
"""

OFF_MESSAGE = "{feature} is off in this build of Curator."


class FeatureOffError(RuntimeError):
    """A switched-off feature was asked to run."""


def require_network(feature: str) -> None:
    """Raise :class:`FeatureOffError` unless network features are built in."""
    if not NETWORK_FEATURES:
        raise FeatureOffError(OFF_MESSAGE.format(feature=feature))


HOLD: bool = True
"""While on, Curator does not list, open, hash or index any file, anywhere.

Turning it off is a new reviewed version, made only after the owner says so.
"""

HOLD_MESSAGE = "Hold in force: this build does not read any files. Nothing was read."
