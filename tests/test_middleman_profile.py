"""
#063 MM1 step 2: the middle-man's engine profiles in src/engine_profiles.py: Claude's app-owned
settings file and environment, AGY's home, and `write_agy_agent_home`'s new `deny` argument (which,
left at its default, must write exactly what it wrote before).

Everything runs on temp folders; no real login, profile or %LOCALAPPDATA% is touched.
Run: python -m pytest tests/test_middleman_profile.py
"""

import dataclasses
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src import engine_profiles
from src.config import EngineConfig
from src.engine_profiles import (
    agy_screenshot_grant,
    claude_middleman_settings_path,
    claude_rule_path,
    middleman_claude_settings,
    middleman_profile_dir,
    prepare_agy_worker_profile,
    prepare_middleman_agy_profile,
    prepare_middleman_claude_profile,
    worker_profile_dir,
    write_agy_agent_home,
)
from src.middleman.access import DeniedPath, ReadAccess

ON_WINDOWS = os.name == "nt"


@pytest.fixture
def config(tmp_path):
    return dataclasses.replace(
        EngineConfig(),
        profiles_dir=str(tmp_path / "engines"),
        workspace_dir=str(tmp_path / "agy-workspace"),
    )


def load(path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def sample_access(base: Path) -> ReadAccess:
    repo = base / "work" / "repo"
    docs = base / "work" / "docs"
    return ReadAccess(
        roots=(str(repo), str(docs)),
        denied=(
            DeniedPath(str(repo / ".env"), False),
            DeniedPath(str(repo / "secrets"), True),
            DeniedPath(str(docs / "keys" / "server.pem"), False),
        ),
    )


def all_strings(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from all_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from all_strings(item)
    elif isinstance(value, str):
        yield value


# ---- the folder ----------------------------------------------------------------------------------


@pytest.mark.medium
def test_the_profile_folder_is_per_engine_and_instance_under_the_profiles_folder(config):
    # Finding F13: one folder per middle-man process; the app's is `app`.
    assert middleman_profile_dir(config, "claude") == os.path.join(config.profiles_dir, "middleman", "claude", "app")
    assert middleman_profile_dir(config, "agy") == os.path.join(config.profiles_dir, "middleman", "agy", "app")
    assert middleman_profile_dir(config, "claude", "app") == middleman_profile_dir(config, "claude")
    assert claude_middleman_settings_path(config) == os.path.join(
        config.profiles_dir, "middleman", "claude", "app", "settings.json")


@pytest.mark.medium
def test_two_instances_write_to_different_folders(config, tmp_path):
    access = sample_access(tmp_path)
    other = ReadAccess(roots=(str(tmp_path / "work" / "other"),))
    prepare_middleman_claude_profile(config, access)
    prepare_middleman_claude_profile(config, other, "smoke-123")
    assert claude_middleman_settings_path(config, "smoke-123") == os.path.join(
        config.profiles_dir, "middleman", "claude", "smoke-123", "settings.json")
    assert claude_middleman_settings_path(config, "smoke-123") != claude_middleman_settings_path(config)
    assert load(claude_middleman_settings_path(config)) == middleman_claude_settings(access)
    assert load(claude_middleman_settings_path(config, "smoke-123")) == middleman_claude_settings(other)
    prepare_middleman_agy_profile(config, access)
    prepare_middleman_agy_profile(config, other, "smoke-123")
    agy = Path(middleman_profile_dir(config, "agy")) / ".gemini" / "antigravity-cli" / "settings.json"
    agy_other = Path(middleman_profile_dir(config, "agy", "smoke-123")) / ".gemini" / "antigravity-cli" / "settings.json"
    assert agy != agy_other
    assert load(agy)["permissions"]["allow"] != load(agy_other)["permissions"]["allow"]


@pytest.mark.medium
@pytest.mark.parametrize("bad", ["", "..", "a/b", "a\\b", "a b", "a.b", "app\n", "../x", "smoke:1", None, 7])
def test_a_bad_instance_name_is_refused(config, tmp_path, bad):
    with pytest.raises(ValueError, match="instance"):
        middleman_profile_dir(config, "claude", bad)
    with pytest.raises(ValueError):
        claude_middleman_settings_path(config, bad)
    with pytest.raises(ValueError):
        prepare_middleman_claude_profile(config, sample_access(tmp_path), bad)
    with pytest.raises(ValueError):
        prepare_middleman_agy_profile(config, sample_access(tmp_path), bad)
    assert not os.path.exists(os.path.join(config.profiles_dir, "middleman"))


@pytest.mark.medium
@pytest.mark.parametrize("good", ["app", "smoke-4242", "a_b-C9"])
def test_an_instance_name_of_letters_digits_dash_and_underscore_is_accepted(config, good):
    assert middleman_profile_dir(config, "agy", good).endswith(os.path.join("agy", good))


# ---- Claude: the settings ------------------------------------------------------------------------


@pytest.mark.medium
def test_the_exact_settings_for_a_small_read_access(tmp_path):
    access = sample_access(tmp_path)
    repo, docs = (claude_rule_path(r) for r in access.roots)
    assert middleman_claude_settings(access) == {
        "permissions": {
            "defaultMode": "dontAsk",
            "allow": [f"Read({repo}/**)", f"Read({docs}/**)", "WebSearch", "WebFetch"],
            "deny": [
                f"Read({claude_rule_path(str(tmp_path / 'work' / 'repo' / '.env'))})",
                f"Read({claude_rule_path(str(tmp_path / 'work' / 'repo' / 'secrets'))}/**)",
                f"Read({claude_rule_path(str(tmp_path / 'work' / 'docs' / 'keys' / 'server.pem'))})",
            ],
        },
        "autoMemoryEnabled": False,
    }


@pytest.mark.skipif(not ON_WINDOWS, reason="the literal rule form below is the Windows one")
def test_the_rule_form_is_claudes_double_slash_path():
    access = ReadAccess(
        roots=(r"C:\Projects\Automation\app",),
        denied=(DeniedPath(r"C:\Projects\Automation\app\.env", False),
                DeniedPath(r"C:\Projects\Automation\app\.git", True)),
    )
    assert middleman_claude_settings(access)["permissions"] == {
        "defaultMode": "dontAsk",
        "allow": ["Read(//c/Projects/Automation/app/**)", "WebSearch", "WebFetch"],
        "deny": ["Read(//c/Projects/Automation/app/.env)", "Read(//c/Projects/Automation/app/.git/**)"],
    }


@pytest.mark.medium
def test_the_settings_carry_no_write_or_shell_rule_and_no_hook(tmp_path):
    settings = middleman_claude_settings(sample_access(tmp_path))
    assert "hooks" not in settings
    rules = settings["permissions"]["allow"] + settings["permissions"]["deny"]
    assert rules and all(rule.startswith("Read(") or rule in ("WebSearch", "WebFetch") for rule in rules)
    text = json.dumps(settings)
    for word in ("Edit", "Write", "Bash", "PowerShell", "hook", "mcp__"):
        assert word not in text
    assert set(settings) == {"permissions", "autoMemoryEnabled"}
    assert set(settings["permissions"]) == {"defaultMode", "allow", "deny"}


@pytest.mark.medium
def test_the_only_allow_rules_are_the_roots_and_web_tools(tmp_path):
    access = sample_access(tmp_path)
    allow = middleman_claude_settings(access)["permissions"]["allow"]
    assert allow[-2:] == ["WebSearch", "WebFetch"]
    roots = allow[:-2]
    assert len(roots) == len(access.roots) and all(rule.endswith("/**)") for rule in roots)


def test_without_roots_only_web_tools_are_allowed():
    settings = middleman_claude_settings(ReadAccess())
    assert settings["permissions"] == {"defaultMode": "dontAsk", "allow": ["WebSearch", "WebFetch"], "deny": []}
    assert settings["autoMemoryEnabled"] is False


@pytest.mark.medium
def test_claude_settings_allow_websearch_and_webfetch_and_nothing_broader(tmp_path):
    settings = middleman_claude_settings(sample_access(tmp_path))
    allow = settings["permissions"]["allow"]
    assert "WebSearch" in allow and "WebFetch" in allow
    for rule in allow:
        assert not rule.startswith("WebSearch(")
        assert not rule.startswith("WebFetch(")
        assert not rule.startswith(("Bash", "Edit", "Write", "PowerShell"))


@pytest.mark.medium
def test_a_denied_file_and_a_denied_folder_get_different_rules(tmp_path):
    repo = tmp_path / "work" / "repo"
    access = ReadAccess(roots=(str(repo),), denied=(DeniedPath(str(repo / "a"), False),
                                                     DeniedPath(str(repo / "b"), True)))
    deny = middleman_claude_settings(access)["permissions"]["deny"]
    assert deny == [f"Read({claude_rule_path(str(repo / 'a'))})", f"Read({claude_rule_path(str(repo / 'b'))}/**)"]


# ---- Claude: the profile and its environment -----------------------------------------------------


@pytest.mark.medium
def test_the_profile_writes_the_settings_file_and_returns_the_environment(config, tmp_path):
    access = sample_access(tmp_path)
    env = prepare_middleman_claude_profile(config, access)
    assert load(claude_middleman_settings_path(config)) == middleman_claude_settings(access)
    assert env == {
        "CLAUDE_CONFIG_DIR": config.agents_claude_profile_dir,
        "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    }
    assert env == {**engine_profiles.prepare_agents_claude_env(config), "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}


@pytest.mark.medium
def test_the_agents_login_folder_is_never_written_to(config, tmp_path):
    prepare_middleman_claude_profile(config, sample_access(tmp_path))
    assert os.listdir(config.agents_claude_profile_dir) == []
    settings = Path(claude_middleman_settings_path(config))
    assert Path(config.agents_claude_profile_dir) not in settings.parents  # its own folder, not the login


@pytest.mark.medium
def test_the_settings_file_is_rewritten_at_every_start(config, tmp_path):
    prepare_middleman_claude_profile(config, sample_access(tmp_path))
    Path(claude_middleman_settings_path(config)).write_text('{"permissions": {"allow": ["Bash(*)"]}}', encoding="utf-8")
    prepare_middleman_claude_profile(config, ReadAccess())
    assert load(claude_middleman_settings_path(config))["permissions"]["allow"] == ["WebSearch", "WebFetch"]


@pytest.mark.medium
@pytest.mark.parametrize("bad", [
    "relative/folder",
    "C:/work/we*ird",
    "C:/work/what?",
    "C:/work/a(b)",
    "C:/work/[x]",
    "C:/work/{x}",
    "C:/work/bang!",
    "\\\\server\\share\\folder",
    "C:/",
])
def test_a_root_the_rule_cannot_carry_refuses_naming_it_and_writes_nothing(config, bad):
    access = ReadAccess(roots=(bad,))
    with pytest.raises(ValueError) as info:
        prepare_middleman_claude_profile(config, access)
    assert bad in str(info.value) or repr(bad) in str(info.value)
    assert not os.path.exists(claude_middleman_settings_path(config))
    with pytest.raises(ValueError):
        middleman_claude_settings(access)


@pytest.mark.medium
@pytest.mark.parametrize("bad", ["C:/work/repo/a(1).pem", "C:/work/repo/we*ird", "relative.env",
                                 "\\\\server\\share\\x.pem"])
def test_a_denied_path_the_rule_cannot_carry_refuses_instead_of_being_left_out(config, bad):
    access = ReadAccess(roots=("C:/work/repo",),
                        denied=(DeniedPath("C:/work/repo/.env", False), DeniedPath(bad, False)))
    with pytest.raises(ValueError) as info:
        prepare_middleman_claude_profile(config, access)
    assert bad in str(info.value) or repr(bad) in str(info.value)
    assert not os.path.exists(claude_middleman_settings_path(config))


# ---- AGY: the home --------------------------------------------------------------------------------


def agy_settings(config) -> dict:
    return load(os.path.join(middleman_profile_dir(config, "agy"), ".gemini", "antigravity-cli", "settings.json"))


@pytest.mark.medium
def test_the_agy_home_grants_reads_and_denies_the_denied_paths(config, tmp_path):
    access = sample_access(tmp_path)
    env = prepare_middleman_agy_profile(config, access)
    home = middleman_profile_dir(config, "agy")
    assert env == {"USERPROFILE": home, "HOME": home, "TEMP": os.path.join(home, "tmp"),
                   "TMP": os.path.join(home, "tmp")}

    def read(path):
        return f"read_file({os.path.abspath(path).replace(os.sep, '/')})"

    repo, docs = tmp_path / "work" / "repo", tmp_path / "work" / "docs"
    assert agy_settings(config) == {"permissions": {
        "allow": [read(repo), read(docs), agy_screenshot_grant(config)],
        "deny": [read(repo / ".env"), read(repo / "secrets"), read(docs / "keys" / "server.pem")],
    }, "agentMode": ""}


@pytest.mark.medium
def test_the_agy_home_has_no_command_or_write_grant_and_no_server(config, tmp_path):
    prepare_middleman_agy_profile(config, sample_access(tmp_path))
    home = Path(middleman_profile_dir(config, "agy"))
    settings = agy_settings(config)
    for rule in settings["permissions"]["allow"]:
        assert rule.startswith("read_file(")
    assert not any(s.startswith(("command(", "write_file(", "mcp(")) for s in all_strings(settings))
    assert load(home / ".gemini" / "config" / "mcp_config.json") == {"mcpServers": {}}
    user = load(home / ".gemini" / "config" / "config.json")["userSettings"]
    assert user["nonWorkspaceFileAccessPolicy"] == "AGENT_SETTING_POLICY_DENY"
    assert not (home / ".gemini" / "config" / "hooks.json").exists()
    assert "token" not in json.dumps(settings).lower()


@pytest.mark.medium
def test_the_agy_home_for_no_roots_grants_only_the_screenshot_folder(config):
    prepare_middleman_agy_profile(config, ReadAccess())
    assert agy_settings(config) == {"permissions": {"allow": [agy_screenshot_grant(config)]}, "agentMode": ""}


@pytest.mark.medium
def test_the_agy_home_is_replaced_at_every_start(config, tmp_path):
    prepare_middleman_agy_profile(config, sample_access(tmp_path))
    prepare_middleman_agy_profile(config, ReadAccess(roots=(str(tmp_path / "work" / "other"),)))
    permissions = agy_settings(config)["permissions"]
    assert "deny" not in permissions and len(permissions["allow"]) == 2


@pytest.mark.medium
@pytest.mark.parametrize("bad", ["C:/work/we*ird", "C:/work/a(1)", "C:/work/[x]"])
def test_agy_refuses_a_path_that_a_rule_string_cannot_carry_literally(config, bad):
    for access in (ReadAccess(roots=(bad,)),
                   ReadAccess(roots=("C:/work/repo",), denied=(DeniedPath(bad + ".pem", False),))):
        with pytest.raises(ValueError) as info:
            prepare_middleman_agy_profile(config, access)
        assert bad in str(info.value) or repr(bad) in str(info.value)
    assert not os.path.exists(middleman_profile_dir(config, "agy"))


@pytest.mark.medium
def test_agy_profile_has_no_read_url_grant_and_grants_fetch_url_with_token(config, tmp_path):
    from src.middleman.tools import tool_names

    access = sample_access(tmp_path)
    prepare_middleman_agy_profile(config, access)
    settings_plain = agy_settings(config)
    assert not any(rule.startswith("read_url(") for rule in settings_plain["permissions"]["allow"])

    prepare_middleman_agy_profile(
        config, access, agent_token=TOKEN, bridge_url=BRIDGE, tools=tool_names("agy")
    )
    allow_token = agy_settings(config)["permissions"]["allow"]
    assert not any(rule.startswith("read_url(") for rule in allow_token)
    assert "mcp(shadow-cursor/fetch_url)" in allow_token


@pytest.mark.medium
def test_the_two_engines_use_separate_folders(config, tmp_path):
    prepare_middleman_claude_profile(config, sample_access(tmp_path))
    prepare_middleman_agy_profile(config, sample_access(tmp_path))
    assert os.path.isfile(claude_middleman_settings_path(config))
    assert os.path.isfile(os.path.join(middleman_profile_dir(config, "agy"), ".gemini", "antigravity-cli",
                                       "settings.json"))
    assert not os.path.exists(os.path.join(middleman_profile_dir(config, "claude"), ".gemini"))


# ---- write_agy_agent_home's deny argument -----------------------------------------------------


@pytest.mark.medium
def test_deny_entries_go_under_permissions_deny(config, tmp_path):
    home = str(tmp_path / "home")
    write_agy_agent_home(config, home, ["read_file(C:/a)"],
                         deny=["read_file(C:/a/secret)", "write_file(C:/a)", "command(git)"])
    settings = load(os.path.join(home, ".gemini", "antigravity-cli", "settings.json"))
    assert settings == {"permissions": {
        "allow": ["read_file(C:/a)"],
        "deny": ["read_file(C:/a/secret)", "write_file(C:/a)", "command(git)"],
    }, "agentMode": ""}


@pytest.mark.medium
def test_a_command_grant_is_still_refused_but_a_command_deny_is_not(config, tmp_path):
    with pytest.raises(ValueError):
        write_agy_agent_home(config, str(tmp_path / "h1"), ["command(git status)"], deny=["read_file(C:/x)"])
    write_agy_agent_home(config, str(tmp_path / "h2"), [], deny=["command(git status)"])


@pytest.mark.medium
def test_a_later_write_without_deny_leaves_no_deny_behind(config, tmp_path):
    home = str(tmp_path / "home")
    path = os.path.join(home, ".gemini", "antigravity-cli", "settings.json")
    write_agy_agent_home(config, home, ["read_file(C:/a)"], deny=["read_file(C:/a/secret)"])
    write_agy_agent_home(config, home, ["read_file(C:/a)"])
    assert load(path) == {"permissions": {"allow": ["read_file(C:/a)"]}, "agentMode": ""}


# What a worker's AGY home held before `deny` existed, written out by hand. Text-mode writes use
# the platform's line ending, so the expected text does too. {wt}, {home}, {python} and {script}
# are filled with JSON string bodies (escaped as json.dumps does).
EXPECTED_CONFIG = (
    '{\n  "userSettings": {\n    "useAiCredits": true,\n'
    '    "nonWorkspaceFileAccessPolicy": "AGENT_SETTING_POLICY_DENY"\n  }\n}\n')
EXPECTED_SETTINGS_NO_TOKEN = (
    '{\n  "permissions": {\n    "allow": [\n      "read_file({wt})",\n      "write_file({wt})"\n    ],\n'
    '    "deny": [\n      "read_file({settings})",\n      "write_file({settings})"\n    ]\n  },\n'
    '  "agentMode": ""\n}\n')
EXPECTED_SETTINGS_TOKEN = (
    '{\n  "permissions": {\n    "allow": [\n      "read_file({wt})",\n      "write_file({wt})",\n'
    '      "read_file({home}/.gemini/antigravity-cli/mcp)",\n      "mcp(shadow-cursor/a)",\n'
    '      "mcp(shadow-cursor/b)"\n    ],\n'
    '    "deny": [\n      "read_file({settings})",\n      "write_file({settings})"\n    ]\n  },\n'
    '  "agentMode": ""\n}\n')
EXPECTED_MCP_EMPTY = '{\n  "mcpServers": {}\n}\n'
EXPECTED_MCP_SERVER = (
    '{\n  "mcpServers": {\n    "shadow-cursor": {\n      "type": "stdio",\n      "command": "{python}",\n'
    '      "args": [\n        "{script}"\n      ],\n      "env": {\n        "SC_AGENT_TOKEN": "tok",\n'
    '        "SC_AGENT_ROLE": "worker",\n        "SC_BRIDGE_URL": "http://127.0.0.1:1",\n'
    '        "SC_AGENT_ENGINE": "agy"\n      }\n    }\n  }\n}\n')


def expected(template: str, **values) -> bytes:
    text = template
    for key, value in values.items():
        text = text.replace("{" + key + "}", json.dumps(value)[1:-1])
    return text.replace("\n", os.linesep).encode("utf-8")


def home_files(home: str) -> dict:
    gemini = Path(home) / ".gemini"
    return {name: (gemini / rel).read_bytes() for name, rel in (
        ("config", "config/config.json"), ("settings", "antigravity-cli/settings.json"),
        ("mcp", "config/mcp_config.json"))}


@pytest.mark.medium
def test_without_deny_a_workers_home_is_byte_for_byte_what_it_was(config, tmp_path):
    worktree = str(tmp_path / "worktree")
    wt = os.path.abspath(worktree).replace(os.sep, "/")
    prepare_agy_worker_profile(config, "T-1", worktree)
    files = home_files(worker_profile_dir(config, "agy", "T-1"))
    assert files["config"] == expected(EXPECTED_CONFIG)
    from src.settings_store import settings_path
    sp = os.path.abspath(settings_path(os.environ)).replace(os.sep, "/")
    assert files["settings"] == expected(EXPECTED_SETTINGS_NO_TOKEN, wt=wt, settings=sp)
    assert files["mcp"] == expected(EXPECTED_MCP_EMPTY)


@pytest.mark.medium
def test_with_a_token_and_without_deny_a_workers_home_is_byte_for_byte_what_it_was(config, tmp_path):
    worktree = str(tmp_path / "worktree")
    wt = os.path.abspath(worktree).replace(os.sep, "/")
    prepare_agy_worker_profile(config, "T-2", worktree, agent_token="tok", bridge_url="http://127.0.0.1:1",
                               tools=["a", "b"])
    home = worker_profile_dir(config, "agy", "T-2")
    files = home_files(home)
    assert files["config"] == expected(EXPECTED_CONFIG)
    from src.settings_store import settings_path
    sp = os.path.abspath(settings_path(os.environ)).replace(os.sep, "/")
    assert files["settings"] == expected(EXPECTED_SETTINGS_TOKEN, wt=wt,
                                         home=os.path.abspath(home).replace(os.sep, "/"), settings=sp)
    assert files["mcp"] == expected(EXPECTED_MCP_SERVER, python=sys.executable,
                                    script=os.path.abspath(engine_profiles.MCP_SERVER_SCRIPT))


@pytest.mark.medium
def test_an_empty_deny_writes_the_same_bytes_as_no_deny(config, tmp_path):
    for name, kwargs in (("none", {}), ("empty-list", {"deny": []}), ("empty-tuple", {"deny": ()})):
        write_agy_agent_home(config, str(tmp_path / name), ["read_file(C:/a)", "write_file(C:/a)"], **kwargs)
    reference = home_files(str(tmp_path / "none"))
    assert home_files(str(tmp_path / "empty-list")) == reference == home_files(str(tmp_path / "empty-tuple"))


@pytest.mark.medium
def test_what_the_cli_added_to_the_other_files_is_still_kept(config, tmp_path):
    """The merge behaviour is unchanged: keys the CLI added to config.json survive a rewrite."""
    home = tmp_path / "home"
    config_json = home / ".gemini" / "config" / "config.json"
    config_json.parent.mkdir(parents=True)
    config_json.write_text(json.dumps({"userSettings": {"theme": "dark", "globalPermissionGrants": ["x"]}}),
                           encoding="utf-8")
    write_agy_agent_home(config, str(home), ["read_file(C:/a)"], deny=["read_file(C:/a/b)"])
    assert load(config_json) == {"userSettings": {
        "theme": "dark", "useAiCredits": True, "nonWorkspaceFileAccessPolicy": "AGENT_SETTING_POLICY_DENY"}}


# ---- the tool token and the MCP server (#063 MM5a step 3, decision 18) --------------------------------------

from src.engine_profiles import (  # noqa: E402
    agent_mcp_server_entry,
    claude_middleman_mcp_config_path,
)

TOKEN = "tok-profile-0123456789abcdefghijklmnopqrstuvwxyz"
BRIDGE = "http://127.0.0.1:41999"


def files_holding(folder, needle):
    """The files under `folder` whose bytes hold `needle`."""
    found = []
    for base, _, names in os.walk(folder):
        for name in names:
            path = os.path.join(base, name)
            if needle.encode() in Path(path).read_bytes():
                found.append(os.path.relpath(path, folder).replace(os.sep, "/"))
    return sorted(found)


def agy_settings(config, instance="app"):
    return load(Path(middleman_profile_dir(config, "agy", instance)) / ".gemini" / "antigravity-cli" / "settings.json")


def agy_mcp(config, instance="app"):
    return load(Path(middleman_profile_dir(config, "agy", instance)) / ".gemini" / "config" / "mcp_config.json")


@pytest.mark.medium
def test_the_claude_mcp_config_sits_in_the_profile_folder(config):
    path = claude_middleman_mcp_config_path(config)
    assert path == os.path.join(middleman_profile_dir(config, "claude", "app"), "mcp.json")
    assert claude_middleman_mcp_config_path(config, "smoke-9").endswith(os.path.join("smoke-9", "mcp.json"))


@pytest.mark.medium
def test_claude_without_a_token_writes_the_settings_it_always_did_and_no_mcp_config(config, tmp_path):
    access = sample_access(tmp_path)
    env = prepare_middleman_claude_profile(config, access)
    assert load(claude_middleman_settings_path(config)) == middleman_claude_settings(access)
    assert not os.path.exists(claude_middleman_mcp_config_path(config))
    # the tools and the bridge URL alone change nothing without a token
    prepare_middleman_claude_profile(config, access, tools=("peek",), bridge_url=BRIDGE)
    assert load(claude_middleman_settings_path(config)) == middleman_claude_settings(access)
    assert not os.path.exists(claude_middleman_mcp_config_path(config))
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"


@pytest.mark.medium
def test_claude_with_a_token_gets_the_server_and_one_allow_rule_per_tool(config, tmp_path):
    access = sample_access(tmp_path)
    env = prepare_middleman_claude_profile(
        config, access, agent_token=TOKEN, bridge_url=BRIDGE, tools=("peek", "poke"))
    assert load(claude_middleman_mcp_config_path(config)) == {"mcpServers": {
        "shadow-cursor": agent_mcp_server_entry(TOKEN, "middleman", bridge_url=BRIDGE, engine="claude")}}
    entry = load(claude_middleman_mcp_config_path(config))["mcpServers"]["shadow-cursor"]
    assert entry["env"] == {"SC_AGENT_TOKEN": TOKEN, "SC_AGENT_ROLE": "middleman", "SC_BRIDGE_URL": BRIDGE,
                            "SC_AGENT_ENGINE": "claude"}
    settings = load(claude_middleman_settings_path(config))
    plain = middleman_claude_settings(access)
    assert settings["permissions"]["allow"] == [*plain["permissions"]["allow"],
                                                "mcp__shadow-cursor__peek", "mcp__shadow-cursor__poke"]
    assert settings["permissions"]["deny"] == plain["permissions"]["deny"]
    assert settings["permissions"]["defaultMode"] == "dontAsk" and settings["autoMemoryEnabled"] is False
    assert TOKEN not in json.dumps(env)  # the process environment never holds it


@pytest.mark.medium
def test_claude_with_a_token_has_no_wildcard_write_or_command_rule(config, tmp_path):
    prepare_middleman_claude_profile(config, sample_access(tmp_path), agent_token=TOKEN, bridge_url=BRIDGE,
                                     tools=("peek",))
    rules = load(claude_middleman_settings_path(config))["permissions"]["allow"]
    assert [r for r in rules if r.startswith("mcp__")] == ["mcp__shadow-cursor__peek"]
    assert not any("*" in r.replace("/**)", ")") for r in rules)  # the only stars are the Read(<root>/**) forms
    assert not any(r.startswith(("Edit", "Write", "Bash", "PowerShell", "mcp__shadow-cursor__*", "mcp__*")) for r in rules)
    assert all(r.startswith(("Read(", "mcp__shadow-cursor__")) or r in ("WebSearch", "WebFetch") for r in rules)
    assert "hooks" not in load(claude_middleman_settings_path(config))


@pytest.mark.medium
def test_claude_with_a_token_and_no_tools_gets_no_mcp_rule(config, tmp_path):
    access = sample_access(tmp_path)
    prepare_middleman_claude_profile(config, access, agent_token=TOKEN, bridge_url=BRIDGE, tools=())
    assert load(claude_middleman_settings_path(config)) == middleman_claude_settings(access)


@pytest.mark.medium
def test_a_stale_claude_mcp_config_is_removed_when_the_next_session_has_no_token(config, tmp_path):
    access = sample_access(tmp_path)
    prepare_middleman_claude_profile(config, access, agent_token=TOKEN, bridge_url=BRIDGE, tools=("peek",))
    assert os.path.exists(claude_middleman_mcp_config_path(config))
    prepare_middleman_claude_profile(config, access)
    assert not os.path.exists(claude_middleman_mcp_config_path(config))
    assert load(claude_middleman_settings_path(config)) == middleman_claude_settings(access)  # and the rule is gone
    assert files_holding(middleman_profile_dir(config, "claude", "app"), TOKEN) == []
    prepare_middleman_claude_profile(config, access)  # nothing to remove: fine


@pytest.mark.medium
def test_the_token_is_in_the_claude_mcp_config_and_nowhere_else(config, tmp_path):
    prepare_middleman_claude_profile(config, sample_access(tmp_path), agent_token=TOKEN, bridge_url=BRIDGE,
                                     tools=("peek",))
    assert files_holding(config.profiles_dir, TOKEN) == ["middleman/claude/app/mcp.json"]


@pytest.mark.medium
def test_a_second_instance_has_its_own_mcp_config(config, tmp_path):
    access = sample_access(tmp_path)
    prepare_middleman_claude_profile(config, access, "smoke-1", agent_token=TOKEN, bridge_url=BRIDGE, tools=("peek",))
    prepare_middleman_claude_profile(config, access, "app")
    assert os.path.exists(claude_middleman_mcp_config_path(config, "smoke-1"))
    assert not os.path.exists(claude_middleman_mcp_config_path(config, "app"))


@pytest.mark.medium
def test_a_token_without_a_bridge_url_is_refused_and_nothing_is_written(config, tmp_path):
    with pytest.raises(ValueError):
        prepare_middleman_claude_profile(config, sample_access(tmp_path), agent_token=TOKEN, tools=("peek",))
    assert files_holding(config.profiles_dir, TOKEN) == []


@pytest.mark.medium
def test_a_path_with_no_rule_form_writes_no_mcp_config_either(config, tmp_path):
    bad = ReadAccess(roots=(str(tmp_path / "work" / "re(po"),))
    with pytest.raises(ValueError):
        prepare_middleman_claude_profile(config, bad, agent_token=TOKEN, bridge_url=BRIDGE, tools=("peek",))
    assert not os.path.exists(claude_middleman_mcp_config_path(config))
    assert not os.path.exists(claude_middleman_settings_path(config))


@pytest.mark.medium
def test_agy_without_a_token_has_no_server_and_the_grants_it_always_had(config, tmp_path):
    access = sample_access(tmp_path)
    prepare_middleman_agy_profile(config, access)
    before = agy_settings(config)
    assert agy_mcp(config) == {"mcpServers": {}}
    prepare_middleman_agy_profile(config, access, tools=("list_files",), bridge_url=BRIDGE)  # no token: the same
    assert agy_settings(config) == before and agy_mcp(config) == {"mcpServers": {}}


@pytest.mark.medium
def test_agy_with_a_token_gets_the_server_the_schema_grant_and_one_grant_per_tool(config, tmp_path):
    access = sample_access(tmp_path)
    prepare_middleman_agy_profile(config, access)
    plain = agy_settings(config)
    env = prepare_middleman_agy_profile(config, access, agent_token=TOKEN, bridge_url=BRIDGE,
                                        tools=("list_files", "search_files"))
    home = middleman_profile_dir(config, "agy", "app")
    settings = agy_settings(config)
    assert settings["permissions"]["deny"] == plain["permissions"]["deny"]  # MM1's deny rules, all of them
    assert settings["permissions"]["allow"] == [
        *plain["permissions"]["allow"],
        engine_profiles.agy_mcp_schema_grant(home),
        "mcp(shadow-cursor/list_files)", "mcp(shadow-cursor/search_files)",
    ]
    assert load(Path(home) / ".gemini" / "config" / "mcp_config.json") == {"mcpServers": {
        "shadow-cursor": agent_mcp_server_entry(TOKEN, "middleman", bridge_url=BRIDGE, engine="agy")}}
    assert env == {"USERPROFILE": home, "HOME": home, "TEMP": os.path.join(home, "tmp"), "TMP": os.path.join(home, "tmp")}
    assert TOKEN not in json.dumps(env)


@pytest.mark.medium
def test_agy_with_a_token_has_no_write_command_or_wildcard_grant(config, tmp_path):
    prepare_middleman_agy_profile(config, sample_access(tmp_path), agent_token=TOKEN, bridge_url=BRIDGE,
                                  tools=("list_files", "search_files"))
    allow = agy_settings(config)["permissions"]["allow"]
    assert not any(g.startswith(("command(", "write_file(")) for g in allow)
    assert [g for g in allow if g.startswith("mcp(")] == ["mcp(shadow-cursor/list_files)", "mcp(shadow-cursor/search_files)"]
    assert "mcp(shadow-cursor)" not in allow and not any("*" in g for g in allow)
    assert all(g.startswith(("read_file(", "mcp(")) for g in allow)


@pytest.mark.medium
def test_the_token_is_in_agys_mcp_config_and_nowhere_else(config, tmp_path):
    prepare_middleman_agy_profile(config, sample_access(tmp_path), agent_token=TOKEN, bridge_url=BRIDGE,
                                  tools=("list_files",))
    assert files_holding(config.profiles_dir, TOKEN) == ["middleman/agy/app/.gemini/config/mcp_config.json"]


@pytest.mark.medium
def test_a_stale_agy_server_is_removed_when_the_next_session_has_no_token(config, tmp_path):
    access = sample_access(tmp_path)
    prepare_middleman_agy_profile(config, access, agent_token=TOKEN, bridge_url=BRIDGE, tools=("list_files",))
    prepare_middleman_agy_profile(config, access)
    assert agy_mcp(config) == {"mcpServers": {}}
    assert not any(g.startswith("mcp(") for g in agy_settings(config)["permissions"]["allow"])
    assert files_holding(config.profiles_dir, TOKEN) == []


@pytest.mark.medium
def test_agy_still_refuses_a_path_a_rule_cannot_carry_with_a_token(config, tmp_path):
    bad = ReadAccess(roots=(str(tmp_path / "work" / "re(po"),))
    with pytest.raises(ValueError):
        prepare_middleman_agy_profile(config, bad, agent_token=TOKEN, bridge_url=BRIDGE, tools=("list_files",))
    assert files_holding(config.profiles_dir, TOKEN) == []


@pytest.mark.medium
def test_the_worker_and_orchestrator_profile_functions_are_unchanged(config, tmp_path):
    """Their output with a token is what it was: the middle-man's role changed nothing for them."""
    wt = tmp_path / "wt"
    wt.mkdir()
    prepare_agy_worker_profile(config, "w-1", str(wt), agent_token=TOKEN, bridge_url=BRIDGE, tools=("report_done",))
    home = worker_profile_dir(config, "agy", "w-1")
    assert load(Path(home) / ".gemini" / "config" / "mcp_config.json")["mcpServers"]["shadow-cursor"]["env"]["SC_AGENT_ROLE"] == "worker"
    assert "mcp(shadow-cursor/report_done)" in load(Path(home) / ".gemini" / "antigravity-cli" / "settings.json")["permissions"]["allow"]
