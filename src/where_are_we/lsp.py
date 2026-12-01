
from __future__ import annotations

import json
import os
import pathlib
import re
import sys
from typing import TYPE_CHECKING, BinaryIO, TextIO
from urllib.parse import unquote, urlparse

from where_are_we import mapper
from where_are_we.model import SURVIVABLE_FAILURES, load_json, parse_json

if TYPE_CHECKING:
    from where_are_we.model import JsonObject, JsonValue

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HIT = re.compile(r"^- `(?P<name>.+)` \u2014 (?P<where>.+)$")

_ERR_METHOD_NOT_FOUND = -32601
_ERR_INVALID_PARAMS = -32602
_ERR_INTERNAL = -32603


class _BadParams(Exception):
    ...


def _uri_to_path(uri: str) -> str:
    return unquote(urlparse(uri).path)


def _identifier_at(text_line: str, character: int) -> str:
    for map_doc in _IDENT.finditer(text_line):
        if map_doc.start() <= character < map_doc.end():
            return map_doc.group(0)
    return ""


def _object_or_empty(json_value: JsonValue) -> JsonObject:
    if isinstance(json_value, dict):
        return json_value
    return {}


def _integer_or_zero(json_value: JsonValue) -> int:
    if isinstance(json_value, int):
        return json_value
    return 0


def _split_where(where: str) -> tuple[str, int] | None:
    path, sep, text_line = where.rpartition(":")
    if not sep or not text_line.isdigit():
        return None
    return path, int(text_line)


def _location(path: str, text_line: int, repo: str) -> JsonObject:
    abspath = os.path.abspath(os.path.join(repo, path))
    pos: JsonObject = {"line": max(text_line - 1, 0), "character": 0}
    uri = pathlib.Path(abspath).as_uri()
    return {"uri": uri, "range": {"start": pos, "end": pos}}


def _definition(map_path: str, repo: str, request_params: JsonObject) -> list[JsonValue]:
    text_doc = _object_or_empty(request_params.get("textDocument"))
    position = _object_or_empty(request_params.get("position"))
    document_uri = text_doc.get("uri", "")
    path = _uri_to_path(document_uri if isinstance(document_uri, str) else "")
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return []
    line_no = _integer_or_zero(position.get("line", 0))
    if not (0 <= line_no < len(lines)):
        return []
    character = _identifier_at(lines[line_no], _integer_or_zero(position.get("character", 0)))
    if not character:
        return []
    hits = mapper.definitions_for(map_path, [character.lower()])
    locations: list[JsonValue] = []
    for matched in hits:
        matches = _HIT.match(matched)
        if not matches:
            continue
        split = _split_where(matches.group("where"))
        if split:
            locations.append(_location(split[0], split[1], repo))
    return locations


def _workspace_symbols(json_path: str, repo: str, request_params: JsonObject) -> list[JsonValue]:
    query = str(request_params.get("query") or "").lower()
    try:
        with open(json_path, encoding="utf-8") as handle:
            payload = load_json(handle)
    except (OSError, ValueError):
        return []
    defs = _object_or_empty(_object_or_empty(payload).get("definitions"))
    names = sorted(number for number in defs if query in number.lower())
    collected: list[JsonValue] = []
    for symbol_name in names[:100]:
        where = defs[symbol_name]
        split = _split_where(where) if isinstance(where, str) else None
        if not split:
            continue
        collected.append({"name": symbol_name, "kind": 12,
                    "location": _location(split[0], split[1], repo)})
    return collected


def _read_message(stream: BinaryIO) -> JsonValue:
    headers: dict[bytes, bytes] = {}
    while True:
        text_line = stream.readline()
        if not text_line:
            return None
        text_line = text_line.rstrip(b"\r\n")
        if text_line == b"":
            break
        lookup_key, sep, entry_value = text_line.partition(b":")
        if sep:
            headers[lookup_key.strip().lower()] = entry_value.strip()
    try:
        length = int(headers.get(b"content-length", b"0"))
    except ValueError:
        return None
    if length <= 0:
        return None
    body_text = stream.read(length)
    if len(body_text) < length:
        return None
    try:
        message = parse_json(body_text.decode("utf-8"))
    except ValueError:
        return None
    return message


def _write_message(json_object: JsonObject) -> None:
    body_text = json.dumps(json_object).encode("utf-8")
    stdout_buffer: BinaryIO = sys.stdout.buffer
    stdout_buffer.write(b"Content-Length: %d\r\n\r\n%s" % (len(body_text), body_text))
    stdout_buffer.flush()


def _reply_error(code: int, message: str, ident: JsonValue) -> None:
    _write_message({"jsonrpc": "2.0", "id": ident,
                    "error": {"code": code, "message": message}})


def _object_params(request_params: JsonValue) -> JsonObject:
    if not isinstance(request_params, dict):
        raise _BadParams("params must be an object")
    return request_params


def _dispatch(map_path: str, json_path: str, repo: str,
              method: JsonValue, *, ident: JsonValue, request_params: JsonValue) -> bool | None:
    if method == "initialize":
        _write_message({"jsonrpc": "2.0", "id": ident, "result": {
            "capabilities": {"definitionProvider": True,
                             "workspaceSymbolProvider": True},
            "serverInfo": {"name": "where-are-we"}}})
        return None
    if method == "initialized":
        return None
    if method == "textDocument/definition":
        outcome = _definition(map_path, repo, _object_params(request_params))
        _write_message({"jsonrpc": "2.0", "id": ident, "result": outcome})
    elif method == "workspace/symbol":
        outcome = _workspace_symbols(json_path, repo, _object_params(request_params))
        _write_message({"jsonrpc": "2.0", "id": ident, "result": outcome})
    elif method == "shutdown":
        _write_message({"jsonrpc": "2.0", "id": ident, "result": None})
    elif method == "exit":
        return True
    elif ident is not None:
        _write_message({"jsonrpc": "2.0", "id": ident, "error": {
            "code": _ERR_METHOD_NOT_FOUND,
            "message": f"method not found: {method}"}})
    return None


def serve(out_dir: str, repo: str) -> int:
    map_path = os.path.join(out_dir, "framework_map.md")
    json_path = os.path.join(out_dir, "framework_map.json")
    stdin: BinaryIO = sys.stdin.buffer
    stdout: TextIO = sys.stdout

    try:
        while True:
            message = _read_message(stdin)
            if message is None:
                return 0
            if not isinstance(message, dict):
                continue
            method = message.get("method")
            ident = message.get("id")
            params_section = message.get("params")
            if params_section is None:
                params_section = {}
            try:
                if _dispatch(map_path, json_path, repo, method,
                             ident=ident, request_params=params_section):
                    return 0
            except _BadParams as exc:
                _reply_error(_ERR_INVALID_PARAMS, str(exc), ident)
            except BrokenPipeError:
                raise
            except SURVIVABLE_FAILURES as exc:
                _reply_error(_ERR_INTERNAL, str(exc), ident)
    except BrokenPipeError:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, stdout.fileno())
        os.close(devnull)
        return 0
