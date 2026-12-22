"""
#063 MM1 step 1: `MiddlemanConfig` (defaults and overrides) and `src/middleman/access.py`, the rules
for which files the middle-man may read: the roots, the refused roots, the built-in deny list,
`.shadowcursorignore`, the walk's caps, links that must not be followed, and `build_read_access`.

Fail closed is what these tests pin: a rule the code can't enforce refuses the start (`AccessError`).
Everything runs on temp folders; nothing under the real `%LOCALAPPDATA%` or home is read.
Run: python -m pytest tests/test_middleman_access.py
"""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import MIDDLEMAN_CONFIG, MiddlemanConfig, OrchestrationConfig
from src.middleman import access
from src.middleman.access import (
    BUILTIN_DENY_PATTERNS,
    IGNORE_FILE_NAME,
    AccessError,
    DeniedPath,
    ReadAccess,
    build_read_access,
    check_root,
    compile_pattern,
    expand_denied,
    parse_ignore_file,
    resolve_read_roots,
)

MIDDLEMAN_VARIABLES = (
    "SHADOW_CURSOR_MIDDLEMAN_ENABLED",
    "SHADOW_CURSOR_MIDDLEMAN_ENGINE",
    "SHADOW_CURSOR_MIDDLEMAN_CLAUDE_MODEL",
    "SHADOW_CURSOR_MIDDLEMAN_CLAUDE_EFFORT",
    "SHADOW_CURSOR_MIDDLEMAN_AGY_MODEL",
    "SHADOW_CURSOR_MIDDLEMAN_READ_ROOTS",
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in MIDDLEMAN_VARIABLES:
        monkeypatch.delenv(name, raising=False)


def touch(base: Path, rel: str, text: str = "x") -> Path:
    path = base / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def denied_rel(root: Path, patterns) -> set[tuple[str, bool]]:
    """What expand_denied finds, as (path relative to root with `/`, is_dir)."""
    return {(Path(d.path).relative_to(root).as_posix(), d.is_dir) for d in expand_denied(str(root), patterns)}


def denied_names(root: Path, patterns) -> set[str]:
    return {rel for rel, _ in denied_rel(root, patterns)}


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A fake home folder (and an app data folder beside it), so no check sees the real ones."""
    user = tmp_path / "users" / "dev"
    user.mkdir(parents=True)
    local = user / "AppData" / "Local"
    (local / "ShadowCursor" / "engines").mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(user))
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    return user


def orchestration(target_repo=None):
    return SimpleNamespace(target_repo=target_repo)


def middleman(read_roots=()):
    return SimpleNamespace(read_roots=tuple(read_roots))


# ---- the config ---------------------------------------------------------------------------------


def test_config_defaults():
    config = MiddlemanConfig()
    assert config.enabled is True
    assert config.engine == "claude"
    assert config.claude_model == "claude-opus-5-5"
    assert config.claude_effort == "high"
    assert config.agy_model == "gemini-3.8-flash-high"
    assert config.context_limit_tokens == 120_000
    assert config.summary_trigger_fraction == 0.65
    assert config.idle_stop_sec == 1800.0
    assert config.turn_timeout_sec == 600.0
    assert config.read_roots == ()
    assert isinstance(MIDDLEMAN_CONFIG, MiddlemanConfig)


@pytest.mark.medium
def test_config_default_folders_are_under_the_app_data_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    config = MiddlemanConfig()
    assert config.workspace_dir == str(tmp_path / "ShadowCursor" / "middleman" / "workspace")
    assert config.streams_dir == str(tmp_path / "ShadowCursor" / "middleman" / "streams")


def test_each_override(monkeypatch):
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_ENABLED", "0")
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_ENGINE", "  AGY ")
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_CLAUDE_MODEL", " claude-opus-5-5 ")
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_CLAUDE_EFFORT", "medium")
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_AGY_MODEL", "gemini-3.8-flash-low")
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_READ_ROOTS", r"C:\a\b;C:\c\d")
    config = MiddlemanConfig()
    assert config.enabled is False
    assert config.engine == "agy"
    assert config.claude_model == "claude-opus-5-5"
    assert config.claude_effort == "medium"
    assert config.agy_model == "gemini-3.8-flash-low"
    assert config.read_roots == (r"C:\a\b", r"C:\c\d")


@pytest.mark.parametrize("value,expected", [("0", False), ("false", False), ("OFF", False), ("no", False),
                                            ("1", True), ("true", True), ("", True), ("   ", True)])
def test_enabled_variable(monkeypatch, value, expected):
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_ENABLED", value)
    assert MiddlemanConfig().enabled is expected


def test_blank_variables_keep_the_defaults(monkeypatch):
    for name in MIDDLEMAN_VARIABLES:
        monkeypatch.setenv(name, "   ")
    config = MiddlemanConfig()
    assert (config.enabled, config.engine, config.claude_model, config.claude_effort, config.agy_model,
            config.read_roots) == (True, "claude", "claude-opus-5-5", "high", "gemini-3.8-flash-high", ())


def test_read_roots_variable_splits_on_semicolons_and_drops_blanks(monkeypatch):
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_READ_ROOTS", r' "C:\one" ;; C:\two ;  ; /three/four ')
    assert MiddlemanConfig().read_roots == (r"C:\one", r"C:\two", "/three/four")


def test_explicit_arguments_win_over_the_variables(monkeypatch):
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_ENGINE", "agy")
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_READ_ROOTS", r"C:\env\root")
    config = MiddlemanConfig(engine="claude", read_roots=(r"C:\given\root",))
    assert config.engine == "claude" and config.read_roots == (r"C:\given\root",)


def test_limits_have_no_variable(monkeypatch):
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_CONTEXT_LIMIT_TOKENS", "5")
    config = MiddlemanConfig()
    assert config.context_limit_tokens == 120_000


# ---- which roots ----------------------------------------------------------------------------------


@pytest.mark.medium
def test_the_target_repo_is_the_default_root(home, tmp_path):
    repo = tmp_path / "work" / "repo"
    repo.mkdir(parents=True)
    assert resolve_read_roots(middleman(), orchestration(str(repo))) == [str(repo)]


@pytest.mark.medium
def test_the_working_directorys_repo_is_used_without_a_target_repo(home, tmp_path):
    repo = tmp_path / "work" / "cwdrepo"
    repo.mkdir(parents=True)
    roots = resolve_read_roots(middleman(), orchestration(None), cwd_repo=lambda: str(repo))
    assert roots == [str(repo)]
    # a blank target repo counts as none
    assert resolve_read_roots(middleman(), orchestration("  "), cwd_repo=lambda: str(repo)) == [str(repo)]


@pytest.mark.medium
def test_with_no_repo_and_no_roots_it_reads_nothing(home):
    assert resolve_read_roots(middleman(), orchestration(None), cwd_repo=lambda: None) == []
    result = build_read_access(middleman(), orchestration(None), cwd_repo=lambda: None)
    assert result == ReadAccess(roots=(), denied=())
    assert result.reads_nothing


@pytest.mark.medium
def test_configured_roots_replace_the_target_repo(home, tmp_path):
    repo = tmp_path / "work" / "repo"
    one = tmp_path / "work" / "one"
    two = tmp_path / "work" / "two"
    for folder in (repo, one, two):
        folder.mkdir(parents=True)
    roots = resolve_read_roots(middleman([str(one), str(two)]), orchestration(str(repo)))
    assert roots == [str(one), str(two)]


@pytest.mark.medium
def test_a_root_given_twice_is_granted_once(home, tmp_path):
    one = tmp_path / "work" / "one"
    one.mkdir(parents=True)
    spelled = os.path.join(str(one), "..", "one")
    assert resolve_read_roots(middleman([str(one), spelled, str(one).upper()]), orchestration()) == [str(one)]


@pytest.mark.medium
def test_the_environment_variable_feeds_the_roots(home, tmp_path, monkeypatch):
    one = tmp_path / "work" / "one"
    two = tmp_path / "work" / "two"
    one.mkdir(parents=True)
    two.mkdir(parents=True)
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_READ_ROOTS", f"{one};{two}")
    assert resolve_read_roots(MiddlemanConfig(), orchestration()) == [str(one), str(two)]


@pytest.mark.medium
def test_a_repo_found_by_git_is_resolved_for_real(home, tmp_path, monkeypatch):
    """The default lookup (no injected cwd_repo) is the one RunHost uses: git's top level."""
    repo = tmp_path / "work" / "realrepo"
    repo.mkdir(parents=True)
    if subprocess.run(["git", "init", "-q", str(repo)], capture_output=True).returncode != 0:
        pytest.skip("git is not available")
    sub = repo / "pkg"
    sub.mkdir()
    monkeypatch.chdir(sub)
    roots = resolve_read_roots(middleman(), orchestration(None))
    assert [os.path.normcase(r) for r in roots] == [os.path.normcase(str(repo.resolve()))]


# ---- refused roots --------------------------------------------------------------------------------


def refused(root, match):
    with pytest.raises(AccessError, match=match) as info:
        check_root(root)
    assert str(root) in str(info.value)  # names the folder
    with pytest.raises(AccessError, match=match):
        resolve_read_roots(middleman([root]), orchestration())
    with pytest.raises(AccessError, match=match):
        build_read_access(middleman([root]), orchestration())


@pytest.mark.medium
def test_a_relative_root_is_refused(home):
    refused("some/where", "absolute")
    refused(".", "absolute")


@pytest.mark.medium
def test_a_device_path_is_refused(home):
    refused("\\\\?\\" + str(home), "device path")


@pytest.mark.medium
def test_a_drive_root_is_refused(home):
    anchor = os.path.splitdrive(os.path.abspath(os.sep))[0] + os.sep
    refused(anchor, "drive root")


@pytest.mark.medium
def test_a_root_with_fewer_than_two_folders_is_refused(home):
    anchor = os.path.splitdrive(os.path.abspath(os.sep))[0] + os.sep
    refused(os.path.join(anchor, "one-folder-below-the-drive"), "fewer than two")


@pytest.mark.medium
def test_two_folders_below_the_drive_is_enough_for_that_rule(home, tmp_path):
    folder = tmp_path / "a" / "b"
    folder.mkdir(parents=True)
    assert check_root(str(folder)) == str(folder)


@pytest.mark.medium
def test_the_home_folder_is_refused(home):
    refused(str(home), "home folder")
    refused(str(home) + os.sep, "home folder")
    refused(str(home).upper(), "home folder")


@pytest.mark.medium
def test_a_folder_that_contains_the_home_folder_is_refused(home):
    refused(str(home.parent), "contains your home folder")


@pytest.mark.medium
def test_a_folder_inside_the_home_folder_is_allowed(home):
    project = home / "projects" / "app"
    project.mkdir(parents=True)
    assert check_root(str(project)) == str(project)


@pytest.mark.medium
def test_the_app_data_folder_is_refused_with_what_is_inside_and_around_it(home):
    local = home / "AppData" / "Local"
    refused(str(local / "ShadowCursor"), "data folder")
    refused(str(local / "ShadowCursor" / "engines"), "data folder")
    refused(str(local), "contains Shadow Cursor's own data folder")


@pytest.mark.medium
def test_a_missing_root_is_refused(home, tmp_path):
    refused(str(tmp_path / "work" / "missing"), "doesn't exist")


@pytest.mark.medium
def test_a_file_is_refused_as_a_root(home, tmp_path):
    file = touch(tmp_path / "work", "just-a-file.txt")
    refused(str(file), "isn't a folder")


@pytest.mark.medium
def test_one_bad_root_refuses_the_whole_set(home, tmp_path):
    good = tmp_path / "work" / "good"
    good.mkdir(parents=True)
    with pytest.raises(AccessError, match="doesn't exist"):
        resolve_read_roots(middleman([str(good), str(tmp_path / "work" / "missing")]), orchestration())


@pytest.mark.medium
def test_a_bad_target_repo_refuses_too(home, tmp_path):
    with pytest.raises(AccessError, match="doesn't exist"):
        resolve_read_roots(middleman(), orchestration(str(tmp_path / "work" / "missing")))
    with pytest.raises(AccessError, match="home folder"):
        resolve_read_roots(middleman(), orchestration(None), cwd_repo=lambda: str(home))


# ---- the built-in deny list ---------------------------------------------------------------------


def test_the_built_in_list_is_the_one_in_the_brief():
    assert BUILTIN_DENY_PATTERNS == (".git/", ".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12",
                                     "id_rsa*", "id_ed25519*", ".npmrc", ".pypirc", ".netrc")


@pytest.fixture
def secret_tree(tmp_path):
    root = tmp_path / "work" / "repo"
    for rel in ("ok.txt", "src/app.py", "src/notes.env.txt", "envfile", "keys.txt",
                ".env", ".env.local", "deep/er/.env.production", "certs/server.pem", "certs/CLIENT.KEY",
                "certs/a.pfx", "certs/b.p12", ".ssh/id_rsa", ".ssh/id_rsa.pub", ".ssh/id_ed25519",
                ".ssh/id_ed25519.pub", ".npmrc", "web/.npmrc", ".pypirc", ".netrc", ".git/config",
                ".git/hooks/pre-commit", "sub/.git/config"):
        touch(root, rel)
    return root


@pytest.mark.medium
def test_the_built_in_list_denies_each_kind_of_secret_and_nothing_else(secret_tree):
    found = denied_rel(secret_tree, BUILTIN_DENY_PATTERNS)
    assert found == {
        (".env", False), (".env.local", False), ("deep/er/.env.production", False),
        ("certs/server.pem", False), ("certs/CLIENT.KEY", False), ("certs/a.pfx", False), ("certs/b.p12", False),
        (".ssh/id_rsa", False), (".ssh/id_rsa.pub", False), (".ssh/id_ed25519", False),
        (".ssh/id_ed25519.pub", False),
        (".npmrc", False), ("web/.npmrc", False), (".pypirc", False), (".netrc", False),
        (".git", True), ("sub/.git", True),
    }


@pytest.mark.medium
def test_the_built_in_list_applies_with_no_ignore_file_and_with_one(secret_tree):
    first = build_read_access(middleman([str(secret_tree)]), orchestration())
    assert not (secret_tree / IGNORE_FILE_NAME).exists()
    touch(secret_tree, IGNORE_FILE_NAME, "ok.txt\n")
    second = build_read_access(middleman([str(secret_tree)]), orchestration())
    paths_first = {d.path for d in first.denied}
    paths_second = {d.path for d in second.denied}
    assert paths_first < paths_second  # the ignore file adds to the list, never replaces it
    assert str(secret_tree / ".env") in paths_second
    assert str(secret_tree / "ok.txt") in paths_second


@pytest.mark.medium
def test_an_ignore_file_that_tries_to_allow_a_secret_refuses(secret_tree):
    touch(secret_tree, IGNORE_FILE_NAME, "!.env\n")
    with pytest.raises(AccessError, match="negation"):
        build_read_access(middleman([str(secret_tree)]), orchestration())


@pytest.mark.medium
def test_matching_ignores_case(tmp_path):
    root = tmp_path / "work" / "repo"
    touch(root, "SERVER.PEM")
    touch(root, "Id_Rsa")
    touch(root, ".NPMRC")
    assert denied_names(root, BUILTIN_DENY_PATTERNS) == {"SERVER.PEM", "Id_Rsa", ".NPMRC"}


# ---- each pattern form ----------------------------------------------------------------------------


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "work" / "repo"
    for rel in ("top.log", "a/top.log", "a/b/top.log", "a/b/c/keep.txt", "build/out.bin", "build/sub/deep.bin",
                "src/build/gen.py", "docs/secret.txt", "src/docs/secret.txt", "src/main.py", "notes.md",
                "a/x/y/z/file.txt", "a/z/file.txt", "a/file.txt", "q1.txt", "q22.txt", "qq.txt",
                "data/raw/one.csv", "data/other/two.csv", "data/three.csv", "docs/readme.md"):
        touch(root, rel)
    touch(root, "thing", "a file called thing")
    (root / "folder").mkdir()
    touch(root, "folder/thing", "a file called thing inside folder")
    touch(root, "deep/folder/item", "x")
    return root


@pytest.mark.medium
def test_a_name_without_a_slash_matches_at_any_depth(tree):
    assert denied_names(tree, ["top.log"]) == {"top.log", "a/top.log", "a/b/top.log"}


@pytest.mark.medium
def test_a_name_matches_a_file_or_a_folder(tree):
    assert denied_rel(tree, ["thing"]) == {("thing", False), ("folder/thing", False)}
    assert denied_rel(tree, ["build"]) == {("build", True), ("src/build", True)}


@pytest.mark.medium
def test_a_trailing_slash_means_folders_only(tree):
    assert denied_rel(tree, ["thing/"]) == set()
    assert denied_rel(tree, ["build/"]) == {("build", True), ("src/build", True)}


@pytest.mark.medium
def test_a_matched_folder_is_returned_once_and_not_walked_into(tree):
    found = denied_rel(tree, ["build/", "*.bin", "deep.bin", "out.bin"])
    assert found == {("build", True), ("src/build", True)}  # build/out.bin and build/sub/deep.bin are inside


@pytest.mark.medium
def test_a_slash_anchors_the_pattern_at_the_root(tree):
    assert denied_names(tree, ["docs/secret.txt"]) == {"docs/secret.txt"}
    assert denied_names(tree, ["/top.log"]) == {"top.log"}
    assert denied_names(tree, ["/docs/"]) == {"docs"}
    assert denied_names(tree, ["/build"]) == {"build"}


@pytest.mark.medium
def test_star_and_question_mark_stay_inside_one_segment(tree):
    assert denied_names(tree, ["q?.txt"]) == {"q1.txt", "qq.txt"}
    assert denied_names(tree, ["q*.txt"]) == {"q1.txt", "q22.txt", "qq.txt"}
    assert denied_names(tree, ["data/*.csv"]) == {"data/three.csv"}
    assert denied_names(tree, ["data/*/one.csv"]) == {"data/raw/one.csv"}


@pytest.mark.medium
def test_a_star_matches_a_dotfile_and_an_empty_stretch(tmp_path):
    root = tmp_path / "work" / "repo"
    for rel in (".hidden.bak", "plain.bak", ".bak"):
        touch(root, rel)
    assert denied_names(root, ["*.bak"]) == {".hidden.bak", "plain.bak", ".bak"}


@pytest.mark.medium
def test_a_double_star_segment_matches_any_number_of_folders_including_none(tree):
    assert denied_names(tree, ["**/keep.txt"]) == {"a/b/c/keep.txt"}
    assert denied_names(tree, ["**/top.log"]) == {"top.log", "a/top.log", "a/b/top.log"}
    assert denied_names(tree, ["a/**/file.txt"]) == {"a/file.txt", "a/x/y/z/file.txt", "a/z/file.txt"}
    assert denied_names(tree, ["a/**/z/file.txt"]) == {"a/x/y/z/file.txt", "a/z/file.txt"}


@pytest.mark.medium
def test_a_trailing_double_star_denies_the_folder_and_everything_in_it(tree):
    assert denied_rel(tree, ["build/**"]) == {("build", True)}
    assert denied_rel(tree, ["a/b/**"]) == {("a/b", True)}
    assert denied_rel(tree, ["docs/**"]) == {("docs", True)}  # anchored: not src/docs


@pytest.mark.medium
def test_a_double_star_inside_a_segment_is_refused(tree):
    # git lets such a ** cross folders (`d**/secret.txt` ignores dir/sub/secret.txt); a name match
    # can't say that, so the form is refused like [...] and ! are (#063 MM1 review, finding 5).
    for pattern in ("q**.txt", "d**/secret.txt", "x**/baz.txt", "a**/b", "**a/b", "a/b**", "***"):
        with pytest.raises(AccessError, match=r"\*\* inside a longer name"):
            expand_denied(str(tree), [pattern])
    touch(tree, IGNORE_FILE_NAME, "# comment\nd**/secret.txt\n")
    with pytest.raises(AccessError, match=r"line 2.*d\*\*/secret.txt"):
        parse_ignore_file(str(tree))


@pytest.mark.medium
def test_a_lone_double_star_denies_everything_at_the_top_level(tree):
    assert denied_names(tree, ["**"]) == {p.name for p in tree.iterdir()}


@pytest.mark.medium
def test_blank_lines_and_comments_are_skipped_in_the_ignore_file(tree):
    touch(tree, IGNORE_FILE_NAME, "# a comment\n\n   \n  # an indented comment\ntop.log   \n/notes.md\r\n")
    assert parse_ignore_file(str(tree)) == ["top.log", "/notes.md"]
    found = {Path(d.path).relative_to(tree).as_posix() for d in expand_denied(str(tree), parse_ignore_file(str(tree)))}
    assert found == {"top.log", "a/top.log", "a/b/top.log", "notes.md"}


@pytest.mark.medium
def test_the_ignore_file_may_start_with_a_byte_order_mark_and_use_crlf(tree):
    (tree / IGNORE_FILE_NAME).write_bytes(b"\xef\xbb\xbftop.log\r\nbuild/\r\n")
    assert parse_ignore_file(str(tree)) == ["top.log", "build/"]


@pytest.mark.medium
def test_no_ignore_file_means_no_extra_patterns(tree):
    assert parse_ignore_file(str(tree)) == []


@pytest.mark.medium
def test_the_walk_is_in_path_order_and_has_no_duplicates(tree):
    found = expand_denied(str(tree), ["top.log", "*.log", "a/top.log"])
    paths = [d.path for d in found]
    assert paths == sorted(paths, key=os.path.normcase) and len(paths) == len(set(paths))
    assert all(isinstance(d, DeniedPath) and os.path.isabs(d.path) for d in found)


# ---- negation and lines the parser can't handle ---------------------------------------------------


@pytest.mark.medium
def test_a_negation_refuses_naming_the_file_the_line_number_and_the_line(tree):
    touch(tree, IGNORE_FILE_NAME, "# keep\nbuild/\n\n!build/keep.txt\n")
    with pytest.raises(AccessError) as info:
        parse_ignore_file(str(tree))
    message = str(info.value)
    assert str(tree / IGNORE_FILE_NAME) in message and "line 4" in message and "!build/keep.txt" in message
    with pytest.raises(AccessError):
        build_read_access(middleman([str(tree)]), orchestration())


@pytest.mark.medium
@pytest.mark.parametrize("line", ["[abc].txt", "a[0-9]", "weird]", "a\\b", "\\#literal", "a//b", "//", "/",
                                  "../outside", "a/../b", "./x", "a/./b"])
def test_a_line_outside_the_supported_subset_refuses(tree, line):
    touch(tree, IGNORE_FILE_NAME, f"top.log\n{line}\n")
    with pytest.raises(AccessError) as info:
        parse_ignore_file(str(tree))
    assert "line 2" in str(info.value) and repr(line) in str(info.value)


def test_compile_pattern_rejects_what_it_cannot_enforce():
    for bad in ("", "  ", "!x", "[a]", "a\\b", "a//b", "..", "x/./y"):
        with pytest.raises(ValueError):
            compile_pattern(bad)


@pytest.mark.medium
def test_expand_denied_refuses_a_bad_pattern_too(tree):
    with pytest.raises(AccessError, match="negation"):
        expand_denied(str(tree), ["top.log", "!top.log"])


@pytest.mark.medium
def test_an_ignore_file_that_cannot_be_read_refuses(tree):
    (tree / IGNORE_FILE_NAME).write_bytes(b"\xff\xfe\x00bad bytes \x80\x81")
    with pytest.raises(AccessError, match="Can't read"):
        parse_ignore_file(str(tree))
    (tree / IGNORE_FILE_NAME).unlink()
    (tree / IGNORE_FILE_NAME).mkdir()  # a folder where the file should be
    with pytest.raises(AccessError, match="Can't read"):
        parse_ignore_file(str(tree))


# ---- the caps ---------------------------------------------------------------------------------------


def test_the_caps_are_module_constants():
    assert access.MAX_WALK_ENTRIES == 200_000
    assert access.MAX_DENIED_MATCHES == 5_000


@pytest.mark.medium
def test_too_many_entries_refuses_naming_the_root(tmp_path, monkeypatch):
    root = tmp_path / "work" / "big"
    for number in range(12):
        touch(root, f"f{number}.txt")
    monkeypatch.setattr(access, "MAX_WALK_ENTRIES", 10)
    with pytest.raises(AccessError) as info:
        expand_denied(str(root), ["*.nothing"])
    assert str(root) in str(info.value) and IGNORE_FILE_NAME in str(info.value)


@pytest.mark.medium
def test_exactly_the_cap_is_allowed_and_a_matched_folder_is_one_entry(tmp_path, monkeypatch):
    root = tmp_path / "work" / "big"
    for number in range(5):
        touch(root, f"f{number}.txt")
    for number in range(50):
        touch(root, f"node_modules/p{number}.js")
    monkeypatch.setattr(access, "MAX_WALK_ENTRIES", 6)  # 5 files + the folder itself
    assert denied_rel(root, ["node_modules/"]) == {("node_modules", True)}


@pytest.mark.medium
def test_too_many_matches_refuses_naming_the_root(tmp_path, monkeypatch):
    root = tmp_path / "work" / "keys"
    for number in range(6):
        touch(root, f"k{number}.pem")
    monkeypatch.setattr(access, "MAX_DENIED_MATCHES", 5)
    with pytest.raises(AccessError) as info:
        build_read_access(middleman([str(root)]), orchestration())
    assert str(root) in str(info.value)
    monkeypatch.setattr(access, "MAX_DENIED_MATCHES", 6)
    assert len(build_read_access(middleman([str(root)]), orchestration()).denied) == 6


@pytest.mark.medium
def test_a_folder_that_cannot_be_read_refuses(tmp_path, monkeypatch):
    root = tmp_path / "work" / "repo"
    touch(root, "locked/file.txt")
    real_scandir = os.scandir

    def deny_locked(path):
        if os.path.basename(os.fspath(path)) == "locked":
            raise PermissionError(13, "Access is denied")
        return real_scandir(path)

    monkeypatch.setattr(access.os, "scandir", deny_locked)
    with pytest.raises(AccessError, match="can't read the folder"):
        expand_denied(str(root), [".env"])


# ---- links are never followed -----------------------------------------------------------------------


def make_symlink(link: Path, target: Path):
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError, AttributeError):
        pytest.skip("this platform or account can't create symlinks")


