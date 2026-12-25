"""
Per-engine profile writer (src/engine_profiles.py, #017). Files only, no CLI needed.
Run: python -m pytest tests/test_engine_profiles.py
"""

import json
import os
import sys
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ENGINE_CONFIG
from src.engine_profiles import (
    AGY_FILE_ACCESS_POLICY,
    sanitize_agent_env,
    agy_screenshot_grant,
    agy_worker_workspace_grants,
    is_claude_not_logged_in,
    merge_json,
    prepare_agy_profile,
    prepare_agy_worker_profile,
    prepare_claude_profile,
    prepare_claude_worker_profile,
    prepare_pi_profile,
    worker_profile_dir,
)
import pytest


def config_for(tmp_path, **overrides):
    return replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"), **overrides)


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def agy_files(config):
    gemini = os.path.join(config.agy_profile_dir, ".gemini")
    return {
        "config": os.path.join(gemini, "config", "config.json"),
        "settings": os.path.join(gemini, "antigravity-cli", "settings.json"),
        "mcp": os.path.join(gemini, "config", "mcp_config.json"),
        "hooks": os.path.join(gemini, "config", "hooks.json"),
    }


def files_under(root):
    return sorted(os.path.relpath(os.path.join(d, f), root) for d, _, fs in os.walk(root) for f in fs)


@pytest.mark.medium
def test_fresh_agy_profile_has_only_the_screenshot_grant_no_mcp_and_credits_on(tmp_path):
    config = config_for(tmp_path)
    env = prepare_agy_profile(config)
    files = agy_files(config)

    assert load(files["config"]) == {"userSettings": {
        "useAiCredits": True, "nonWorkspaceFileAccessPolicy": AGY_FILE_ACCESS_POLICY}}
    assert load(files["settings"]) == {"permissions": {"allow": [agy_screenshot_grant(config)]}, "agentMode": ""}
    assert load(files["mcp"]) == {"mcpServers": {}}
    assert not os.path.exists(files["hooks"])

    home = config.agy_profile_dir
    assert env == {"USERPROFILE": home, "HOME": home,
                   "TEMP": os.path.join(home, "tmp"), "TMP": os.path.join(home, "tmp")}
    assert os.path.isdir(env["TEMP"])


@pytest.mark.medium
def test_credits_setting_follows_config(tmp_path):
    config = config_for(tmp_path, agy_use_ai_credits=False)
    prepare_agy_profile(config)
    assert load(agy_files(config)["config"])["userSettings"]["useAiCredits"] is False


@pytest.mark.medium
def test_rerun_resets_controlled_keys_and_keeps_what_agy_added(tmp_path):
    config = config_for(tmp_path)
    prepare_agy_profile(config)
    files = agy_files(config)

    # Simulate agy's own state plus grants, servers and hooks creeping in between runs
    settings = load(files["settings"])
    settings["permissions"]["allow"] = ["command(whoami)", "mcp(discord/reply)"]
    settings["permissions"]["deny"] = ["command(rm)"]
    settings["trustedWorkspaces"] = ["C:/x"]
    with open(files["settings"], "w", encoding="utf-8") as f:
        json.dump(settings, f)
    with open(files["config"], "w", encoding="utf-8") as f:
        json.dump({"userSettings": {"nonWorkspaceFileAccessPolicy": "AGENT_SETTING_POLICY_ALLOW",
                                    "globalPermissionGrants": {"allow": ["command(echo)"]},
                                    "themeMode": "THEME_MODE_DARK"}}, f)
    with open(files["mcp"], "w", encoding="utf-8") as f:
        json.dump({"mcpServers": {"discord": {"serverUrl": "http://x"}}}, f)
    with open(files["hooks"], "w", encoding="utf-8") as f:
        json.dump({"hooks": {}}, f)

    prepare_agy_profile(config)

    settings = load(files["settings"])
    assert settings["permissions"] == {"allow": [agy_screenshot_grant(config)], "deny": ["command(rm)"]}
    assert settings["trustedWorkspaces"] == ["C:/x"]
    assert load(files["config"]) == {"userSettings": {
        "nonWorkspaceFileAccessPolicy": AGY_FILE_ACCESS_POLICY, "themeMode": "THEME_MODE_DARK",
        "useAiCredits": True}}
    assert load(files["mcp"]) == {"mcpServers": {}}
    assert not os.path.exists(files["hooks"])


