import json
import os
import pathlib
import re
import stat

from where_are_we import mapper
from where_are_we._mapper.walk import _PARSE_CACHE_FILE
from where_are_we.model import JsonObject, JsonValue

_BLOCK_START = "<!-- where-are-we:start -->"
_BLOCK_END = "<!-- where-are-we:end -->"
_MCP_ARGS = ["--repo", ".", "--out", ".wawe", "--mcp"]

_GIT_HOOKS = ("post-checkout", "post-merge", "post-commit")

_MAP_FILES = ("framework_map.json", "framework_map.md", "framework_map_brief.md")


def _symlink_refusal(path: str, boundary: str) -> str | None:
    boundary = os.path.abspath(boundary)
    check = os.path.abspath(path)
    while True:
        if os.path.islink(check):
            return f"{check} is a symlink; nothing was written"
        if check == boundary:
            return None
        parent = os.path.dirname(check)
        if parent == check:
            return None
        check = parent


def _write_file(path: str, payload: str) -> str:
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(payload)
    except OSError as exc:
        return f"cannot write {path}: {exc}; nothing was written"
    return ""


def _ensure_map(repo: str) -> None:

    wawe_dir = os.path.join(repo, ".wawe")
    map_md = os.path.join(wawe_dir, "framework_map.md")
    os.makedirs(wawe_dir, exist_ok=True)
    if not os.path.exists(map_md):
        map_doc = mapper.redact_document(mapper.build(repo, out_dir=wawe_dir))
        map_doc["fingerprint"] = mapper.fingerprint(repo)
        content = {"framework_map.json": json.dumps(map_doc, indent=2),
                "framework_map.md": mapper.digest(map_doc),
                "framework_map_brief.md": mapper.brief(map_doc)}
        for symbol_name in _MAP_FILES:
            with open(os.path.join(wawe_dir, symbol_name), "w", encoding="utf-8") as handle:
                handle.write(content[symbol_name])
    with open(os.path.join(wawe_dir, ".gitignore"), "w", encoding="utf-8") as handle:
        handle.write("*\n")


def _merge_block(path: str, block_body: str, boundary: str) -> tuple[bool, str]:
    block = f"{_BLOCK_START}\n{block_body}{_BLOCK_END}\n"
    try:
        with open(path, encoding="utf-8") as handle:
            current = handle.read()
    except OSError:
        current = ""
    if _BLOCK_START in current and _BLOCK_END in current:
        new = re.sub(re.escape(_BLOCK_START) + r".*?" + re.escape(_BLOCK_END),
                     block.rstrip("\n"), current, flags=re.DOTALL)
    else:
        new = (current.rstrip() + "\n\n" if current.strip() else "") + block
    if new == current:
        return False, ""
    invalid = _symlink_refusal(path, boundary)
    if invalid:
        return False, invalid
    err = _write_file(path, new)
    if err:
        return False, err
    return True, ""


def _load_json_conf(path: str, lookup_key: str) -> tuple[JsonObject, str]:
    if not os.path.exists(path):
        return {}, ""
    invalid_json = f"{path} is not valid JSON; fix it or move it aside, nothing was written"
    try:
        with open(path, encoding="utf-8") as handle:
            conf: JsonValue = json.load(handle)
    except (OSError, ValueError):
        return {}, invalid_json
    if not isinstance(conf, dict) or not isinstance(conf.get(lookup_key, {}), dict):
        return {}, invalid_json
    return conf, ""


def _object_at(conf: JsonObject, section_name: str) -> JsonObject:
    existing = conf.get(section_name)
    if isinstance(existing, dict):
        return existing
    created: JsonObject = {}
    conf[section_name] = created
    return created


def _list_at(conf: JsonObject, section_name: str) -> list[JsonValue]:
    existing = conf.get(section_name)
    if isinstance(existing, list):
        return existing
    created: list[JsonValue] = []
    conf[section_name] = created
    return created


def _mcp_entry() -> JsonObject:
    return {"command": "where-are-we", "args": list(_MCP_ARGS)}


def _mcp_entry_changed(conf: JsonObject) -> bool:
    servers = conf.get("mcpServers", {})
    installed = servers.get("where-are-we") if isinstance(servers, dict) else None
    return installed != _mcp_entry()


def _write_mcp_conf(path: str, conf: JsonObject, boundary: str) -> str:
    invalid = _symlink_refusal(path, boundary)
    if invalid:
        return invalid
    _object_at(conf, "mcpServers")["where-are-we"] = _mcp_entry()
    return _write_file(path, json.dumps(conf, indent=2, ensure_ascii=False))


