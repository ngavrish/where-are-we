import codecs
import os

_BOMS = (
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)


def _mostly_printable(content: str, sample: int = 2048) -> bool:
    heading = content[:sample]
    if not heading:
        return True
    good = sum(1 for character in heading
               if (character in "\t\n\r") or (character.isprintable() and character != "\ufffd"))
    return good * 100 >= len(heading) * 97


def _decode(raw_text: bytes) -> str | None:
    for bom, encoding in _BOMS:
        if raw_text.startswith(bom):
            try:
                content = raw_text.decode(encoding, errors="replace")
            except (UnicodeDecodeError, LookupError):
                return None
            return content if _mostly_printable(content) else None
    return raw_text.decode("utf-8", errors="replace")


def _read_for_declarations(path: str) -> str | None:
    try:
        if os.path.getsize(path) > 2 * 1024 * 1024:
            return None
        with open(path, "rb") as handle:
            raw_text = handle.read()
    except OSError:
        return None
    body_text = _decode(raw_text)
    if body_text is None or "\x00" in body_text[:2048]:
        return None
    return body_text