def make_junction(link: Path, target: Path):
    if os.name != "nt":
        pytest.skip("junctions are a Windows feature")
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
    if result.returncode != 0:
        pytest.skip("can't create a junction here")


def make_link(link: Path, target: Path):
    """A link to a folder: a symlink where this account can make one, else a junction (Windows)."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError, AttributeError):
        pass
    make_junction(link, target)


@pytest.fixture
def outside(tmp_path):
    folder = tmp_path / "elsewhere"
    touch(folder, ".env")
    touch(folder, "deep/server.pem")
    touch(folder, "plain.txt")
    return folder


@pytest.mark.medium
def test_a_symlink_to_a_folder_outside_is_not_followed(tmp_path, outside):
    root = tmp_path / "work" / "repo"
    touch(root, "ok.txt")
    touch(root, ".env")
    make_symlink(root / "linked", outside)
    found = denied_names(root, BUILTIN_DENY_PATTERNS)
    # Nothing from `elsewhere` and no walk through `linked`; the link itself is denied (finding 8).
    assert found == {".env", "linked"}


@pytest.mark.medium
def test_a_junction_to_a_folder_outside_is_not_followed(tmp_path, outside):
    root = tmp_path / "work" / "repo"
    touch(root, ".env")
    make_junction(root / "joined", outside)
    # No walk through `joined` (nothing from `elsewhere`); the link itself is denied (finding 8).
    assert denied_names(root, BUILTIN_DENY_PATTERNS) == {".env", "joined"}


@pytest.mark.medium
def test_a_link_whose_own_name_matches_is_denied_as_itself(tmp_path, outside):
    root = tmp_path / "work" / "repo"
    root.mkdir(parents=True)
    make_symlink(root / "creds.pem", outside)  # a link to a folder, named like a key
    make_symlink(root / ".git", outside)  # a link where only a folder would match `.git/`
    assert denied_names(root, BUILTIN_DENY_PATTERNS) == {"creds.pem", ".git"}


@pytest.mark.medium
def test_a_junction_named_like_a_secret_is_denied_as_itself(tmp_path, outside):
    root = tmp_path / "work" / "repo"
    root.mkdir(parents=True)
    make_junction(root / ".git", outside)
    assert denied_rel(root, BUILTIN_DENY_PATTERNS) == {(".git", True)}


@pytest.mark.medium
def test_a_root_that_is_itself_a_link_is_walked(tmp_path, home):
    real = tmp_path / "work" / "real"
    touch(real, ".env")
    make_symlink(tmp_path / "work" / "alias", real)
    found = expand_denied(str(tmp_path / "work" / "alias"), BUILTIN_DENY_PATTERNS)
    assert [os.path.basename(d.path) for d in found] == [".env"]


# ---- build_read_access ------------------------------------------------------------------------------


@pytest.mark.medium
def test_build_read_access_puts_the_roots_and_the_denied_paths_together(home, tmp_path):
    root = tmp_path / "work" / "repo"
    for rel in ("ok.txt", "src/app.py", ".env", "secrets/api.txt", "secrets/deep/more.txt", "logs/a.log", "src/x.log"):
        touch(root, rel)
    touch(root, IGNORE_FILE_NAME, "# private\nsecrets/\n*.log\n")
    result = build_read_access(middleman([str(root)]), orchestration())
    assert isinstance(result, ReadAccess) and not result.reads_nothing
    assert result.roots == (str(root),)
    assert {(Path(d.path).relative_to(root).as_posix(), d.is_dir) for d in result.denied} == {
        (".env", False), ("secrets", True), ("logs/a.log", False), ("src/x.log", False)}
    assert all(os.path.isabs(d.path) for d in result.denied)


def test_read_access_is_frozen_and_holds_tuples():
    result = ReadAccess(roots=["a"], denied=[DeniedPath("a/.env", False)])
    assert result.roots == ("a",) and result.denied == (DeniedPath("a/.env", False),)
    with pytest.raises(Exception):
        result.roots = ()


@pytest.mark.medium
def test_each_roots_ignore_file_applies_to_that_root_only(home, tmp_path):
    one = tmp_path / "work" / "one"
    two = tmp_path / "work" / "two"
    touch(one, "private.txt")
    touch(two, "private.txt")
    touch(one, IGNORE_FILE_NAME, "private.txt\n")
    result = build_read_access(middleman([str(one), str(two)]), orchestration())
    assert {d.path for d in result.denied} == {str(one / "private.txt")}


@pytest.mark.medium
def test_the_ignore_file_of_a_nested_root_denies_its_files_under_the_outer_root_too(home, tmp_path):
    outer = tmp_path / "work" / "outer"
    inner = outer / "inner"
    touch(inner, "private.txt")
    touch(inner, IGNORE_FILE_NAME, "private.txt\n")
    result = build_read_access(middleman([str(outer), str(inner)]), orchestration())
    assert {d.path for d in result.denied} == {str(inner / "private.txt")}


@pytest.mark.medium
def test_a_path_denied_under_two_roots_is_listed_once(home, tmp_path):
    outer = tmp_path / "work" / "outer"
    touch(outer, "inner/.env")
    result = build_read_access(middleman([str(outer), str(outer / "inner")]), orchestration())
    assert [d.path for d in result.denied] == [str(outer / "inner" / ".env")]


@pytest.mark.medium
def test_the_access_is_rebuilt_from_the_files_each_time(home, tmp_path):
    root = tmp_path / "work" / "repo"
    touch(root, "ok.txt")
    touch(root, "later.txt")
    assert build_read_access(middleman([str(root)]), orchestration()).denied == ()
    touch(root, IGNORE_FILE_NAME, "later.txt\n")
    again = build_read_access(middleman([str(root)]), orchestration())
    assert [d.path for d in again.denied] == [str(root / "later.txt")]
    touch(root, ".env")  # created after: covered by the next build, not this one
    assert str(root / ".env") not in {d.path for d in again.denied}
    assert str(root / ".env") in {d.path for d in build_read_access(middleman([str(root)]), orchestration()).denied}


@pytest.mark.medium
def test_build_with_the_real_config_classes(home, tmp_path):
    root = tmp_path / "work" / "repo"
    touch(root, ".env")
    result = build_read_access(MiddlemanConfig(read_roots=(str(root),)), OrchestrationConfig(target_repo=None))
    assert result.roots == (str(root),) and [d.path for d in result.denied] == [str(root / ".env")]


@pytest.mark.medium
def test_an_entry_reported_as_a_link_is_never_walked_into(tmp_path, monkeypatch):
    """The symlink tests skip where symlinks can't be made; this pins the walker's side of it
    with a folder the link check calls a link."""
    root = tmp_path / "work" / "repo"
    touch(root, "linked/.env")
    touch(root, "plain/.env")
    real = access._is_link
    monkeypatch.setattr(access, "_is_link", lambda entry: entry.name == "linked" or real(entry))
    # `linked/.env` isn't found (no walk into it); `linked` itself is denied (finding 8).
    assert denied_names(root, BUILTIN_DENY_PATTERNS) == {"linked", "plain/.env"}


@pytest.mark.medium
def test_a_unc_root_is_refused_by_the_access_rules(home):
    refused(r"\\server\share\projects\app", "UNC")
    refused("//server/share/projects/app", "UNC")


# ---- the review's fixes (#063 MM1 fix round, step A) -----------------------------------------------

windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows path forms")


@pytest.mark.medium
def test_a_device_or_unc_root_in_any_mix_of_slashes_is_refused(home):
    """Finding 1: the prefix tests ran on the text as typed, so a mixed spelling slipped past."""
    tail = str(home).replace("\\", "/")
    for spelling in ("/\\?\\" + tail, "\\/?/" + tail, "//?\\" + tail, "\\\\?/" + tail,
                     "/\\.\\" + tail, "\\/./" + tail):
        refused(spelling, "device path")
    for spelling in ("\\/server/share/projects/app", "/\\server\\share\\projects\\app", "\\//server/share/a/b"):
        refused(spelling, "UNC")
    app = str(home / "AppData" / "Local" / "ShadowCursor").replace("\\", "/")
    refused("/\\?\\" + app, "device path")


@pytest.mark.medium
@windows_only
def test_a_drive_part_that_is_not_a_plain_letter_is_refused(home):
    refused("1:\\projects\\app", "plain drive letter")
    refused("1:/projects/app", "plain drive letter")


@pytest.mark.medium
@windows_only
def test_a_root_with_a_trailing_space_gets_its_ignore_file_applied(home, tmp_path):
    """Finding 2: the trailing space stayed in the path the ignore file was looked up at."""
    root = tmp_path / "work" / "repo"
    touch(root, "secrets/api.txt")
    touch(root, IGNORE_FILE_NAME, "secrets/\n")
    for spelling in (str(root) + " ", str(root) + " \\", str(root) + ".", str(root) + "\\ "):
        result = build_read_access(middleman([spelling]), orchestration())
        assert result.roots == (os.path.realpath(root),), spelling
        assert [os.path.basename(d.path) for d in result.denied] == ["secrets"], spelling


@pytest.mark.medium
@windows_only
def test_the_roots_and_the_denied_paths_are_the_real_spelling(home, tmp_path):
    """Finding 3: another case, a junction and an 8.3 name each used to reach the rules as typed."""
    import ctypes

    real = Path(os.path.realpath(tmp_path / "Work" / "Real Repository"))
    touch(real, ".env")
    spellings = {"another case": str(real).lower(), "upper case": str(real).upper()}
    link = tmp_path / "Work" / "link"
    make_junction(link, real)
    spellings["a junction"] = str(link)
    buffer = ctypes.create_unicode_buffer(1024)
    if ctypes.windll.kernel32.GetShortPathNameW(str(real), buffer, 1024) and buffer.value != str(real):
        spellings["an 8.3 name"] = buffer.value
    for label, spelling in spellings.items():
        result = build_read_access(middleman([spelling]), orchestration())
        assert result.roots == (str(real),), label
        assert [d.path for d in result.denied] == [str(real / ".env")], label
        assert check_root(spelling) == str(real), label


@pytest.mark.medium
def test_check_root_returns_the_real_path_of_a_link(home, tmp_path):
    real = tmp_path / "work" / "real"
    touch(real, "a.txt")
    make_link(tmp_path / "work" / "alias", real)
    assert check_root(str(tmp_path / "work" / "alias")) == os.path.realpath(real)


@pytest.mark.medium
def test_a_link_that_resolves_into_the_home_folder_or_the_data_folder_is_refused(home, tmp_path):
    (tmp_path / "work").mkdir(exist_ok=True)
    make_link(tmp_path / "work" / "to-home", home)
    refused(str(tmp_path / "work" / "to-home"), "home folder")
    data = home / "AppData" / "Local" / "ShadowCursor" / "engines"
    make_link(tmp_path / "work" / "to-data", data)
    refused(str(tmp_path / "work" / "to-data"), "data folder")


@pytest.mark.medium
def test_a_trailing_double_star_segment_that_is_doubled_denies_everything_under_it(tmp_path):
    """Finding 4: `dir/**/**` used to leave the files directly inside `dir` readable."""
    root = tmp_path / "work" / "repo"
    for rel in ("top.txt", "dir/direct.txt", "dir/sub/deep.txt", "other/x.txt"):
        touch(root, rel)
    assert denied_rel(root, ["dir/**/**"]) == {("dir", True)}
    assert denied_rel(root, ["dir/**/**/**"]) == {("dir", True)}
    assert denied_rel(root, ["**/dir/**/**"]) == {("dir", True)}
    for pattern in ("**/**", "/**/**", "**/**/**"):
        assert denied_names(root, [pattern]) == {"top.txt", "dir", "other"}, pattern


@pytest.mark.medium
def test_a_run_of_double_star_segments_in_the_middle_is_one(tree):
    assert denied_names(tree, ["a/**/**/z/file.txt"]) == denied_names(tree, ["a/**/z/file.txt"])
    assert denied_names(tree, ["**/**/keep.txt"]) == {"a/b/c/keep.txt"}


def write_ignore(root: Path, data: bytes):
    root.mkdir(parents=True, exist_ok=True)
    (root / IGNORE_FILE_NAME).write_bytes(data)


@pytest.mark.medium
def test_a_rule_file_that_is_not_utf8_refuses(tmp_path):
    """Finding 6: a UTF-16 file without a byte order mark decodes as NUL-filled lines; one with
    one isn't valid UTF-8 at all."""
    root = tmp_path / "work" / "repo"
    touch(root, "notes.txt")
    write_ignore(root, "notes.txt\n".encode("utf-16-le"))
    with pytest.raises(AccessError, match="control character"):
        parse_ignore_file(str(root))
    write_ignore(root, "notes.txt\n".encode("utf-16"))
    with pytest.raises(AccessError, match="Can't read"):
        parse_ignore_file(str(root))
    write_ignore(root, b"notes.txt\n\xff\xfe\n")
    with pytest.raises(AccessError, match="Can't read"):
        parse_ignore_file(str(root))
    write_ignore(root, b"notes.txt\x00\n")
    with pytest.raises(AccessError, match=r"line 1.*control character"):
        build_read_access(middleman([str(root)]), orchestration())