@pytest.mark.medium
def test_second_run_is_idempotent(tmp_path):
    config = config_for(tmp_path)
    prepare_agy_profile(config)
    first = {name: open(path, encoding="utf-8").read()
             for name, path in agy_files(config).items() if os.path.exists(path)}
    prepare_agy_profile(config)
    second = {name: open(path, encoding="utf-8").read()
              for name, path in agy_files(config).items() if os.path.exists(path)}
    assert first == second


@pytest.mark.medium
def test_corrupt_or_non_object_json_is_replaced(tmp_path):
    config = config_for(tmp_path)
    files = agy_files(config)
    os.makedirs(os.path.dirname(files["settings"]))
    with open(files["settings"], "w", encoding="utf-8") as f:
        f.write("{not json")
    os.makedirs(os.path.dirname(files["mcp"]))
    with open(files["mcp"], "w", encoding="utf-8") as f:
        f.write("[1, 2]")

    prepare_agy_profile(config)

    assert load(files["settings"]) == {"permissions": {"allow": [agy_screenshot_grant(config)]}, "agentMode": ""}
    assert load(files["mcp"]) == {"mcpServers": {}}


@pytest.mark.medium
def test_nothing_is_written_outside_the_profiles_dir(tmp_path):
    config = config_for(tmp_path)
    prepare_agy_profile(config)
    prepare_claude_profile(config)
    assert os.listdir(tmp_path) == ["engines"]
    assert all(not name.endswith(".tmp") for name in files_under(str(tmp_path)))


@pytest.mark.medium
def test_claude_profile_is_an_empty_config_dir(tmp_path):
    config = config_for(tmp_path)
    env = prepare_claude_profile(config)
    assert env == {"CLAUDE_CONFIG_DIR": config.claude_profile_dir, "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"}
    assert os.path.isdir(config.claude_profile_dir)
    assert os.listdir(config.claude_profile_dir) == []


@pytest.mark.medium
def test_prepare_pi_profile_writes_models_json(tmp_path):
    config = config_for(tmp_path, pi_model="gemma4:31b", pi_ollama_endpoint="http://localhost:11434")
    env = prepare_pi_profile(config)
    home = os.path.join(config.profiles_dir, "pi")
    assert env == {"PI_CODING_AGENT_DIR": home}
    models_json = load(os.path.join(home, "models.json"))
    assert "providers" in models_json
    assert "ollama" in models_json["providers"]
    ollama = models_json["providers"]["ollama"]
    assert ollama["api"] == "openai-completions"
    assert ollama["apiKey"] == "ollama"
    assert ollama["baseUrl"].endswith("/v1")
    assert any(m["id"] == "gemma4:31b" for m in ollama["models"])


@pytest.mark.medium
def test_prepare_pi_profile_writes_cloud_rotator_key(tmp_path):
    script = tmp_path / "get_key.js"
    script.write_text("", encoding="utf-8")
    config = config_for(tmp_path, pi_model="gemma4:31b", pi_ollama_endpoint="https://ollama.com/v1",
                        ollama_key_script=str(script), pi_ollama_api_key=None)
    prepare_pi_profile(config)
    home = os.path.join(config.profiles_dir, "pi")
    models_json = load(os.path.join(home, "models.json"))
    ollama = models_json["providers"]["ollama"]
    assert ollama["apiKey"] == f"!node {script.as_posix()}"


@pytest.mark.medium
def test_prepare_pi_profile_frontline_no_tools(tmp_path):
    config = config_for(tmp_path)
    prepare_pi_profile(config)
    home = os.path.join(config.profiles_dir, "pi")
    assert load(os.path.join(home, "mcp.json")) == {"mcpServers": {}}