def _trigger_command(repo: str, product: str, collected: str, agent_file: str) -> str:
    cmd = ["where-are-we", "--repo", repo]
    if product:
        cmd += ["--product", product]
    if collected:
        cmd += ["--out", collected]
    if agent_file:
        cmd += ["--agent-file", agent_file]
    return " ".join(cmd) + " --quiet || true"


def home_refusal(kind: str) -> str:
    if kind == "agent":
        kind = "claude"
    if kind in ("claude", "codex") and not os.environ.get("HOME"):
        return "HOME is not set; nothing was written"
    return ""


def targets(repo: str, kind: str, home: str | None = None) -> dict[str, str]:
    if kind == "agent":
        kind = "claude"
    if home is None:
        home = os.path.expanduser("~")
    if kind == "git":
        hooks_dir = os.path.join(repo, ".git", "hooks")
        return {symbol_name: os.path.join(hooks_dir, symbol_name) for symbol_name in _GIT_HOOKS}
    if kind == "claude":
        return {"settings": os.path.join(home, ".claude", "settings.json")}
    if kind == "cursor":
        return {"rule": os.path.join(repo, ".cursor", "rules", "where-are-we.mdc"),
                "mcp": os.path.join(repo, ".cursor", "mcp.json")}
    if kind == "codex":
        return {"agents": os.path.join(repo, "AGENTS.md"),
                "config": os.path.join(home, ".codex", "config.toml")}
    if kind == "gemini":
        return {"md": os.path.join(repo, "GEMINI.md"),
                "settings": os.path.join(repo, ".gemini", "settings.json")}
    raise ValueError(f"unknown --install-hook kind: {kind}")


def paths(repo: str, kind: str, home: str | None = None) -> list[str]:
    if kind == "agent":
        kind = "claude"
    collected: list[str] = []
    if kind in ("cursor", "codex", "gemini"):
        wawe_dir = os.path.join(repo, ".wawe")
        if not os.path.exists(os.path.join(wawe_dir, "framework_map.md")):
            collected.append(os.path.join(wawe_dir, _PARSE_CACHE_FILE))
            collected += [os.path.join(wawe_dir, symbol_name) for symbol_name in _MAP_FILES]
        collected.append(os.path.join(wawe_dir, ".gitignore"))
    return collected + list(targets(repo, kind, home).values())