@pytest.mark.medium
def test_a_line_that_can_never_match_a_file_name_refuses(tmp_path):
    root = tmp_path / "work" / "repo"
    touch(root, "notes.txt")
    for line in ("C:/work/repo/notes.txt", '"notes.txt"', "a<b", "a>b", "a|b", "no:colon", "tab\tinside",
                 "bell\x07", "del\x7f"):
        with pytest.raises(access._PatternError, match="could never match"):
            compile_pattern(line)
        write_ignore(root, ("# first\n" + line + "\n").encode("utf-8"))
        with pytest.raises(AccessError, match=r"line 2"):
            build_read_access(middleman([str(root)]), orchestration())


@pytest.mark.medium
def test_a_name_with_a_space_still_matches(tmp_path):
    root = tmp_path / "work" / "repo"
    touch(root, "my notes.txt")
    assert denied_names(root, ["my notes.txt", "my*.txt"]) == {"my notes.txt"}


@pytest.mark.medium
def test_an_ignore_file_in_a_sub_folder_refuses_the_start(tmp_path):
    """Finding 7: only the root's own file is read; a nested one is a rule the app doesn't enforce."""
    root = tmp_path / "work" / "repo"
    touch(root, "sub/private.txt")
    touch(root, "sub/" + IGNORE_FILE_NAME, "private.txt\n")
    with pytest.raises(AccessError, match="doesn't read") as info:
        build_read_access(middleman([str(root)]), orchestration())
    assert str(root / "sub" / IGNORE_FILE_NAME) in str(info.value)
    assert "move its lines" in str(info.value).lower()
    touch(root, "deep/er/" + IGNORE_FILE_NAME.upper(), "x\n")
    (root / "sub" / IGNORE_FILE_NAME).unlink()
    with pytest.raises(AccessError, match="doesn't read"):
        expand_denied(str(root), [])