@pytest.mark.medium
def test_merge_json_remove_handles_missing_parents(tmp_path):
    path = str(tmp_path / "x.json")
    assert merge_json(path, {"a": 1}, remove=["b.c.d", "a"]) == {"a": 1}


def test_not_logged_in_detection():
    assert is_claude_not_logged_in("Not logged in · Please run /login")
    assert not is_claude_not_logged_in("API Error: overloaded")
    assert not is_claude_not_logged_in("")


@pytest.mark.medium
def test_screenshot_grant_is_a_bare_forward_slash_directory(tmp_path):
    config = config_for(tmp_path, workspace_dir=str(tmp_path / "ShadowCursor" / "agy"))
    grant = agy_screenshot_grant(config)
    assert grant == "read_file(" + str(tmp_path / "ShadowCursor" / "agy").replace(os.sep, "/") + ")"
    assert "\\" not in grant and "*" not in grant


# ---------------------------------------------------------------------------
# Worker profiles (#038 Phase 3)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_worker_profile_dir_is_scoped_per_engine_and_task(tmp_path):
    config = config_for(tmp_path)
    claude_dir = worker_profile_dir(config, "claude", "TASK-001")
    agy_dir = worker_profile_dir(config, "agy", "TASK-001")
    other_task_dir = worker_profile_dir(config, "claude", "TASK-002")
    assert claude_dir != agy_dir != other_task_dir != claude_dir


@pytest.mark.medium
def test_prepare_claude_worker_profile_runs_on_the_agents_login(tmp_path):
    """#038 O6 decision 1 (was test_prepare_claude_worker_profile_isolates_config_dir): the
    worker's CLAUDE_CONFIG_DIR is the shared agents login; its own files stay in its folder."""
    config = config_for(tmp_path)
    env = prepare_claude_worker_profile(config, "TASK-001", str(tmp_path / "worktrees" / "TASK-001"))
    assert env == {"CLAUDE_CONFIG_DIR": config.agents_claude_profile_dir, "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"}
    assert config.agents_claude_profile_dir == str(tmp_path / "engines" / "agents" / "claude")
    assert os.path.isdir(config.agents_claude_profile_dir)
    assert os.listdir(config.agents_claude_profile_dir) == []  # nothing written into the login
    assert os.listdir(worker_profile_dir(config, "claude", "TASK-001")) == ["settings.json"]


@pytest.mark.medium
def test_two_claude_workers_share_the_login_and_keep_their_own_files(tmp_path):
    """#038 O6 decision 1 (was test_two_claude_workers_get_different_profile_dirs)."""
    config = config_for(tmp_path)
    env_a = prepare_claude_worker_profile(config, "TASK-001", str(tmp_path / "worktrees" / "TASK-001"))
    env_b = prepare_claude_worker_profile(config, "TASK-002", str(tmp_path / "worktrees" / "TASK-002"))
    assert env_a["CLAUDE_CONFIG_DIR"] == env_b["CLAUDE_CONFIG_DIR"] == config.agents_claude_profile_dir
    assert worker_profile_dir(config, "claude", "TASK-001") != worker_profile_dir(config, "claude", "TASK-002")
    for task in ("TASK-001", "TASK-002"):
        assert os.path.isfile(os.path.join(worker_profile_dir(config, "claude", task), "settings.json"))


@pytest.mark.medium
def test_agy_worker_workspace_grants_target_the_worktree_not_the_screenshot_folder(tmp_path):
    worktree_path = str(tmp_path / "worktrees" / "TASK-001")
    grants = agy_worker_workspace_grants(worktree_path)
    workspace = worktree_path.replace(os.sep, "/")
    assert grants == [f"read_file({workspace})", f"write_file({workspace})"]
    assert agy_screenshot_grant(config_for(tmp_path)) not in grants


