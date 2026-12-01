"""Wire the map into something that already runs, so nobody has to remember it.

git: post-checkout, post-merge and post-commit -- the three moments the tree
becomes something other than what the map describes. The command is the
cheap one: it exits immediately when the repository has not moved.

claude (alias agent): a SessionStart hook for Claude Code, and the same
command works as a task in any other harness -- it writes the brief into the
agent file, so the first turn of a session already knows where it is.

cursor, codex, gemini: those CLIs read their own conventions rather than a
SessionStart hook, so each gets a pointer written where it already looks
(a Cursor rule, an AGENTS.md/GEMINI.md block) plus an MCP server entry, so
the map is both read on the first turn and askable as a tool after that.
"""
import json
import os
import pathlib
import re
import stat

from where_are_we import mapper

# Top level, both ways round: `mapper` is the layer below this one and does
# not import back. This used to be four function-local imports, one per
# writer, because the facade re-exported the command line and the command
# line imported this module.
from where_are_we._mapper.walk import _PARSE_CACHE_FILE

_BLOCK_START = "<!-- where-are-we:start -->"
_BLOCK_END = "<!-- where-are-we:end -->"
_MCP_ARGS = ["--repo", ".", "--out", ".wawe", "--mcp"]

# The three moments the tree becomes something other than what the map says.
_GIT_HOOKS = ("post-checkout", "post-merge", "post-commit")

# The map `_ensure_map` writes for the three kinds that read one before they
# can point at it, in the order it writes them.
_MAP_FILES = ("framework_map.json", "framework_map.md", "framework_map_brief.md")


def _symlink_refusal(path: str, boundary: str) -> str | None:
    """None when it is safe to write `path`; otherwise the message to hand
    back instead of writing anything.

    Checks the target itself and every directory between it and `boundary`
    (the repository, or the home directory for the two files this writes
    under `~`). A symlink anywhere in that chain redirects the write to a
    file the caller never named -- following it is how a hook installer
    truncates something outside the repository it was pointed at.
    """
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
    """Write `data` to `path`, turning an unwritable directory (a read-only
    HOME, a full disk) into a message instead of a traceback. Returns "" on
    success."""
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(payload)
    except OSError as exc:
        return f"cannot write {path}: {exc}; nothing was written"
    return ""


def _ensure_map(repo: str) -> None:
    """Build the map into <repo>/.wawe if it is not there yet, same three
    files main() writes, and keep .wawe out of the repository's own history --
    an agent harness reads it, nobody commits it."""

    wawe_dir = os.path.join(repo, ".wawe")
    map_md = os.path.join(wawe_dir, "framework_map.md")
    # Created before the build: build() saves its parse cache into out_dir
    # itself, and only into a directory that already exists.
    os.makedirs(wawe_dir, exist_ok=True)
    if not os.path.exists(map_md):
        map_doc = mapper.redact(mapper.build(repo, out_dir=wawe_dir))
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
    """Replace the where-are-we block between markers, or append one.

    Whatever else is in the file -- a human's prose, another tool's block --
    stays. Returns (changed, error): `changed` lets a caller tell "installed"
    from "already installed"; `error` is non-empty (and `changed` is always
    False alongside it) when `path` cannot be written -- a symlink inside
    `boundary`, or an unwritable directory.
    """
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


def _load_json_conf(path: str, lookup_key: str) -> tuple[dict | None, str]:
    """Read a JSON config file this hook merges a `key` section into, or say
    why it can't be merged into.

    A missing file is the normal first run, not an error: it becomes {}. A
    file that exists but does not parse, or whose `key` is present and not
    an object, is left exactly as it is -- guessing what a broken file meant
    and overwriting it would lose whatever put it in that shape.
    """
    if not os.path.exists(path):
        return {}, ""
    try:
        with open(path, encoding="utf-8") as handle:
            conf = json.load(handle)
    except (OSError, ValueError):
        return None, f"{path} is not valid JSON; fix it or move it aside, nothing was written"
    if not isinstance(conf, dict) or not isinstance(conf.get(lookup_key, {}), dict):
        return None, f"{path} is not valid JSON; fix it or move it aside, nothing was written"
    return conf, ""