@pytest.mark.medium
def test_a_renamed_rule_file_in_the_top_folder_refuses_the_start(tmp_path):
    # (A name ending in a dot isn't tried: Windows drops the dot, and the file is then the real one.)
    for index, name in enumerate((IGNORE_FILE_NAME + ".txt", IGNORE_FILE_NAME + ".bak", IGNORE_FILE_NAME + ".TXT")):
        root = tmp_path / "work" / f"repo-{index}"
        touch(root, "private.txt")
        touch(root, name, "private.txt\n")
        with pytest.raises(AccessError, match="isn't named") as info:
            build_read_access(middleman([str(root)]), orchestration())
        assert name in str(info.value) and IGNORE_FILE_NAME in str(info.value)


@pytest.mark.medium
def test_a_rule_file_lookalike_below_the_top_folder_is_an_ordinary_file(tmp_path):
    root = tmp_path / "work" / "repo"
    touch(root, "sub/" + IGNORE_FILE_NAME + ".txt", "x\n")  # not named like the file, not at the top
    touch(root, "sub/not" + IGNORE_FILE_NAME, "x\n")
    assert expand_denied(str(root), []) == []


@pytest.mark.medium
def test_a_nested_roots_own_ignore_file_stays_allowed_and_another_one_inside_it_does_not(home, tmp_path):
    outer = tmp_path / "work" / "outer"
    inner = outer / "inner"
    touch(inner, "private.txt")
    touch(inner, IGNORE_FILE_NAME, "private.txt\n")
    result = build_read_access(middleman([str(outer), str(inner)]), orchestration())
    assert [d.path for d in result.denied] == [str(inner / "private.txt")]
    touch(inner, "deeper/" + IGNORE_FILE_NAME, "x\n")
    with pytest.raises(AccessError, match="doesn't read"):
        build_read_access(middleman([str(outer), str(inner)]), orchestration())
    # Without the nested root being granted too, its top-level file is below the outer root's top.
    (inner / "deeper" / IGNORE_FILE_NAME).unlink()
    with pytest.raises(AccessError, match="doesn't read"):
        build_read_access(middleman([str(outer)]), orchestration())