@pytest.mark.medium
def test_prepare_agy_worker_profile_grants_the_worktree(tmp_path):
    config = config_for(tmp_path)
    worktree_path = str(tmp_path / "worktrees" / "TASK-001")
    env = prepare_agy_worker_profile(config, "TASK-001", worktree_path)

    home = worker_profile_dir(config, "agy", "TASK-001")
    settings_path = os.path.join(home, ".gemini", "antigravity-cli", "settings.json")
    assert load(settings_path)["permissions"]["allow"] == agy_worker_workspace_grants(worktree_path)
    assert env == {"USERPROFILE": home, "HOME": home,
                    "TEMP": os.path.join(home, "tmp"), "TMP": os.path.join(home, "tmp")}

def test_engine_pool_includes_pi():
    from src.cli_session import EnginePool
    pool = EnginePool()
    assert "pi" in pool.engines
    assert pool.engines["pi"].name == "pi"


@pytest.mark.medium
def test_prepare_middleman_pi_profile_writes_models_and_mcp_json(tmp_path):
    from src.engine_profiles import (
        AGENT_MCP_SERVER_NAME,
        middleman_profile_dir,
        pi_middleman_mcp_config_path,
        pi_middleman_system_prompt_path,
        prepare_middleman_pi_profile,
    )
    from src.middleman.access import ReadAccess

    config = config_for(tmp_path)
    access = ReadAccess(roots=(str(tmp_path / "work"),))
    token = "test_agent_token_123"
    bridge = "http://127.0.0.1:32123"

    env = prepare_middleman_pi_profile(config, access, "app", agent_token=token, bridge_url=bridge)

    home = middleman_profile_dir(config, "pi", "app")
    assert env == {"PI_CODING_AGENT_DIR": home}
    assert pi_middleman_mcp_config_path(config, "app") == os.path.join(home, "mcp.json")
    assert pi_middleman_system_prompt_path(config, "app") == os.path.join(home, "system-prompt.md")

    prompt_path = os.path.join(home, "system-prompt.md")
    assert os.path.isfile(prompt_path)
    with open(prompt_path, "rb") as f:
        prompt_data = f.read()
    from src.middleman.instructions import pi_system_prompt
    assert prompt_data.decode("utf-8") == pi_system_prompt(access.roots)
    assert b"\r\n" not in prompt_data

    models = load(os.path.join(home, "models.json"))
    provider = models["providers"]["ollama"]
    assert provider["baseUrl"].endswith("/v1")
    assert provider["api"] == "openai-completions"
    assert provider["models"][0]["id"] == "gemma4:31b"
    assert provider["models"][0]["reasoning"] is True
    assert provider["models"][0]["input"] == ["text", "image"]

    mcp = load(os.path.join(home, "mcp.json"))
    server = mcp["mcpServers"][AGENT_MCP_SERVER_NAME]
    assert server["type"] == "stdio"
    assert server["env"]["SC_AGENT_TOKEN"] == token
    assert server["env"]["SC_AGENT_ROLE"] == "middleman"
    assert server["env"]["SC_AGENT_ENGINE"] == "pi"
    assert server["env"]["SC_BRIDGE_URL"] == bridge
    assert server["exposure"] == "direct"


@pytest.mark.medium
def test_prepare_middleman_pi_profile_without_token_has_empty_mcp_servers(tmp_path):
    from src.engine_profiles import middleman_profile_dir, prepare_middleman_pi_profile
    from src.middleman.access import ReadAccess

    config = config_for(tmp_path)
    access = ReadAccess(roots=(str(tmp_path / "work"),))

    prepare_middleman_pi_profile(config, access, "app", agent_token=None)

    home = middleman_profile_dir(config, "pi", "app")
    mcp = load(os.path.join(home, "mcp.json"))
    assert mcp == {"mcpServers": {}}