def _mcp_entry_changed(conf: dict) -> bool:
    map_entry = {"command": "where-are-we", "args": list(_MCP_ARGS)}
    return conf.get("mcpServers", {}).get("where-are-we") != map_entry


def _write_mcp_conf(path: str, conf: dict, boundary: str) -> str:
    """Add the where-are-we server to a Cursor/Gemini style mcpServers file,
    leaving any server already configured there untouched. Returns "" on
    success, or the message to hand back when `path` is a symlink inside
    `boundary` or its directory cannot be written."""
    invalid = _symlink_refusal(path, boundary)
    if invalid:
        return invalid
    conf.setdefault("mcpServers", {})["where-are-we"] = {
        "command": "where-are-we", "args": list(_MCP_ARGS)}
    return _write_file(path, json.dumps(conf, indent=2, ensure_ascii=False))


def _trigger_command(repo: str, product: str, collected: str, agent_file: str) -> str:
    """The line a hook runs: rebuild this repository's map, quietly, and never
    fail the thing that triggered it.

    The two kinds that install a command both need this and nothing else of
    what `install()` was given, so it is built once here and each of them is
    handed the line instead of the four values it was made from.
    """
    cmd = ["where-are-we", "--repo", repo]
    if product:
        cmd += ["--product", product]
    if collected:
        cmd += ["--out", collected]
    if agent_file:
        cmd += ["--agent-file", agent_file]
    return " ".join(cmd) + " --quiet || true"


def home_refusal(kind: str) -> str:
    """The refusal `install()` hands back when `kind` writes under `~` and
    HOME is not set, or "" when there is nothing to refuse.

    `os.path.expanduser` falls back to the passwd entry when HOME is unset,
    which is the *real* home of whoever is running this process and exactly
    wrong for a CI job or a sandboxed harness that never set it on purpose.
    The installer and the `--dry-run` preview ask the same question here, so
    a preview cannot advertise a path the real run refuses to touch.
    """
    if kind == "agent":
        kind = "claude"
    if kind in ("claude", "codex") and not os.environ.get("HOME"):
        return "HOME is not set; nothing was written"
    return ""


def targets(repo: str, kind: str, home: str | None = None) -> dict:
    """The files `kind` installs, by name, in the order they are written.

    Named rather than positional: an installer takes `targets(...)["mcp"]`,
    so adding a file to a kind cannot silently redirect one of its writes.
    """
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
    """Every file `install()` can write for `kind`, in the order it writes
    them: the map the three pointer kinds need first, then that kind's own
    files.

    One computation, used by the installers themselves and by `--dry-run`, so
    a preview names the files the real run touches and cannot drift from
    them. Whether a given file is then written depends on what is already in
    it: a target that already carries this tool's block is left alone.
    """
    if kind == "agent":
        kind = "claude"
    collected = []
    if kind in ("cursor", "codex", "gemini"):
        # These three point at a map, so they have to have one: `_ensure_map`
        # builds it when `framework_map.md` is not there, and writes the
        # .gitignore either way.
        wawe_dir = os.path.join(repo, ".wawe")
        if not os.path.exists(os.path.join(wawe_dir, "framework_map.md")):
            # A build leaves its parse cache in the directory it writes into.
            collected.append(os.path.join(wawe_dir, _PARSE_CACHE_FILE))
            collected += [os.path.join(wawe_dir, symbol_name) for symbol_name in _MAP_FILES]
        collected.append(os.path.join(wawe_dir, ".gitignore"))
    return collected + list(targets(repo, kind, home).values())