def pretend_links(monkeypatch, *names):
    real = access._is_link
    monkeypatch.setattr(access, "_is_link", lambda entry: entry.name in names or real(entry))


@pytest.mark.medium
def test_every_link_the_walk_meets_is_denied(tmp_path, monkeypatch):
    """Finding 8: a link is a second spelling of what it points at, and nothing under it was
    checked. A link to a folder is denied as a folder (everything under it), one to a file as a
    file, and a link that nothing else matches is denied too. Run with entries the walker is told
    are links, so it holds where this account can't make real ones."""
    root = tmp_path / "work" / "repo"
    touch(root, "secrets/api.txt")
    touch(root, "docs/readme.md")
    touch(root, "docs/alias/note.txt")  # stands in for a folder link
    touch(root, "docs/shortcut.txt")  # stands in for a link to a file
    pretend_links(monkeypatch, "alias", "shortcut.txt")
    found = denied_rel(root, ["secrets/"])
    assert found == {("secrets", True), ("docs/alias", True), ("docs/shortcut.txt", False)}


@pytest.mark.medium
def test_a_junction_and_a_symlink_inside_the_root_are_denied(tmp_path, outside):
    root = tmp_path / "work" / "repo"
    touch(root, "secrets/api.txt")
    touch(root, IGNORE_FILE_NAME, "secrets/\n")
    touch(root, "docs/readme.md")
    make_junction(root / "docs" / "alias", root / "secrets")
    make_junction(root / "docs" / "out", outside)
    result = build_read_access(middleman([str(root)]), orchestration())
    assert {(Path(d.path).relative_to(root).as_posix(), d.is_dir) for d in result.denied} == {
        ("secrets", True), ("docs/alias", True), ("docs/out", True)}