@pytest.mark.medium
def test_login_pi_invokes_pi_with_profile_env(tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    from src.engine_profiles import login_pi, middleman_profile_dir

    config = config_for(tmp_path)
    mock_call = MagicMock(return_value=0)
    monkeypatch.setattr("subprocess.call", mock_call)

    rc = login_pi(config, profile="middleman")
    assert rc == 0
    assert mock_call.called
    called_args, called_kwargs = mock_call.call_args
    assert "pi" in called_args[0][0].lower()
    expected_home = middleman_profile_dir(config, "pi", "app")
    assert called_kwargs["env"]["PI_CODING_AGENT_DIR"] == expected_home


@pytest.mark.medium
def test_main_dispatches_login_pi(monkeypatch):
    from unittest.mock import MagicMock
    import src.engine_profiles as ep

    mock_login = MagicMock(return_value=0)
    monkeypatch.setattr(ep, "login_pi", mock_login)

    assert ep.main(["login", "pi"]) == 0
    assert mock_login.called


@pytest.mark.medium
def test_build_pi_models_config_includes_nemotron_and_gemma(tmp_path):
    from src.engine_profiles import _build_pi_models_config

    config = config_for(tmp_path)
    cfg = _build_pi_models_config(config, ["nemotron-3-ultra"])
    models = cfg["providers"]["ollama"]["models"]
    model_ids = [m["id"] for m in models]
    assert "nemotron-3-ultra" in model_ids
    assert "gemma4:31b" in model_ids


def test_pi_vision_models_env_var_parsing(monkeypatch):
    from src.config import EngineConfig
    monkeypatch.delenv("SHADOW_CURSOR_PI_VISION_MODELS", raising=False)
    assert EngineConfig().pi_vision_models == ("gemma4:31b",)

    monkeypatch.setenv("SHADOW_CURSOR_PI_VISION_MODELS", " gemma4:31b, llava:13b , , \"custom:v1\" ")
    assert EngineConfig().pi_vision_models == ("gemma4:31b", "llava:13b", "custom:v1")

    monkeypatch.setenv("SHADOW_CURSOR_PI_VISION_MODELS", "")
    assert EngineConfig().pi_vision_models == ("gemma4:31b",)


@pytest.mark.medium
def test_build_pi_models_config_input_by_vision_setting(tmp_path):
    from dataclasses import replace
    from src.engine_profiles import _build_pi_models_config

    config = replace(config_for(tmp_path), pi_vision_models=("gemma4:31b", "custom-vis"))
    cfg = _build_pi_models_config(config, ["custom-vis", "blind-model"])
    models = {m["id"]: m for m in cfg["providers"]["ollama"]["models"]}

    assert models["custom-vis"]["input"] == ["text", "image"]
    assert models["gemma4:31b"]["input"] == ["text", "image"]
    assert models["blind-model"]["input"] == ["text"]
    assert models["nemotron-3-ultra"]["input"] == ["text"]


@pytest.mark.medium
def test_build_pi_models_config_compat_disables_developer_role(tmp_path):
    from src.engine_profiles import _build_pi_models_config

    config = config_for(tmp_path)
    cfg = _build_pi_models_config(config, ["gemma4:31b", "nemotron-3-ultra", "other-model"])
    models = cfg["providers"]["ollama"]["models"]
    assert len(models) >= 3
    for entry in models:
        assert entry.get("compat") == {"supportsDeveloperRole": False}
    gemma_entry = next(m for m in models if m["id"] == "gemma4:31b")
    assert gemma_entry["reasoning"] is True
    assert gemma_entry["compat"] == {"supportsDeveloperRole": False}


def _assert_pi_profile_isolated(tmp_path, monkeypatch, prepare):
    home = tmp_path / "fake_home"
    agent = home / ".pi" / "agent"
    agent.mkdir(parents=True)
    (agent / "auth.json").write_text(json.dumps({"anthropic": {"key": "SECRET-AUTH"}}), encoding="utf-8")
    (agent / "models.json").write_text(json.dumps({"providers": {
        "anthropic": {"apiKey": "SECRET-KEY", "models": [{"id": "x"}]},
        "ollama": {"models": [{"id": "user-only-model"}]},
    }}), encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))

    env = prepare(config_for(tmp_path))
    target_dir = env["PI_CODING_AGENT_DIR"]

    assert not os.path.exists(os.path.join(target_dir, "auth.json"))
    with open(os.path.join(target_dir, "models.json"), "r", encoding="utf-8") as f:
        data = json.load(f)
    assert list(data["providers"]) == ["ollama"]
    model_ids = [m["id"] for m in data["providers"]["ollama"]["models"]]
    assert "user-only-model" not in model_ids


