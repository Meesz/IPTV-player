"""Keep provider and user text literal: Qt treats anything that looks like markup as rich text.

Labels set ``Qt.TextFormat.PlainText``; this covers the places without such a setting.
"""

from PyQt6.QtCore import Qt


def literal(text: str) -> str:
    """``text`` for a tooltip or static message box, shown exactly as written."""
    # Both functions are missing from the PyQt6 stubs.
    if not Qt.mightBeRichText(text):  # type: ignore[attr-defined]
        return text
    return Qt.convertFromPlainText(text, Qt.WhiteSpaceMode.WhiteSpaceNormal)  # type: ignore[attr-defined]
