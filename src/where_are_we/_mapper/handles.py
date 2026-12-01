"""The two pieces every `more:` handle is written with: a field encoded, a row cut."""

# Everything a handle field may carry as itself. Everything else is
# percent-encoded, so the field holds no space, no parenthesis and no `:`, and
# the parser regex a reader is given still finds the whole handle.
_FIELD_SAFE = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")


def _encode(content: str) -> str:
    """The question, exactly, as one handle field.

    Percent-encoded UTF-8, like a URL: `pre-commit` is `pre%2Dcommit` and
    `支払い処理` is its bytes. Lossless on purpose, and the reason is not
    tidiness. A slug of the words dropped their punctuation, so the handle on
    `ask("pre-commit")`'s tail re-asked the map about `pre` and `commit`, two
    different words with two different rankings, and handed back rows that
    were not the rows that answer left out. A word in a script this cannot
    spell in ASCII slugged to nothing at all.
    """
    collected = []
    for byte in (content or "").encode("utf-8"):
        char = chr(byte)
        collected.append(char if char in _FIELD_SAFE else f"%{byte:02X}")
    return "".join(collected) or "%20"


# What a row too long for the budget is marked with when it is cut, and the
# room that mark costs. The count is the row's whole length, so a reader can
# see how much was taken off and decide whether to ask again at a wider
# budget.
ROW_CUT = "… (row cut to fit; {} of {} characters)"


def _cut_row(heading: str, map_row: str, room: int, handle_at, offset: int,
             *, total: int) -> str:
    """The one row at `offset`, cut to `room`, with the marker and a handle
    past it.

    Every `more:` chain in this project continues a list by offset and stops
    at the first row that will not fit. `fit_indices` skips such a row and
    `_first_gap` puts the handle's offset back on it, so the handle the
    answer printed lands on exactly the row nothing can print, the next call
    refuses, and every row after it in that list is unreachable. Measured on
    this repository's own `--dead` at 900 characters before this existed: one
    row of 1501 characters stranded 25 of 39.

    So when nothing fits, the row itself is the answer, cut, marked, and the
    offset moves past it. A cut row counts as delivered: the reader has its
    beginning, knows exactly what was taken off, and the chain advances,
    which is the property the whole handle contract rests on. Better a row a
    reader can see the front of than a row no budget below its own length can
    ever reach.

    Nothing is forced past `room`: the shapes below are tried in order and
    the first that fits is printed. The tail outranks the head, because the
    tail is what carries the chain on and a head names a block the reader
    already asked for; and where even the handle will not fit, the count of
    what is left is printed without it, which is the line `_block_chunk`
    prints in the same corner. Under about the length of one handle there is
    no chain to have, and then this delivers the row and says so.
    """
    left = total - offset - 1
    plural = "" if left == 1 else "s"
    tails = []
    if left:
        # The handle first, then the count without it, which is the line
        # `_block_chunk` prints in the same corner: a reader told there is
        # more and not told how to get it has been handed a fact with
        # nothing behind it, but the count is still worth more than silence.
        tails.append(f"… {left} more line{plural} ({handle_at(offset + 1)})")
        tails.append(f"… {left} more line{plural}; no room for a handle")
    tails.append("")
    for tail in tails:
        for head_too in (True, False):
            above = f"{heading}\n" if head_too and heading else ""
            below = f"\n{tail}" if tail else ""
            mark = ROW_CUT.format(len(map_row), len(map_row))
            fits = room - len(above) - len(below) - len(mark)
            if fits >= 1:
                cut = map_row[:fits]
                return above + cut + ROW_CUT.format(len(cut), len(map_row)) + below
    return ""
