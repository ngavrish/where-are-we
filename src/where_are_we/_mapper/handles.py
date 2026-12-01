from collections.abc import Callable

_FIELD_SAFE = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")


def _encode(content: str) -> str:
    collected: list[str] = []
    for byte in (content or "").encode("utf-8"):
        char = chr(byte)
        collected.append(char if char in _FIELD_SAFE else f"%{byte:02X}")
    return "".join(collected) or "%20"


ROW_CUT = "… (row cut to fit; {} of {} characters)"


def _cut_row(heading: str, map_row: str, room: int, handle_at: Callable[[int], str], offset: int,
             *, total: int) -> str:
    left = total - offset - 1
    plural = "" if left == 1 else "s"
    tails: list[str] = []
    if left:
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
