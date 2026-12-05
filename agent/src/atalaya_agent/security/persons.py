"""Detection of Spanish natural-person ids (DNI/NIE) in free text (SEC-41, docs/00 §3)."""

from __future__ import annotations

import re

# DNI: 8 digits + letter; NIE: X/Y/Z + 7 digits + letter. Separators allowed ("12.345.678-Z").
_PERSON_ID = re.compile(
    r"(?<![A-Z0-9])(?:[XYZ][\s.-]?\d{7}|\d{2}[\s.]?\d{3}[\s.]?\d{3})[\s-]?[A-Z](?![A-Z0-9])"
)


def contains_person_id(text: str) -> bool:
    """Shape only, no control letter check: a mistyped DNI is still personal data."""
    return bool(_PERSON_ID.search(text.upper()))