@pytest.mark.medium
def test_a_symlink_to_a_file_inside_the_root_is_denied_as_a_file(tmp_path, outside):
    root = tmp_path / "work" / "repo"
    touch(root, "ok.txt")
    make_symlink(root / "peek.txt", outside / "plain.txt")
    assert denied_rel(root, []) == {("peek.txt", False)}


@pytest.mark.medium
def test_links_count_toward_the_match_cap(tmp_path, monkeypatch):
    root = tmp_path / "work" / "repo"
    for name in ("one", "two", "three"):
        touch(root, name + "/x.txt")
    pretend_links(monkeypatch, "one", "two", "three")
    monkeypatch.setattr(access, "MAX_DENIED_MATCHES", 2)
    with pytest.raises(AccessError, match="links count"):
        expand_denied(str(root), [])
    monkeypatch.setattr(access, "MAX_DENIED_MATCHES", 3)
    assert len(expand_denied(str(root), [])) == 3


# ---- patterns on the access (#063 MM5a step 1, decision 8) -----------------------------------------------


def test_read_access_has_no_patterns_by_default_and_equals_the_old_form():
    plain = ReadAccess(roots=["a"], denied=[DeniedPath("a/.env", False)])
    assert plain.patterns == ()
    assert plain == ReadAccess(roots=("a",), denied=(DeniedPath("a/.env", False),), patterns=())
    assert ReadAccess() == ReadAccess(roots=(), denied=(), patterns=())
    assert plain.reads_nothing is False and ReadAccess().reads_nothing is True