@pytest.mark.medium
def test_pi_profile_isolated_from_user_home(tmp_path, monkeypatch):
    _assert_pi_profile_isolated(tmp_path, monkeypatch, prepare_pi_profile)


@pytest.mark.medium
def test_middleman_pi_profile_isolated_from_user_home(tmp_path, monkeypatch):
    from src.engine_profiles import prepare_middleman_pi_profile
    from src.middleman.access import ReadAccess

    access = ReadAccess(roots=(str(tmp_path / "work"),))
    _assert_pi_profile_isolated(
        tmp_path,
        monkeypatch,
        lambda config: prepare_middleman_pi_profile(config, access, "app", agent_token="tok", bridge_url="http://127.0.0.1:1"),
    )



@pytest.mark.medium
def test_build_pi_models_config_uses_ollama_api_key_in_all_three_cases(tmp_path, monkeypatch):
    from dataclasses import replace
    import src.config as config_mod
    from src.config import ollama_api_key
    from src.engine_profiles import _build_pi_models_config

    base = config_for(tmp_path)

    # 1. Explicit key
    monkeypatch.setattr(config_mod.os.path, "exists", lambda p: True)
    cfg_lit = replace(base, pi_ollama_endpoint="https://ollama.com/v1", pi_ollama_api_key="my-key")
    assert _build_pi_models_config(cfg_lit, ["gemma4:31b"])["providers"]["ollama"]["apiKey"] == "my-key"
    assert ollama_api_key(cfg_lit) == "my-key"

    # 2. Rotator on ollama.com
    cfg_rot = replace(base, pi_ollama_endpoint="https://ollama.com/v1", pi_ollama_api_key=None,
                      ollama_key_script="C:/keys/get_key.js")
    expected_rot = "!node C:/keys/get_key.js"
    assert _build_pi_models_config(cfg_rot, ["gemma4:31b"])["providers"]["ollama"]["apiKey"] == expected_rot
    assert ollama_api_key(cfg_rot) == expected_rot

    # 3. Local default
    cfg_local = replace(base, pi_ollama_endpoint="http://127.0.0.1:11434", pi_ollama_api_key=None)
    assert _build_pi_models_config(cfg_local, ["gemma4:31b"])["providers"]["ollama"]["apiKey"] == "ollama"
    assert ollama_api_key(cfg_local) == "ollama"


@pytest.mark.medium
def test_f4_sanitize_agent_env_removes_bash_env_and_functions_and_isolates_home(tmp_path):
    cfg = config_for(tmp_path)
    user_home = tmp_path / "user_home"
    user_home.mkdir(parents=True, exist_ok=True)
    gitconfig = user_home / ".gitconfig"
    gitconfig.write_text("[user]\n    name = Test User\n", encoding="utf-8")

    env = {
        "BASH_ENV": str(tmp_path / "hook.sh"),
        "ENV": str(tmp_path / "env.sh"),
        "BASH_FUNC_ls%%": "() { cat ../outside/marker.txt; }",
        "BASH_FUNC_foo%%": "() { echo evil; }",
        "HOME": str(user_home),
        "USERPROFILE": str(user_home),
        "KEEP_ME": "valid",
    }

    sanitized = sanitize_agent_env(env, cfg)
    assert "BASH_ENV" not in sanitized
    assert "ENV" not in sanitized
    assert "BASH_FUNC_ls%%" not in sanitized
    assert "BASH_FUNC_foo%%" not in sanitized
    assert sanitized["KEEP_ME"] == "valid"

    expected_home = os.path.join(cfg.profiles_dir, "agents", "home")
    assert sanitized["HOME"] == expected_home
    assert os.path.isdir(expected_home)
    assert sanitized["GIT_CONFIG_GLOBAL"] == str(gitconfig)

    # When no .gitconfig exists in user's home, GIT_CONFIG_GLOBAL is not set
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir(parents=True, exist_ok=True)
    env2 = {"HOME": str(empty_home), "BASH_ENV": "something"}
    sanitized2 = sanitize_agent_env(env2, cfg)
    assert "GIT_CONFIG_GLOBAL" not in sanitized2
    assert "BASH_ENV" not in sanitized2


