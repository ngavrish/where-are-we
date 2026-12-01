
import ast

from where_are_we._mapper.walk import _slurp_source


def _parse_source(path: str) -> ast.Module | None:
    source_text, was_cut = _slurp_source(path)
    if not source_text:
        return None
    try:
        return ast.parse(source_text)
    except (SyntaxError, ValueError) as exc:
        if not was_cut:
            return None
        blamed = exc
    for cut in _retreats(source_text, blamed):
        try:
            return ast.parse(source_text[:cut])
        except (SyntaxError, ValueError):
            continue
    return None


def _retreats(source_text: str, exc: BaseException) -> list[int]:
    collected = []
    lineno = exc.lineno if isinstance(exc, SyntaxError) else None
    if isinstance(lineno, int) and lineno > 1:
        location, ok = 0, True
        for _ in range(lineno - 1):
            following = source_text.find("\n", location)
            if following < 0:
                ok = False
                break
            location = following + 1
        if ok and location > 0:
            collected.append(location)
    for boundary in (source_text.rfind("\ndef "), source_text.rfind("\nclass ")):
        if boundary > 0 and boundary + 1 not in collected:
            collected.append(boundary + 1)
    return collected
