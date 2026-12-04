"""Path of Building 2 share code encoding/decoding and export helpers."""

from __future__ import annotations

import base64
import zlib
from pathlib import Path


def encode_pob_code(xml_text: str) -> str:
    """Encode PoB2 XML into a standard Path of Building import/share code."""
    compressed = zlib.compress(xml_text.encode("utf-8"), level=9)
    return base64.urlsafe_b64encode(compressed).decode("ascii")


def decode_pob_code(code: str) -> str:
    """Decode a Path of Building import/share code back into XML."""
    cleaned = code.strip().replace("-", "+").replace("_", "/")
    padding = (-len(cleaned)) % 4
    cleaned += "=" * padding
    raw = base64.b64decode(cleaned)
    return zlib.decompress(raw).decode("utf-8")


def load_xml_or_code(source: str | Path) -> str:
    """Load PoB2 XML from a file path, raw XML string, or PoB share code."""
    text = str(source).strip()
    path = Path(text)
    if path.exists() and path.is_file():
        text = path.read_text(encoding="utf-8").strip()
    if text.startswith("<?xml") or text.startswith("<PathOfBuilding"):
        return text
    return decode_pob_code(text)