def test_patterns_are_frozen_pairs_of_a_root_and_its_lines():
    result = ReadAccess(roots=["a"], patterns=[["a", ["x/", "*.log"]]])
    assert result.patterns == (("a", ("x/", "*.log")),)
    assert hash(result) == hash(ReadAccess(roots=("a",), patterns=(("a", ("x/", "*.log")),)))
    with pytest.raises(Exception):
        result.patterns = ()


@pytest.mark.medium
def test_build_read_access_records_each_roots_built_in_list_and_ignore_lines(home, tmp_path):
    one = tmp_path / "work" / "one"
    two = tmp_path / "work" / "two"
    touch(one, IGNORE_FILE_NAME, "# a comment\n\nsecrets/\n*.log\n")
    touch(two, "ok.txt")
    result = build_read_access(middleman([str(one), str(two)]), orchestration())
    assert result.patterns == (
        (str(one), (*BUILTIN_DENY_PATTERNS, "secrets/", "*.log")),
        (str(two), BUILTIN_DENY_PATTERNS),
    )
    assert result.patterns_for(str(one)) == (*BUILTIN_DENY_PATTERNS, "secrets/", "*.log")
    assert result.patterns_for(str(two)) == BUILTIN_DENY_PATTERNS


@pytest.mark.medium
def test_the_recorded_patterns_are_the_ones_the_walk_used(home, tmp_path):
    root = tmp_path / "work" / "repo"
    touch(root, "a.log")
    touch(root, IGNORE_FILE_NAME, "*.log\n")
    result = build_read_access(middleman([str(root)]), orchestration())
    lines = result.patterns_for(str(root))
    assert {d.path for d in result.denied} == {d.path for d in expand_denied(str(root), lines)} == {str(root / "a.log")}