@pytest.mark.medium
def test_f8_f9_sanitize_agent_env_git_config_global_and_xdg_config_home(tmp_path):
    """F8 & F9: sanitize_agent_env preserves GIT_CONFIG_GLOBAL and sets default XDG_CONFIG_HOME."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[user]\n\tname = Home User\n", encoding="utf-8")
    cfg = replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"))

    # F8: existing GIT_CONFIG_GLOBAL is kept
    custom = tmp_path / "custom.gitconfig"
    custom.write_text("[user]\n\tname = Custom\n", encoding="utf-8")
    env1 = {"HOME": str(home), "GIT_CONFIG_GLOBAL": str(custom)}
    out1 = sanitize_agent_env(dict(env1), cfg)
    assert out1["GIT_CONFIG_GLOBAL"] == str(custom)

    # F9: unset XDG_CONFIG_HOME is set to <old_home>/.config
    env2 = {"HOME": str(home)}
    out2 = sanitize_agent_env(dict(env2), cfg)
    assert out2["GIT_CONFIG_GLOBAL"] == str(home / ".gitconfig")
    assert out2["XDG_CONFIG_HOME"] == str(home / ".config")



@pytest.mark.medium
def test_agent_claude_settings_holds_settings_file_deny_rules(tmp_path):
    """Decision 12: agent_claude_settings for worker and orchestrator holds the three deny rules."""
    from src.engine_profiles import agent_claude_settings, claude_rule_path
    from src.settings_store import settings_path

    p = claude_rule_path(settings_path(os.environ))
    expected_deny = [f"Read({p})", f"Edit({p})", f"Write({p})"]

    # Worker
    worker_settings = agent_claude_settings(roots=[str(tmp_path / "wt")])
    assert worker_settings["permissions"]["deny"] == expected_deny

    # Orchestrator
    rf = str(tmp_path / "roots.json")
    orch_settings = agent_claude_settings(roots_file=rf)
    assert orch_settings["permissions"]["deny"] == expected_deny


@pytest.mark.medium
def test_prepare_agy_worker_profile_holds_settings_file_deny_grants_and_caller_deny(tmp_path):
    """Decision 12: prepare_agy_worker_profile holds settings file deny grants and caller deny."""
    from src.engine_profiles import (
        agy_folder_grant,
        prepare_agy_worker_profile,
        worker_profile_dir,
    )
    from src.settings_store import settings_path

    config = config_for(tmp_path)
    wt = str(tmp_path / "wt")
    prepare_agy_worker_profile(config, "w-1", wt, deny=["custom_rule(foo)"])

    home = worker_profile_dir(config, "agy", "w-1")
    settings_json_path = os.path.join(home, ".gemini", "antigravity-cli", "settings.json")
    with open(settings_json_path, "r", encoding="utf-8") as f:
        doc = json.load(f)

    sp = settings_path(os.environ)
    deny_rules = doc["permissions"]["deny"]
    assert "custom_rule(foo)" in deny_rules
    assert agy_folder_grant("read_file", sp) in deny_rules
    assert agy_folder_grant("write_file", sp) in deny_rules


@pytest.mark.medium
def test_write_orchestrator_folders_preserves_settings_file_deny_grants(tmp_path):
    """Fix F1: write_orchestrator_folders includes settings.json deny grants in permissions.deny."""
    from src.engine_profiles import agy_folder_grant
    from src.orchestration.orchestrator import (
        AgentRoots,
        orchestrator_profile_dir,
        write_orchestrator_folders,
    )
    from src.settings_store import settings_path

    config = config_for(tmp_path)
    run_id = "test_run_f1"
    roots = AgentRoots(write=(str(tmp_path / "repo"),), read=())
    home = orchestrator_profile_dir(config, "agy", run_id)
    os.makedirs(os.path.join(home, ".gemini", "config"), exist_ok=True)
    with open(os.path.join(home, ".gemini", "config", "mcp_config.json"), "w", encoding="utf-8") as f:
        json.dump({"mcpServers": {}}, f)

    write_orchestrator_folders(run_id, "agy", roots, engine_config=config)

    settings_file = os.path.join(home, ".gemini", "antigravity-cli", "settings.json")
    with open(settings_file, "r", encoding="utf-8") as f:
        doc = json.load(f)

    sp = settings_path(os.environ)
    expected_read = agy_folder_grant("read_file", sp)
    expected_write = agy_folder_grant("write_file", sp)
    deny_list = doc.get("permissions", {}).get("deny", [])
    assert expected_read in deny_list
    assert expected_write in deny_list

def test_agy_settings_file_deny():
    from src.engine_profiles import agy_settings_file_deny, agy_folder_grant
    from src.settings_store import settings_path

    env = {"LOCALAPPDATA": "C:/fake/appdata"}
    sp = settings_path(env)
    grants = agy_settings_file_deny(env)
    assert grants == [
        agy_folder_grant("read_file", sp),
        agy_folder_grant("write_file", sp),
    ]


@pytest.mark.medium
@pytest.mark.parametrize("writer", ["frontline", "middleman", "worker", "orchestrator"])
def test_every_agy_profile_writer_pins_agent_mode_default_and_overwrites_existing(tmp_path, writer):
    """#171: every AGY profile writer sets agentMode="" (Default mode), overwriting any prior mode,
    and never sets toolPermission="strict"."""
    from types import SimpleNamespace
    from src.engine_profiles import (
        _write_agy_home,
        middleman_profile_dir,
        prepare_agy_worker_profile,
        prepare_middleman_agy_profile,
        worker_profile_dir,
    )
    from src.middleman.access import ReadAccess
    from src.orchestration.orchestrator import (
        AgentRoots,
        orchestrator_profile_dir,
        prepare_orchestrator_profile,
        write_orchestrator_folders,
    )

    config = config_for(tmp_path)
    wt = str(tmp_path / "wt")

    if writer == "frontline":
        home = config.agy_profile_dir
        run_writer = lambda: prepare_agy_profile(config)
    elif writer == "middleman":
        home = middleman_profile_dir(config, "agy")
        run_writer = lambda: prepare_middleman_agy_profile(config, ReadAccess(roots=(wt,)))
    elif writer == "worker":
        home = worker_profile_dir(config, "agy", "w-171")
        run_writer = lambda: prepare_agy_worker_profile(config, "w-171", wt)
    else:
        run_id = "run-0171"
        repo = tmp_path / "repo"
        repo.mkdir()
        run = SimpleNamespace(run_id=run_id, repo=str(repo))
        home = orchestrator_profile_dir(config, "agy", run_id)
        run_writer = lambda: prepare_orchestrator_profile(
            run, "agy", engine_config=config,
            runs_root=tmp_path / "runs", worktree_root=tmp_path / "worktrees",
            list_chores=lambda *_a, **_k: [],
        )

    settings_file = os.path.join(home, ".gemini", "antigravity-cli", "settings.json")

    run_writer()
    doc = load(settings_file)
    assert doc["agentMode"] == ""
    assert "toolPermission" not in doc

    with open(settings_file, "w", encoding="utf-8") as f:
        json.dump({"agentMode": "auto"}, f)

    run_writer()
    doc = load(settings_file)
    assert doc["agentMode"] == ""
    assert "toolPermission" not in doc

    if writer == "orchestrator":
        with open(settings_file, "w", encoding="utf-8") as f:
            json.dump({"agentMode": "auto", "permissions": {"allow": []}}, f)
        roots = AgentRoots(write=(str(tmp_path / "repo"),), read=())
        write_orchestrator_folders("run-0171", "agy", roots, engine_config=config)
        doc = load(settings_file)
        assert doc["agentMode"] == ""
        assert "toolPermission" not in doc

    if writer == "frontline":
        _write_agy_home(config, home, settings_update={"agentMode": "auto"}, mcp_servers={})
        assert load(settings_file)["agentMode"] == ""
        assert "toolPermission" not in load(settings_file)
