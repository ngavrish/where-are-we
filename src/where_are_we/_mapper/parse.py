"""Parsing a source file as far as a parser can be given it."""

import ast

from where_are_we._mapper.walk import _slurp_source


def _parse_source(path: str) -> ast.Module | None:
    """`ast.parse` of as much of `path` as a parser can be given, or None.

    None is what every caller here already treats as "no names in this file",
    so nothing downstream changes shape.

    A file under the limit is parsed exactly as it always was, and a genuine
    syntax error in one still yields nothing: this does not go looking for
    names in code that does not compile. The retreat below is only ever tried
    on a file this package itself cut.
    """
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
    """Exclusive end offsets to retry a truncated source at, best first.

    The parser's own diagnosis comes first. When a cut lands inside a
    triple-quoted string, an open bracket or a continuation, `SyntaxError`
    names the line where that thing opened, so dropping that line and
    everything after it closes the grammar exactly, and does it in one attempt
    however many lines the unterminated thing swallowed.

    The last top-level `def` or `class` is the fallback, for a failure that
    carries no usable line number. Both are cheap, both are bounded, and a
    truncated file that neither rescues is one this package reports as cut and
    otherwise leaves alone.

    One shape is known not to recover: a module whose only `def` is on line 1
    with an unterminated triple-quoted string inside its body. The blamed line
    is that string's, retreating to it leaves the `def` with no body, and
    there is no earlier `def` or `class` to fall back to. The file is named as
    cut in the map, which is the guarantee that matters: a reader is told the
    map is short of that file rather than being left to assume it is complete.
    """
    collected = []
    lineno = getattr(exc, "lineno", None)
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