@pytest.mark.medium
def test_patterns_for_finds_a_root_by_any_spelling_and_falls_back_to_the_built_in_list(home, tmp_path):
    root = tmp_path / "work" / "repo"
    touch(root, IGNORE_FILE_NAME, "extra/\n")
    result = build_read_access(middleman([str(root)]), orchestration())
    assert result.patterns_for(str(root).upper()) == result.patterns_for(str(root)) == (*BUILTIN_DENY_PATTERNS, "extra/")
    # a root with nothing recorded (a hand-built access) still has the built-in rules, never none
    hand_built = ReadAccess(roots=(os.path.join(os.sep, "x", "y"),))
    assert hand_built.patterns_for(hand_built.roots[0]) == BUILTIN_DENY_PATTERNS
    assert result.patterns_for(str(tmp_path / "work" / "other")) == BUILTIN_DENY_PATTERNS


@pytest.mark.medium
def test_the_patterns_are_a_snapshot_of_the_start(home, tmp_path):
    root = tmp_path / "work" / "repo"
    touch(root, "ok.txt")
    first = build_read_access(middleman([str(root)]), orchestration())
    touch(root, IGNORE_FILE_NAME, "later/\n")  # written after the access was built
    assert first.patterns_for(str(root)) == BUILTIN_DENY_PATTERNS
    assert build_read_access(middleman([str(root)]), orchestration()).patterns_for(str(root))[-1] == "later/"


@pytest.mark.medium
def test_a_nested_root_has_its_own_patterns_and_the_outer_one_does_not_gain_them(home, tmp_path):
    outer = tmp_path / "work" / "outer"
    inner = outer / "inner"
    touch(inner, IGNORE_FILE_NAME, "private.txt\n")
    result = build_read_access(middleman([str(outer), str(inner)]), orchestration())
    assert result.patterns_for(str(outer)) == BUILTIN_DENY_PATTERNS
    assert result.patterns_for(str(inner)) == (*BUILTIN_DENY_PATTERNS, "private.txt")


@pytest.mark.medium
def test_f22_expand_denied_includes_unaddressable_names_and_strips_trailing_dots_spaces_on_rule_files(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    touch(root, "normal.txt")

    if os.name == "nt":
        ext_root = "\\\\?\\" + str(root.resolve())
        os.makedirs(ext_root + "\\sub.", exist_ok=True)
        with open(ext_root + "\\sub.\\secret.txt", "w", encoding="utf-8") as f:
            f.write("secret\n")
        with open(ext_root + "\\secret.pem.", "w", encoding="utf-8") as f:
            f.write("key\n")

        denied = expand_denied(str(root), [])
        denied_paths = {os.path.basename(d.path) for d in denied}
        assert "sub." in denied_paths
        assert "secret.pem." in denied_paths
        # The unaddressable folder is denied whole and not entered
        assert not any("secret.txt" in d.path for d in denied)

    # _refuse_unread_rule_file catches trailing dots and spaces
    sub = root / "sub_clean"
    sub.mkdir(exist_ok=True)
    with pytest.raises(AccessError):
        access._refuse_unread_rule_file(str(root), str(sub), ".shadowcursorignore.", IGNORE_FILE_NAME.lower(), {str(root)})
    with pytest.raises(AccessError):
        access._refuse_unread_rule_file(str(root), str(sub), ".shadowcursorignore ", IGNORE_FILE_NAME.lower(), {str(root)})


@pytest.mark.medium
def test_f7_expand_denied_refuses_nested_rule_file_with_trailing_dot_or_space(tmp_path):
    """F7: expand_denied raises AccessError when a nested rule file has a trailing dot or space."""
    BS = chr(92)
    for name in (".shadowcursorignore.", ".shadowcursorignore "):
        root = tmp_path / f"repo_{name.strip() or 'space'}"
        ext = BS * 2 + "?" + BS + os.path.abspath(str(root))
        os.makedirs(ext + BS + "sub", exist_ok=True)
        with open(ext + BS + "sub" + BS + name, "w", encoding="utf-8") as f:
            f.write("secret.txt\n")
        with pytest.raises(access.AccessError, match="doesn't read"):
            access.expand_denied(str(root), [])



@pytest.mark.medium
def test_check_root_refuses_settings_file_folder(monkeypatch, tmp_path):
    """Decision 12: check_root refuses the settings file's folder."""
    from src.settings_store import settings_path
    appdata = tmp_path / "appdata"
    sc_dir = appdata / "ShadowCursor"
    sc_dir.mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(appdata))
    folder = os.path.dirname(settings_path(os.environ))
    refused(folder, "data folder")