def _install_git(repo: str, text_line: str) -> str:
    """The three hooks are one unit: every target is checked before any is
    written, so a refusal names its reason with nothing installed, and a
    rerun after the cause is fixed installs the rest. Until 1.1.3 a refused
    third hook left the first two in place and said "installed: ..." first,
    which read as success while the map went stale on the first commit.
    """
    hooks_dir = os.path.join(repo, ".git", "hooks")
    if not os.path.isdir(hooks_dir):
        return f"{hooks_dir} does not exist -- is {repo} a git repository?"
    pending = []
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
    written = []
    for symbol_name, path, body_text in pending:
        err = _write_file(path, body_text)
        if err:
            prefix = f"installed: {', '.join(written)}; " if written else ""
            return prefix + err
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        written.append(symbol_name)
    return "installed: " + ", ".join(written)


def _install_claude(text_line: str, home: str) -> str:
    # No repository is involved in this one: the single file it writes is
    # under `home`.
    settings = targets("", "claude", home)["settings"]
    conf, error = _load_json_conf(settings, "hooks")
    if error:
        return error
    entry_list = conf.setdefault("hooks", {}).setdefault("SessionStart", [])
    if any("where-are-we" in heading.get("command", "")
           for element in entry_list for heading in element.get("hooks", [])):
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

    # A symlinked config is refused as a symlink, not as "not valid JSON":
    # the check comes before the read so the message names the real cause.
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

    # Both files are checked before either is written: a refused mcp.json
    # must not leave a fresh rule file behind, and the other way round.
    for path, changed in ((rule_path, changed_rule), (mcp_path, changed_mcp)):
        if changed:
            invalid = _symlink_refusal(path, repo)
            if invalid:
                return invalid
    if changed_rule:
        err = _write_file(rule_path, content)
        if err:
            return err
    if changed_mcp:
        err = _write_mcp_conf(mcp_path, conf, repo)
        if err:
            return err

    if changed_rule or changed_mcp:
        return f"installed: {rule_path}, {mcp_path}"
    return f"already installed in {rule_path} and {mcp_path}"


def _install_codex(repo: str, home: str) -> str:
    own = targets(repo, "codex", home)
    agents_path, toml_path = own["agents"], own["config"]
    map_path = os.path.join(repo, ".wawe", "framework_map.md")
    # Both targets checked before AGENTS.md is merged, so a refused toml does
    # not leave the markdown half installed.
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
    # Checked before the markdown block is merged, so a refused settings
    # file does not leave GEMINI.md half installed.
    for path, changed in ((md_path, True), (settings_path, changed_settings)):
        if changed:
            invalid = _symlink_refusal(path, repo)
            if invalid:
                return invalid

    changed_md, err = _merge_block(md_path, mapper.pointer(map_path), repo)
    if err:
        return err
    if changed_settings:
        err = _write_mcp_conf(settings_path, conf, repo)
        if err:
            return err

    if changed_md or changed_settings:
        return f"installed: {md_path}, {settings_path}"
    return f"already installed in {md_path} and {settings_path}"


def install(repo: str, kind: str, product: str, collected: str, agent_file: str,
            *, home: str | None = None) -> str:
    """Wire the map into something that already runs. See the module
    docstring for what each kind does; `home` overrides `~` so tests never
    touch a real home directory. Only cursor, codex and gemini pre-build the
    map into .wawe: git and claude already build into whatever --out the
    caller passed on their own first trigger, so a pre-build for them would
    be a second map in a different place."""
    if kind == "agent":
        kind = "claude"
    if home is None:
        # claude and codex write under ~, and a home this process only found
        # in the passwd entry is not one it was pointed at. `--dry-run` asks
        # the same function, so the preview refuses where the write refuses.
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
        if kind == "cursor":
            return _install_cursor(repo)
        if kind == "codex":
            return _install_codex(repo, home)
        return _install_gemini(repo)
    raise ValueError(f"unknown --install-hook kind: {kind}")