def _install_git(repo: str, text_line: str) -> str:
    hooks_dir = os.path.join(repo, ".git", "hooks")
    if not os.path.isdir(hooks_dir):
        return f"{hooks_dir} does not exist -- is {repo} a git repository?"
    pending: list[tuple[str, str, str]] = []
    for symbol_name, path in targets(repo, "git").items():
        body_text = ""
        if os.path.exists(path):
            try:
                body_text = pathlib.Path(path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                body_text = ""
            if "where-are-we" in body_text:
                continue
        invalid = _symlink_refusal(path, repo)
        if invalid:
            return invalid
        if not body_text.strip():
            body_text = "#!/bin/sh\n"
        body_text = body_text.rstrip("\n") + f"\n\n# keep the map in step with the tree\n{text_line}\n"
        pending.append((symbol_name, path, body_text))
    if not pending:
        return "already installed"
    written: list[str] = []
    for symbol_name, path, body_text in pending:
        err = _write_file(path, body_text)
        if err:
            prefix = f"installed: {', '.join(written)}; " if written else ""
            return prefix + err
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        written.append(symbol_name)
    return "installed: " + ", ".join(written)


def _runs_where_are_we(element: JsonValue) -> bool:
    if not isinstance(element, dict):
        return False
    commands = element.get("hooks", [])
    return isinstance(commands, list) and any(
        isinstance(heading, dict) and "where-are-we" in str(heading.get("command", ""))
        for heading in commands)


def _install_claude(text_line: str, home: str) -> str:
    settings = targets("", "claude", home)["settings"]
    conf, error = _load_json_conf(settings, "hooks")
    if error:
        return error
    entry_list = _list_at(_object_at(conf, "hooks"), "SessionStart")
    if any(_runs_where_are_we(element) for element in entry_list):
        return f"already installed in {settings}"
    entry_list.append({"hooks": [{"type": "command", "command": text_line}]})
    invalid = _symlink_refusal(settings, home)
    if invalid:
        return invalid
    err = _write_file(settings, json.dumps(conf, indent=2, ensure_ascii=False))
    if err:
        return err
    return f"installed in {settings} (SessionStart)"


def _install_cursor(repo: str) -> str:
    own = targets(repo, "cursor")
    rule_path, mcp_path = own["rule"], own["mcp"]
    map_path = os.path.join(repo, ".wawe", "framework_map.md")

    invalid = _symlink_refusal(mcp_path, repo)
    if invalid:
        return invalid
    conf, error = _load_json_conf(mcp_path, "mcpServers")
    if error:
        return error

    content = ("---\n"
               "description: the repository map\n"
               "alwaysApply: true\n"
               "---\n"
               + mapper.pointer(map_path))
    try:
        with open(rule_path, encoding="utf-8") as handle:
            current = handle.read()
    except OSError:
        current = None
    changed_rule = current != content
    changed_mcp = _mcp_entry_changed(conf)

    for path, changed in ((rule_path, changed_rule), (mcp_path, changed_mcp)):
        if changed:
            invalid = _symlink_refusal(path, repo)
            if invalid:
                return invalid
    err = _write_file(rule_path, content) if changed_rule else ""
    err = err or (_write_mcp_conf(mcp_path, conf, repo) if changed_mcp else "")
    if err:
        return err

    if changed_rule or changed_mcp:
        return f"installed: {rule_path}, {mcp_path}"
    return f"already installed in {rule_path} and {mcp_path}"


def _install_codex(repo: str, home: str) -> str:
    own = targets(repo, "codex", home)
    agents_path, toml_path = own["agents"], own["config"]
    map_path = os.path.join(repo, ".wawe", "framework_map.md")
    for path, boundary in ((agents_path, repo), (toml_path, home)):
        invalid = _symlink_refusal(path, boundary)
        if invalid:
            return invalid
    changed_agents, err = _merge_block(agents_path, mapper.pointer(map_path), repo)
    if err:
        return err

    try:
        with open(toml_path, encoding="utf-8") as handle:
            current = handle.read()
    except OSError:
        current = ""
    changed_toml = "[mcp_servers.where-are-we]" not in current
    if changed_toml:
        section = ('[mcp_servers.where-are-we]\n'
                   'command = "where-are-we"\n'
                   'args = ["--repo", ".", "--out", ".wawe", "--mcp"]\n')
        new = (current.rstrip("\n") + "\n\n" if current.strip() else "") + section
        invalid = _symlink_refusal(toml_path, home)
        if invalid:
            return invalid
        err = _write_file(toml_path, new)
        if err:
            return err

    if changed_agents or changed_toml:
        return f"installed: {agents_path}, {toml_path}"
    return f"already installed in {agents_path} and {toml_path}"


def _install_gemini(repo: str) -> str:
    own = targets(repo, "gemini")
    md_path, settings_path = own["md"], own["settings"]
    map_path = os.path.join(repo, ".wawe", "framework_map.md")

    invalid = _symlink_refusal(settings_path, repo)
    if invalid:
        return invalid
    conf, error = _load_json_conf(settings_path, "mcpServers")
    if error:
        return error
    changed_settings = _mcp_entry_changed(conf)
    for path, changed in ((md_path, True), (settings_path, changed_settings)):
        if changed:
            invalid = _symlink_refusal(path, repo)
            if invalid:
                return invalid

    changed_md, err = _merge_block(md_path, mapper.pointer(map_path), repo)
    err = err or (_write_mcp_conf(settings_path, conf, repo) if changed_settings else "")
    if err:
        return err

    if changed_md or changed_settings:
        return f"installed: {md_path}, {settings_path}"
    return f"already installed in {md_path} and {settings_path}"


def install(repo: str, kind: str, product: str, collected: str, agent_file: str,
            *, home: str | None = None) -> str:
    if kind == "agent":
        kind = "claude"
    if home is None:
        refusal = home_refusal(kind)
        if refusal:
            return refusal
        home = os.path.expanduser("~")

    if kind == "git":
        return _install_git(repo, _trigger_command(repo, product, collected, agent_file))
    if kind == "claude":
        return _install_claude(_trigger_command(repo, product, collected, agent_file), home)
    if kind in ("cursor", "codex", "gemini"):
        _ensure_map(repo)
        if kind == "codex":
            return _install_codex(repo, home)
        return _install_cursor(repo) if kind == "cursor" else _install_gemini(repo)
    raise ValueError(f"unknown --install-hook kind: {kind}")
