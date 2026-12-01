import codecs
import os

# A byte order mark is the only thing in a source file that says which of
# these it is; without one, UTF-8 is the right guess and always was.
_BOMS = (
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)


def _mostly_printable(content: str, sample: int = 2048) -> bool:
    """Is this decoded text, or a binary file that happened to start FF FE?

    The NUL test cannot answer that once a byte order mark has been honoured:
    UTF-16 decodes any even number of bytes into something, and four kilobytes
    of random bytes came back as mojibake that was then indexed as source. So
    the decoded characters are counted instead. A replacement character is
    what `errors="replace"` leaves where the bytes were not valid, and an
    unassigned or private-use code point is what random bytes decode to, so
    neither counts as printable here even though `str.isprintable` says the
    first one is.

    The gap is narrower than it looks, which is why the threshold is where it
    is. Measured: four kilobytes of random bytes behind an FF FE mark scores
    83.8 to 85.4 per cent over six seeds, because most of the UTF-16 plane is
    assigned and decodes to a real character. UTF-16, UTF-16BE, UTF-32 and
    UTF-8-sig files of ASCII source and of mixed-script prose (Greek,
    Cyrillic, Japanese, Korean, Arabic, accented Latin) all score 100. The
    gate is 97 per cent: twelve points clear of the noise and three points of
    slack for a real file with something odd in it.
    """
    heading = content[:sample]
    if not heading:
        return True
    good = sum(1 for character in heading
               if (character in "\t\n\r") or (character.isprintable() and character != "\ufffd"))
    return good * 100 >= len(heading) * 97


def _decode(raw_text: bytes) -> str | None:
    """This file's bytes as text, or None if it is not text at all.

    UTF-16 source is half NUL bytes, so reading it as UTF-8 and then calling
    any file with a NUL in its first 2 KB binary made every UTF-16 file
    invisible: no names, no lines, and not even a count of what was skipped,
    so `ask` reported a reach it did not have. Sniffing the byte order mark
    first decodes those files properly and leaves the NUL test to do its real
    job, which is rejecting compiled output.

    The mark is not proof on its own: a compiled file whose first two bytes
    happen to be FF FE decodes into mojibake rather than failing, and the NUL
    test can no longer catch it because the NULs were the encoding. Anything
    reached through a mark has to read as text as well.
    """
    for bom, encoding in _BOMS:
        if raw_text.startswith(bom):
            try:
                content = raw_text.decode(encoding, errors="replace")
            except (UnicodeDecodeError, LookupError):
                return None
            return content if _mostly_printable(content) else None
    return raw_text.decode("utf-8", errors="replace")


def _read_for_declarations(path: str) -> str | None:
    """This file's text, or None for anything too large or not text.

    Shared by `index_declarations` and `declarations_in` so the size cap and
    the binary sniff are one rule, not two that can drift apart.
    """
    try:
        if os.path.getsize(path) > 2 * 1024 * 1024:
            return None  # a generated bundle is names nobody asks about, by the ton
        with open(path, "rb") as handle:
            raw_text = handle.read()
    except OSError:
        return None
    body_text = _decode(raw_text)
    if body_text is None or "\x00" in body_text[:2048]:
        return None  # binary
    return body_text
