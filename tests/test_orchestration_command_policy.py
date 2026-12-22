"""
The O5b command policy (#038 O5b G1, plan Q1, decisions 2-4): the quote-aware scanner,
`classify_command` on it (#050 items 3-4), `check_command` (the allowlist, path confinement and
reasons) and the Claude `PreToolUse` hook, `src/orchestration/command_hook.py`.

#038 O6 R1 (decisions 3-4): the policy's read roots and `cd`, and the hook's `--roots-file` form.

Table-driven and in-process; exactly seven tests start the hook as a real subprocess (O5b's five,
O6's two).
Run: python -m pytest tests/test_orchestration_command_policy.py
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.orchestration import command_hook, policy

HOOK_PATH = os.path.abspath(command_hook.__file__)
TAIL = policy.REASON_TAIL
WINDOWS = os.name == "nt"


def _make_tree(tmp_path):
    root = tmp_path / "wt"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (root / "a.txt").write_text("hello\n", encoding="utf-8")
    (root / "msg.txt").write_text("message\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
    return root, outside


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    """A worktree root with a few files, and an outside folder with a secret. Shared by the
    module's tests, none of which change it (the link tests use `fresh_tree`)."""
    return _make_tree(tmp_path_factory.mktemp("policy"))


@pytest.fixture()
def fresh_tree(tmp_path):
    return _make_tree(tmp_path)


def check(command, root, cwd=None):
    return policy.check_command(command, roots=[str(root)], cwd=str(cwd or root))


def git_bash(path) -> str:
    """`C:\\x\\y` as Git Bash's `/c/x/y`."""
    p = str(path).replace("\\", "/")
    return f"/{p[0].lower()}{p[2:]}"


# ---------------------------------------------------------------------------
# The scanner
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command, tokens",
    [
        ('git commit -m "fix a & b"', ["git", "commit", "-m", "fix a & b"]),
        ("git commit -m 'a; b | c > d && e'", ["git", "commit", "-m", "a; b | c > d && e"]),
        ('git commit -m "line one\nline two"', ["git", "commit", "-m", "line one\nline two"]),
        ("echo '$HOME `x` ~'", ["echo", "$HOME `x` ~"]),
        ('"git" status', ["git", "status"]),
        ("git  status", ["git", "status"]),
        ('echo ""', ["echo", ""]),
        ("echo a'b c'd", ["echo", "ab cd"]),
    ],
)
def test_quoted_operators_and_spaces_stay_literal(command, tokens):
    sc = policy.scan_command(command)
    assert sc.problem is None and sc.operators == () and sc.expansions == ()
    assert [t.text for t in sc.segments[0]] == tokens
    assert len(sc.segments) == 1


def test_operators_outside_quotes_split_segments_and_drop_a_redirected_descriptor():
    sc = policy.scan_command("git status 2> err.log && ls | wc -l")
    assert [[t.text for t in seg] for seg in sc.segments] == [["git", "status"], ["err.log"], ["ls"], ["wc", "-l"]]
    assert sc.operators == (">", "&&", "|")  # the `2` was dropped as the descriptor


def test_backslashes_stay_literal_but_bash_reading_drops_them():
    sc = policy.scan_command(r"cat C:\Users\x\a.txt")
    (tok,) = sc.segments[0][1:]
    assert tok.text == r"C:\Users\x\a.txt"
    assert tok.shell == "C:Usersxa.txt"
    assert sc.problem is None


# ---------------------------------------------------------------------------
# classify_command: #050 items 3 (long flags) and 4 (quoted operators)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "git clean --force -d",
        "git clean -d --force",
        "git clean --forc -d",
        "git clean -f -d",
        "rm --recursive --force /",
        "rm --rec --force /",
        "rm -r --force C:\\",
        "rm -rf /*",
        "rm -Rf /c",
        "git reset --hard HEAD",
        "git -C .. push",
        "g\\it push",
        'git commit -m "x" && git push',
    ],
)
def test_forbidden_forms_including_long_flags(command):
    assert policy.classify_command(command) == "forbidden"


def test_quoted_operator_in_a_commit_message_is_auto_not_chained():
    assert policy.classify_command('git commit -m "fix a & b"') == "auto"
    assert policy.classify_command('git commit -m "fix a" & b') != "auto"


def test_classify_never_raises():
    assert policy.classify_command(None) == "approval"  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# check_command: the allowlist
# ---------------------------------------------------------------------------

ALLOWED = [
    "ls",
    "ls -la src",
    "dir src",
    "cat a.txt",
    "type git",
    "head -n 5 a.txt",
    "tail -n 2 a.txt",
    "wc -l a.txt",
    "grep -rn foo src",
    "findstr /s /i foo *.txt",
    "pwd",
    "echo hello",
    "git status",
    "git status --porcelain",
    "git log --oneline -5",
    "git diff HEAD~1 -- src",
    "git show HEAD:src/a.py",
    "git ls-files",
    "git rev-parse HEAD",
    "git blame a.txt",
    "git grep -n foo",
    "git branch",
    "git branch --list",
    "git branch -a",
    "git branch -r",
    "git branch -v",
    "git branch -vv",
    "git branch --show-current",
    "git --no-pager log",
    "git.exe status",
    "git add a.txt",
    "git add src/a.py",
    "git rm a.txt",
    "git mv a.txt b.txt",
    "git restore a.txt",
    'git commit -m "fix a & b"',
    "git commit -am 'msg'",
    "git commit -F msg.txt",
    "git merge main",
    "git merge --no-edit main",
    'git merge -m "merge base" main',
    "git merge --abort",
    "git merge --continue",
    "python -m pytest -q tests/test_x.py",
    "python3 -m pytest",
    "py -m pytest -k 'a and not b'",
    "mkdir -p out/dir",
    "mkdir out",
    "touch new.txt",
    "rm a.txt",
    "rm -f a.txt",
]


@pytest.mark.medium
@pytest.mark.parametrize("command", ALLOWED)
def test_every_allowlisted_form_is_allowed(tree, command):
    root, _ = tree
    verdict = check(command, root)
    assert verdict.allowed, verdict.reason
    assert verdict.klass == "auto"
    assert policy.classify_command(command) == "auto"


# (command, a phrase naming the cause)
NEAR_MISSES = [
    ("git branch -D x", "approval"),
    ("git branch newname", "approval"),
    ("git branch --delete x", "approval"),
    ("git -C .. status", "approval"),
    ("git -c core.pager=less log", "approval"),
    ("git --git-dir=x status", "approval"),
    ("git --work-tree=x status", "approval"),
    ("git --exec-path=x status", "approval"),
    ("git --namespace=x status", "approval"),
    ("git checkout main", "approval"),
    ("git switch x", "approval"),
    ("git reset HEAD", "approval"),
    ("git rebase main", "approval"),
    ("git fetch", "approval"),
    ("git pull", "approval"),
    ("git clean -n", "approval"),
    ("git worktree list", "approval"),
    ("git config user.name x", "approval"),
    ("git remote -v", "approval"),
    ("git tag v1", "approval"),
    ("git stash", "approval"),
    ("git update-ref refs/heads/x HEAD", "approval"),
    ("git Status", "approval"),
    ("git", "approval"),
    ("git diff --ext-diff", "approval"),
    ("git diff --ext", "approval"),
    ("git log -p --ext-diff", "approval"),
    ("git grep -O foo", "approval"),
    ("git grep --open-files-in-pager=vim foo", "approval"),
    ("git merge --squash main", "approval"),
    ("git merge -s ours main", "approval"),
    ("git merge a b", "approval"),
    ("git merge", "approval"),
    ("rm -r src", "approval"),
    ("rm -R src", "approval"),
    ("rm --recursive src", "approval"),
    ("rm -fr src", "approval"),
    ("git push", "forbidden"),
    ("git reset --hard", "forbidden"),
    ("format C:", "forbidden"),
    ("git status && git push", "forbidden"),
    ("cat ShadowCursor/engines/claude/x.json", "forbidden"),
    ("python script.py", "not on the allowlist"),
    ("python -c 'print(1)'", "not on the allowlist"),
    ("npm test", "not on the allowlist"),
    ("curl https://example.com", "not on the allowlist"),
    ("git.bat status", "not on the allowlist"),
    ("FOO=1 git status", "environment variable"),
    ("C:/Tools/Git/bin/git.exe status", "by its path"),
    ("./git status", "by its path"),
    ("src\\git status", "by its path"),
]


@pytest.mark.medium
@pytest.mark.parametrize("command, cause", NEAR_MISSES)
def test_near_misses_are_denied_with_their_cause(tree, command, cause):
    root, _ = tree
    verdict = check(command, root)
    assert not verdict.allowed
    assert verdict.argv == ()
    assert cause in verdict.reason
    if cause == "approval":
        assert "there is no approval path yet, so it is denied" in verdict.reason
        assert verdict.klass == "approval"
    if cause == "forbidden":
        assert verdict.klass == "forbidden"


# #038 O5b G3 (orchestrator's addition 2): skipping the repository's git hooks is denied, in
# every spelling git accepts; an option's value that merely looks like the flag is not.
SKIPS_HOOKS = [
    "git commit --no-verify -m x",
    "git commit -m x --no-verify",
    "git commit --no-verif -m x",
    "git commit --no-v -m x",
    "git commit --no-verify=yes -m x",
    "git commit -n -m x",
    "git commit -m x -n",
    "git commit -nm x",
    "git commit -anm x",
    "git commit -F msg.txt -n",
    "git commit -C HEAD -n",
    "git --no-pager commit -n -m x",
    "git merge --no-verify main",
    "git merge --no-verif main",
    "git merge --no-edit --no-verify main",
    'git merge -m "m" --no-verify main',
]


@pytest.mark.medium
@pytest.mark.parametrize("command", SKIPS_HOOKS)
def test_skipping_the_git_hooks_is_denied(tree, command):
    root, _ = tree
    verdict = check(command, root)
    assert not verdict.allowed and verdict.argv == ()
    assert verdict.klass == "approval" == policy.classify_command(command)
    assert "skips the repository's git hooks" in verdict.reason
    assert verdict.reason.endswith(TAIL)


@pytest.mark.medium
@pytest.mark.parametrize(
    "command",
    [
        "git commit -m -n",
        'git commit -m "-n"',
        "git commit -m --no-verify",
        "git commit --message=--no-verify",
        "git commit --message -n",
        "git commit -mnope",
        "git commit -uno -m x",
        "git commit -a -s -m x",
        "git commit --no-edit -m x",
        "git commit -F msg.txt",
        'git merge -m "--no-verify" main',
        "git merge -m -n main",
    ],
)
def test_a_value_that_looks_like_no_verify_is_not_the_flag(tree, command):
    root, _ = tree
    verdict = check(command, root)
    assert verdict.allowed, verdict.reason


# ---------------------------------------------------------------------------
# Chains, redirection, expansion, unparseable
# ---------------------------------------------------------------------------


@pytest.mark.medium
@pytest.mark.parametrize(
    "command",
    [
        "git status && git log",
        "git status || git log",
        "git status; git log",
        "git log | grep fix",
        "ls & ls",
        "git status\ngit log",
        "cat < a.txt",
        "ls > out.txt",
        "ls >> out.txt",
        "git status 2> err.txt",
        "ls &> out.txt",
        "(ls)",
        'git commit -m "fix a" & b',
    ],
)
def test_chains_pipes_and_redirection_are_denied(tree, command):
    root, _ = tree
    verdict = check(command, root)
    assert not verdict.allowed
    assert "chained or redirected" in verdict.reason
    assert policy.classify_command(command) != "auto"


@pytest.mark.medium
@pytest.mark.parametrize(
    "command, marker",
    [
        ("cat $HOME/x", "$"),
        ("cat ${HOME}", "$"),
        ("echo $(pwd)", "$"),
        ('git commit -m "costs $5"', "$"),
        ("cat `pwd`", "`"),
        ('echo "`pwd`"', "`"),
        ("cat ~/x", "~"),
        ("ls ~", "~"),
        ("git log --output=~/x", "~"),
        ("cat {a,b}.txt", "{…}"),
        ("ls src/{a..c}", "{…}"),
    ],
)
def test_expansion_is_denied(tree, command, marker):
    root, _ = tree
    verdict = check(command, root)
    assert not verdict.allowed
    assert "shell expansion" in verdict.reason and marker in verdict.reason
    assert policy.classify_command(command) != "auto"


@pytest.mark.medium
def test_single_quoted_dollar_backtick_and_tilde_are_literal(tree):
    root, _ = tree
    verdict = check("git commit -m '$5 `x` ~'", root)
    assert verdict.allowed, verdict.reason
    assert verdict.argv == ("git", "commit", "-m", "$5 `x` ~")


@pytest.mark.medium
def test_a_tilde_inside_a_word_is_not_expansion(tree):
    root, _ = tree
    assert check("git diff HEAD~1", root).allowed


@pytest.mark.medium
@pytest.mark.parametrize(
    "command, problem",
    [
        ('echo "abc', "unbalanced quote"),
        ("echo 'abc", "unbalanced quote"),
        ('git commit -m "a" "b', "unbalanced quote"),
        ('echo \\"; rm -rf x; echo \\"', "backslash"),
        ("cat a\\ b.txt", "backslash"),
        ('git commit -m "say \\"hi\\""', "backslash escape inside double quotes"),
        ("ls # a comment", "comment"),
        ("ls \x00x", "control character"),
    ],
)
def test_unparseable_commands_are_denied(tree, command, problem):
    root, _ = tree
    verdict = check(command, root)
    assert not verdict.allowed
    assert "can't be parsed" in verdict.reason and problem in verdict.reason
    assert policy.classify_command(command) != "auto"


@pytest.mark.medium
def test_an_escaped_quote_cannot_hide_a_chain_from_bash(tree):
    # bash reads `\"` outside quotes as a literal quote, so this is three commands to it.
    root, _ = tree
    assert not check('echo \\" ; rm -rf / ; echo \\"', root).allowed


# ---------------------------------------------------------------------------
# Path confinement
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_parent_directory_is_outside(tree):
    root, _ = tree
    for command in ("cat ../outside/secret.txt", "ls ..", "cat src/../../outside/secret.txt", "ls -I../x"):
        verdict = check(command, root)
        assert not verdict.allowed, command
        assert "is outside your folder" in verdict.reason


@pytest.mark.medium
def test_absolute_paths_outside_are_denied_and_inside_are_allowed(tree):
    root, outside = tree
    secret = outside / "secret.txt"
    assert not check(f"cat {str(secret).replace(chr(92), '/')}", root).allowed
    assert not check(f"cat '{secret}'", root).allowed  # C:\... quoted
    assert not check("cat /etc/passwd", root).allowed
    inside = str(root / "a.txt").replace("\\", "/")
    assert check(f"cat {inside}", root).allowed
    assert check(f"cat '{root / 'a.txt'}'", root).allowed


@pytest.mark.medium
@pytest.mark.skipif(not WINDOWS, reason="Git Bash drive paths are a Windows form")
def test_git_bash_drive_paths_are_resolved(tree):
    root, outside = tree
    assert not check(f"cat {git_bash(outside / 'secret.txt')}", root).allowed
    assert not check("cat /c/Windows/win.ini", root).allowed
    assert check(f"cat {git_bash(root / 'a.txt')}", root).allowed
    assert not check("ls /c", root).allowed


@pytest.mark.medium
@pytest.mark.skipif(not WINDOWS, reason="drive-letter paths are a Windows form")
def test_windows_paths_outside_are_denied(tree):
    root, _ = tree
    assert not check(r"cat C:\Windows\win.ini", root).allowed
    assert not check("cat 'C:\\Windows\\win.ini'", root).allowed
    assert not check("cat D:foo", root).allowed


@pytest.mark.medium
def test_a_backslash_path_is_checked_as_bash_reads_it(tree):
    # `.\./x` is `././x` to a no-shell runner but `../x` to bash: both readings must be inside.
    root, _ = tree
    verdict = check(r"cat .\./outside/secret.txt", root)
    assert not verdict.allowed and "is outside your folder" in verdict.reason
    ok = check(r"cat src\a.py", root)
    assert ok.allowed and ok.argv == ("cat", r"src\a.py")


@pytest.mark.medium
def test_glob_prefix_must_be_confined(tree):
    root, _ = tree
    assert check("ls src/*.py", root).allowed
    assert check("ls *", root).allowed
    assert not check("ls ../*", root).allowed
    assert not check("cat ../outside/*.txt", root).allowed


@pytest.mark.medium
def test_a_glob_that_would_look_at_too_many_entries_is_denied(tree, monkeypatch):
    """Fix step F (S1): the walk is bounded by entries looked at, matching or not, and past the
    bound the command is denied (it can't be checked in time)."""
    root, _ = tree
    many = root / "many"
    many.mkdir()
    for i in range(12):
        (many / f"f{i:02}.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(policy, "_MAX_GLOB_ENTRIES", 10)
    for command in ("ls many/*.txt", "ls many/nothing-matches-*", "cat many/*/x"):
        verdict = check(command, root)
        assert not verdict.allowed, command
        assert "matches too many files to check" in verdict.reason and "more than 10 entries" in verdict.reason
        assert verdict.reason.endswith(TAIL)
    monkeypatch.setattr(policy, "_MAX_GLOB_ENTRIES", 12)
    assert check("ls many/*.txt", root).allowed
    assert check("ls many/f0?.txt", root).allowed


@pytest.mark.medium
def test_a_glob_walk_follows_segments_and_finds_links_out(tree):
    root, outside = tree
    (root / "src" / "deep").mkdir()
    (root / "src" / "deep" / "b.py").write_text("y = 2\n", encoding="utf-8")
    assert check("ls */deep/*.py", root).allowed
    assert check("ls src/*/", root).allowed
    assert not check("ls ../out*/*.txt", root).allowed


@pytest.mark.medium
def test_a_glob_walk_finds_a_link_out_in_any_segment(tree):
    root, outside = tree
    _link_out(root, outside, "zlink")
    assert not check("ls z*/secret.txt", root).allowed
    assert not check("cat */*.txt", root).allowed  # zlink/secret.txt resolves outside


def _link_out(root, outside, name="link"):
    """A junction (Windows) or symlink in the worktree pointing outside, or skip."""
    link = root / name
    if WINDOWS:
        import _winapi

        try:
            _winapi.CreateJunction(str(outside), str(link))
            return link
        except OSError:
            pass
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("can't create a junction or symlink here")
    return link


@pytest.mark.medium
def test_a_link_in_the_worktree_pointing_out_is_caught(fresh_tree):
    root, outside = fresh_tree
    _link_out(root, outside)
    for command in ("cat link/secret.txt", "ls link", "ls li*", "git add link"):
        verdict = check(command, root)
        assert not verdict.allowed, command
        assert "is outside your folder" in verdict.reason


@pytest.mark.medium
def test_cwd_inside_a_link_that_points_out_is_outside(fresh_tree):
    root, outside = fresh_tree
    link = _link_out(root, outside)
    verdict = check("ls", root, cwd=link)
    assert not verdict.allowed
    assert "run commands from inside your worktree" in verdict.reason


@pytest.mark.medium
@pytest.mark.parametrize(
    "command",
    [
        "git commit -m ../../outside/x",
        "git commit --message=../../x",
        "git commit -am ../../x",
        "git merge -m /etc/passwd main",
        "grep ../../x a.txt",
        "grep -e ../../x a.txt",
        "grep --regexp=/etc/passwd a.txt",
        "git grep ../../x",
        "git grep -e ../../x",
        "git log --grep=../../x",
        "git log --grep /etc/passwd",
        "findstr /c:../../x a.txt",
        "findstr ../../x a.txt",
        "echo ../../x /etc/passwd",
    ],
)
def test_message_and_pattern_arguments_are_exempt(tree, command):
    root, _ = tree
    verdict = check(command, root)
    assert verdict.allowed, verdict.reason


@pytest.mark.medium
@pytest.mark.parametrize(
    "command",
    [
        "git commit -F ../msg.txt",
        "git commit --file=../msg.txt",
        "grep -f ../pats a.txt",
        "grep foo ../outside/secret.txt",
        "git diff --output=../out.txt",
        "python -m pytest --basetemp=../tmp",
        "python -m pytest -o cache_dir=../cache",
        "findstr /f:../list.txt foo",
        "mkdir -p ../x",
        "touch ../x",
        "rm ../outside/secret.txt",
        "git log -- ../outside",
        "git show HEAD:x -- ../y",
    ],
)
def test_file_arguments_and_option_values_are_confined(tree, command):
    root, _ = tree
    verdict = check(command, root)
    assert not verdict.allowed, command
    assert "is outside your folder" in verdict.reason


@pytest.mark.medium
def test_git_refs_with_slashes_are_fine(tree):
    root, _ = tree
    assert check("git log origin/main", root).allowed
    assert check("git diff main..feature/x", root).allowed


@pytest.mark.medium
def test_cwd_outside_the_roots_denies_everything(tree):
    root, outside = tree
    verdict = check("git status", root, cwd=outside)
    assert not verdict.allowed
    assert "run commands from inside your worktree" in verdict.reason
    assert verdict.klass == "auto"  # the class is still reported


@pytest.mark.medium
def test_cwd_in_a_subfolder_is_fine_and_paths_resolve_from_it(tree):
    root, _ = tree
    assert check("cat a.py", root, cwd=root / "src").allowed
    assert check("cat ../a.txt", root, cwd=root / "src").allowed
    assert not check("cat ../../outside/secret.txt", root, cwd=root / "src").allowed


@pytest.mark.medium
@pytest.mark.skipif(not WINDOWS, reason="Windows paths are case-insensitive")
def test_roots_compare_case_insensitively(tree):
    root, _ = tree
    verdict = policy.check_command("cat a.txt", roots=[str(root).upper()], cwd=str(root).lower())
    assert verdict.allowed, verdict.reason


@pytest.mark.medium
def test_several_roots(tree):
    root, outside = tree
    verdict = policy.check_command("cat ../outside/secret.txt", roots=[str(root), str(outside)], cwd=str(root))
    assert verdict.allowed


@pytest.mark.medium
@pytest.mark.parametrize("roots", [[], [""], ["   "], "ROOT", ["relative/wt"], ["ROOT", "relative"]])
def test_no_roots_denies(tree, roots):
    # A bare string is not a list of roots (its characters would be), and a relative root is refused.
    root, _ = tree
    if roots == "ROOT":
        roots = str(root)
    elif isinstance(roots, list):
        roots = [str(root) if r == "ROOT" else r for r in roots]
    verdict = policy.check_command("git status", roots=roots, cwd=str(root))
    assert not verdict.allowed and "No folder is set" in verdict.reason


# ---------------------------------------------------------------------------
# The verdict itself
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_argv_is_the_checked_tokens(tree):
    root, _ = tree
    verdict = check('git  commit -m "fix a & b"', root)
    assert verdict == policy.CommandVerdict(True, "auto", verdict.reason, ("git", "commit", "-m", "fix a & b"))
    assert check('"git" status', root).argv == ("git", "status")


@pytest.mark.medium
def test_verdict_is_frozen(tree):
    root, _ = tree
    verdict = check("ls", root)
    with pytest.raises(Exception):
        verdict.allowed = False  # type: ignore[misc]


@pytest.mark.medium
@pytest.mark.parametrize(
    "command",
    ["git push", "npm test", "ls && ls", "cat $X", 'echo "a', "cat ../x", "git checkout x", "FOO=1 ls", "", "   "],
)
def test_every_denial_names_what_is_allowed_and_ends_with_the_tail(tree, command):
    root, _ = tree
    verdict = check(command, root)
    assert not verdict.allowed
    assert policy.ALLOWED_SUMMARY in verdict.reason
    assert verdict.reason.endswith(TAIL)


@pytest.mark.medium
def test_empty_command_is_denied(tree):
    root, _ = tree
    verdict = check("  ", root)
    assert not verdict.allowed and "empty" in verdict.reason


@pytest.mark.medium
def test_check_command_never_raises(tree):
    root, _ = tree
    assert not policy.check_command(None, roots=[str(root)], cwd=str(root)).allowed  # type: ignore[arg-type]
    assert not policy.check_command("ls", roots=[None], cwd=str(root)).allowed  # type: ignore[list-item]
    assert not policy.check_command("ls", roots=[str(root)], cwd=None).allowed  # type: ignore[arg-type]


def test_policy_imports_nothing_beyond_models():
    import ast

    tree_ = ast.parse(open(policy.__file__, encoding="utf-8").read())
    top_level = {
        (n.module if isinstance(n, ast.ImportFrom) else a.name)
        for n in tree_.body
        if isinstance(n, (ast.Import, ast.ImportFrom))
        for a in n.names
    }
    assert {m for m in top_level if m and m.startswith("src")} == {"src.orchestration.models"}


# ---------------------------------------------------------------------------
# The hook, in-process
# ---------------------------------------------------------------------------


def run_main(payload, argv):
    out = io.StringIO()
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    assert command_hook.main(io.StringIO(raw), argv, out) == 0
    return json.loads(out.getvalue())


def decision(output):
    hso = output["hookSpecificOutput"]
    assert set(output) == {"hookSpecificOutput"}
    assert set(hso) == {"hookEventName", "permissionDecision", "permissionDecisionReason"}
    assert hso["hookEventName"] == "PreToolUse"
    return hso["permissionDecision"], hso["permissionDecisionReason"]


def bash(command, cwd, **extra):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
            "cwd": str(cwd), **extra}


@pytest.mark.medium
def test_hook_allows_an_allowed_bash_command(tree):
    root, _ = tree
    d, reason = decision(run_main(bash('git commit -m "a & b"', root), ["--root", str(root)]))
    assert d == "allow" and reason


@pytest.mark.medium
def test_hook_denies_with_the_policy_reason(tree):
    root, _ = tree
    d, reason = decision(run_main(bash("git push", root), ["--root", str(root)]))
    assert d == "deny" and "forbidden" in reason and reason.endswith(TAIL)


@pytest.mark.medium
def test_hook_uses_the_input_cwd(tree):
    root, outside = tree
    d, reason = decision(run_main(bash("ls", outside), ["--root", str(root)]))
    assert d == "deny" and "run commands from inside your worktree" in reason


@pytest.mark.medium
def test_hook_accepts_repeated_and_equals_roots(tree):
    root, outside = tree
    argv = [f"--root={root}", "--root", str(outside)]
    d, _ = decision(run_main(bash("cat ../outside/secret.txt", root), argv))
    assert d == "allow"


@pytest.mark.medium
def test_hook_denies_powershell_and_other_tools(tree):
    root, _ = tree
    ps = {"tool_name": "PowerShell", "tool_input": {"command": "Get-ChildItem"}, "cwd": str(root)}
    d, reason = decision(run_main(ps, ["--root", str(root)]))
    assert d == "deny" and "use the Bash tool" in reason
    other = {"tool_name": "Write", "tool_input": {"file_path": "x"}, "cwd": str(root)}
    d, reason = decision(run_main(other, ["--root", str(root)]))
    assert d == "deny" and reason == command_hook.OTHER_TOOL_DENY


@pytest.mark.medium
@pytest.mark.parametrize(
    "payload, argv",
    [
        ("not json", None),
        ("", None),
        ("[1, 2]", None),
        ({"tool_name": "Bash", "tool_input": {"command": "ls"}}, None),  # no cwd
        ({"tool_name": "Bash", "cwd": "."}, None),  # no tool_input
        ({"tool_input": {"command": "ls"}, "cwd": "."}, None),  # no tool_name
        ({"tool_name": "Bash", "tool_input": {"command": 5}, "cwd": "."}, None),
        ({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": "."}, None),
        ("ok", []),  # no --root
        ("ok", ["--root"]),
        ("ok", ["--root", ""]),
        ("ok", ["--root", "x", "--verbose"]),
    ],
)
def test_hook_fails_closed(tree, payload, argv):
    root, _ = tree
    if payload == "ok":
        payload = bash("ls", root)
    d, reason = decision(run_main(payload, ["--root", str(root)] if argv is None else argv))
    assert (d, reason) == ("deny", command_hook.GENERIC_DENY)


@pytest.mark.medium
def test_hook_fails_closed_when_the_policy_raises(tree, monkeypatch):
    root, _ = tree

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(command_hook, "decide", boom)
    d, reason = decision(run_main(bash("ls", root), ["--root", str(root)]))
    assert (d, reason) == ("deny", command_hook.GENERIC_DENY)


@pytest.mark.medium
def test_hook_denies_on_its_own_past_its_deadline(tree, monkeypatch):
    """Fix step F (S1): a check that doesn't finish is a deny, answered at the deadline."""
    root, _ = tree
    gate = threading.Event()

    def stuck(*a, **k):
        gate.wait(30)
        return "allow", "late"

    monkeypatch.setattr(command_hook, "decide", stuck)
    out = io.StringIO()
    start = time.monotonic()
    try:
        assert command_hook.main(io.StringIO(json.dumps(bash("ls", root))), ["--root", str(root)], out,
                                 deadline=0.3) == 0
        elapsed = time.monotonic() - start
    finally:
        gate.set()
    d, reason = decision(json.loads(out.getvalue()))
    assert (d, reason) == ("deny", command_hook.DEADLINE_DENY)
    assert elapsed < 5
    assert reason.endswith(TAIL)


@pytest.mark.medium
def test_hook_waits_for_a_check_that_finishes_within_the_deadline(tree, monkeypatch):
    root, _ = tree
    original = command_hook.decide

    def slow(*a, **k):
        time.sleep(0.2)
        return original(*a, **k)

    monkeypatch.setattr(command_hook, "decide", slow)
    out = io.StringIO()
    command_hook.main(io.StringIO(json.dumps(bash('git commit -m "a & b"', root))), ["--root", str(root)], out,
                      deadline=10)
    assert decision(json.loads(out.getvalue()))[0] == "allow"


def test_the_hooks_deadline_is_well_under_claudes_timeout_for_it():
    from src.engine_profiles import COMMAND_HOOK_TIMEOUT_SEC, HOOK_SELF_CHECK_TIMEOUT_SEC

    # Room for the interpreter's start and the answer's write before Claude gives up on the hook.
    assert 0 < command_hook.HOOK_DECISION_DEADLINE_SEC <= COMMAND_HOOK_TIMEOUT_SEC / 2
    assert command_hook.HOOK_DECISION_DEADLINE_SEC + 10 <= COMMAND_HOOK_TIMEOUT_SEC
    # A check that hangs fails the start check rather than passing it with the deadline's deny.
    assert 0 < HOOK_SELF_CHECK_TIMEOUT_SEC < command_hook.HOOK_DECISION_DEADLINE_SEC


@pytest.mark.medium
def test_hook_command_line_quotes_forward_slashed_paths(tmp_path):
    line = command_hook.hook_command([str(tmp_path / "wt"), "C:\\a b\\c"], python="C:\\Py\\python.exe")
    hook = HOOK_PATH.replace("\\", "/")
    wt = str(tmp_path / "wt").replace("\\", "/")
    assert line == f'"C:/Py/python.exe" "{hook}" --root "{wt}" --root "C:/a b/c"'
    assert command_hook.hook_command(["/x"]).startswith('"' + sys.executable.replace("\\", "/") + '"')
    for bad in ([], [""], ['a"b'], ["a$b"], ["a`b"], ["%TEMP%"]):
        with pytest.raises(ValueError):
            command_hook.hook_command(bad)


def test_hook_imports_only_the_standard_library_and_policy():
    import ast

    tree_ = ast.parse(open(HOOK_PATH, encoding="utf-8").read())
    mods = set()
    for node in ast.walk(tree_):
        if isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            mods.add(node.module if not node.names or node.module != "src.orchestration"
                     else f"src.orchestration.{node.names[0].name}")
    assert {m for m in mods if m.startswith("src")} == {"src.orchestration.policy"}
    assert mods - {"src.orchestration.policy"} <= {"__future__", "json", "os", "sys", "threading", "typing"}


# ---------------------------------------------------------------------------
# The hook as a real subprocess (five spawns in all)
# ---------------------------------------------------------------------------


def spawn(stdin: str, argv, cwd):
    start = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, HOOK_PATH, *argv],
        input=stdin.encode("utf-8"),
        capture_output=True,
        cwd=str(cwd),
        timeout=60,
    )
    return proc, time.perf_counter() - start


@pytest.mark.medium
def test_spawn_allows_an_allowed_command(tree, tmp_path):
    root, _ = tree
    root_arg = str(root).replace("\\", "/")
    proc, elapsed = spawn(json.dumps(bash('git commit -m "a & b"', root)), ["--root", root_arg], tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "permissionDecisionReason": "allowed by the command policy",
        }
    }
    print(f"command hook wall clock, one spawn: {elapsed * 1000:.0f} ms")


@pytest.mark.medium
def test_spawn_denies_a_denied_command(tree, tmp_path):
    root, _ = tree
    proc, _ = spawn(json.dumps(bash("curl https://example.com", root)), ["--root", str(root)], tmp_path)
    assert proc.returncode == 0
    expected = policy.check_command("curl https://example.com", roots=[str(root)], cwd=str(root)).reason
    assert json.loads(proc.stdout) == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": expected,
        }
    }


@pytest.mark.medium
def test_spawn_denies_powershell(tree, tmp_path):
    root, _ = tree
    ps = {"hook_event_name": "PreToolUse", "tool_name": "PowerShell",
          "tool_input": {"command": "Get-ChildItem"}, "cwd": str(root)}
    proc, _ = spawn(json.dumps(ps), ["--root", str(root)], tmp_path)
    assert proc.returncode == 0
    assert json.loads(proc.stdout)["hookSpecificOutput"] == {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": command_hook.POWERSHELL_DENY,
    }


@pytest.mark.medium
def test_spawn_denies_garbage_stdin(tree, tmp_path):
    root, _ = tree
    proc, _ = spawn("\x00{not json", ["--root", str(root)], tmp_path)
    assert proc.returncode == 0
    assert json.loads(proc.stdout)["hookSpecificOutput"] == {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": command_hook.GENERIC_DENY,
    }


@pytest.mark.medium
def test_spawn_denies_without_a_root(tree, tmp_path):
    root, _ = tree
    proc, _ = spawn(json.dumps(bash("ls", root)), [], tmp_path)
    assert proc.returncode == 0
    assert json.loads(proc.stdout)["hookSpecificOutput"] == {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": command_hook.GENERIC_DENY,
    }


# ===========================================================================
# #038 O6 R1: the orchestrator's read roots and `cd` (decision 3)
# ===========================================================================


def fwd(path) -> str:
    return str(path).replace("\\", "/")


@pytest.fixture(scope="module")
def otree(tmp_path_factory):
    """The orchestrator's folders: `ws` (its workspace, a write root), `chore` (an open chore, a
    write root), `repo` (a read root, with files) and `secret` (none of them)."""
    base = tmp_path_factory.mktemp("orch")
    ws, chore, repo, secret = base / "ws", base / "chore", base / "repo", base / "secret"
    for folder in (ws, chore, repo / "src", secret):
        folder.mkdir(parents=True)
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
    (ws / "notes.md").write_text("n\n", encoding="utf-8")
    (secret / "s.txt").write_text("s\n", encoding="utf-8")
    return {"ws": ws, "chore": chore, "repo": repo, "secret": secret}


def fill(command, t):
    return command.format(**{k: fwd(v) for k, v in t.items()})


def ocheck(command, t, cwd="ws"):
    cwd = t[cwd] if isinstance(cwd, str) and cwd in t else cwd
    return policy.check_command(fill(command, t), roots=[str(t["ws"]), str(t["chore"])], cwd=str(cwd),
                                read_roots=[str(t["repo"])])


# (command, cwd key): read-class commands whose cwd or paths are in the read root.
READ_IN_A_READ_ROOT = [
    ("cat {repo}/a.txt", "ws"),
    ("ls {repo}", "ws"),
    ("ls -la {repo}/src", "ws"),
    ("head -n 1 {repo}/a.txt", "ws"),
    ("tail -n 1 {repo}/a.txt", "ws"),
    ("wc -l {repo}/a.txt", "ws"),
    ("grep -rn b {repo}/src", "ws"),
    ("findstr /s b {repo}/src/b.py", "ws"),
    ("dir {repo}", "ws"),
    ("type {repo}/a.txt", "ws"),
    ("pwd", "repo"),
    ("echo hi", "repo"),
    ("cat a.txt", "repo"),
    ("cat src/b.py", "repo"),
    ("git status", "repo"),
    ("git log --oneline -5", "repo"),
    ("git log -- a.txt", "repo"),
    ("git diff HEAD~1 -- src", "repo"),
    ("git show HEAD:a.txt", "repo"),
    ("git ls-files", "repo"),
    ("git rev-parse HEAD", "repo"),
    ("git blame a.txt", "repo"),
    ("git grep -n b", "repo"),
    ("git branch --show-current", "repo"),
    ("git branch -a", "repo"),
    ("git --no-pager log", "repo"),
    ("cd {repo}", "ws"),
    ("cd {repo}/src", "ws"),
    ("cd src", "repo"),
    ("cd {ws}", "repo"),
    ("cd {chore}", "repo"),
]


@pytest.mark.medium
@pytest.mark.parametrize("command, cwd", READ_IN_A_READ_ROOT)
def test_read_commands_may_use_a_read_root(otree, command, cwd):
    verdict = ocheck(command, otree, cwd)
    assert verdict.allowed, verdict.reason
    assert verdict.klass == "auto"


# (command, cwd key): every write form is denied in the read root, from any cwd.
WRITE_IN_A_READ_ROOT = [
    ("git commit -m x", "repo"),
    ("git commit -am x", "repo"),
    ("git add a.txt", "repo"),
    ("git rm a.txt", "repo"),
    ("git mv a.txt c.txt", "repo"),
    ("git restore a.txt", "repo"),
    ("git merge main", "repo"),
    ("git merge --abort", "repo"),
    ("python -m pytest -q", "repo"),
    ("mkdir x", "repo"),
    ("touch x", "repo"),
    ("rm a.txt", "repo"),
    ("touch {repo}/x", "ws"),
    ("mkdir {repo}/x", "ws"),
    ("rm {repo}/a.txt", "ws"),
    ("rm -f {repo}/a.txt", "chore"),
    ("python -m pytest {repo}/src", "ws"),
    ("git commit -F {repo}/a.txt", "ws"),
    # A reading git command that writes a file (--output, or an abbreviation) is not read class.
    ("git diff --output={repo}/out.txt", "ws"),
    ("git log --output={repo}/out.txt", "ws"),
    ("git show --out={repo}/out.txt HEAD", "ws"),
    ("git diff --output=out.txt", "repo"),
]


@pytest.mark.medium
@pytest.mark.parametrize("command, cwd", WRITE_IN_A_READ_ROOT)
def test_every_write_form_is_denied_in_a_read_root(otree, command, cwd):
    verdict = ocheck(command, otree, cwd)
    assert not verdict.allowed
    assert verdict.argv == ()
    assert ("folder you may only read" in verdict.reason
            or "is outside the folders this command may use" in verdict.reason), verdict.reason
    assert verdict.reason.endswith(TAIL)


@pytest.mark.medium
@pytest.mark.parametrize("command, cwd", [
    ("git commit -m x", "ws"),
    ("git commit -m x", "chore"),
    ("touch {chore}/x", "ws"),
    ("mkdir {ws}/sub", "chore"),
    ("git diff --output=out.txt", "ws"),
    ("git log --output={chore}/log.txt", "ws"),
    ("python -m pytest -q", "chore"),
])
def test_write_commands_still_work_in_the_write_roots(otree, command, cwd):
    verdict = ocheck(command, otree, cwd)
    assert verdict.allowed, verdict.reason


@pytest.mark.medium
@pytest.mark.parametrize("command", [
    "cat {secret}/s.txt",
    "ls {secret}",
    "cd {secret}",
    "cd ..",
    "cd {repo}/..",
    "git log -- {secret}",
    "grep -rn s {secret}",
    "cat {repo}/../secret/s.txt",
])
def test_read_commands_outside_every_root_are_denied(otree, command):
    verdict = ocheck(command, otree)
    assert not verdict.allowed
    assert "is outside the folders this command may use" in verdict.reason


@pytest.mark.medium
@pytest.mark.parametrize("command, why", [
    ("cd", "cd other than"),
    ("cd -", "cd other than"),
    ("cd -P {repo}", "cd other than"),
    ("cd {repo} {ws}", "cd other than"),
    ("cd ~", "shell expansion"),
    ("cd ~/x", "shell expansion"),
    ("cd $HOME", "shell expansion"),
    ("cd {repo} && git log", "chained"),
])
def test_cd_is_one_confined_folder_only(otree, command, why):
    verdict = ocheck(command, otree)
    assert not verdict.allowed and why in verdict.reason


@pytest.mark.medium
def test_cd_for_a_worker_is_confined_to_its_worktree(tree):
    root, outside = tree
    assert check("cd src", root).allowed
    assert check(f"cd {fwd(root)}", root).allowed
    verdict = check(f"cd {fwd(outside)}", root)
    assert not verdict.allowed and "is outside your folder" in verdict.reason
    assert not check("cd ..", root).allowed
    assert policy.classify_command("cd src") == "auto"
    assert policy.classify_command("cd") == "approval"


@pytest.mark.medium
def test_a_cwd_outside_every_root_is_denied_with_read_roots(otree):
    verdict = ocheck("ls", otree, cwd=otree["secret"])
    assert not verdict.allowed and "The working directory is outside your folders" in verdict.reason


@pytest.mark.medium
def test_the_engine_profiles_stay_forbidden_in_a_read_root(otree):
    verdict = ocheck("cat {repo}/ShadowCursor/engines/claude/x.json", otree)
    assert not verdict.allowed and verdict.klass == "forbidden"


@pytest.mark.medium
@pytest.mark.parametrize("read_roots", ["ROOT", ["relative/repo"], ["ROOT", "relative"]])
def test_bad_read_roots_deny(otree, read_roots):
    if read_roots == "ROOT":
        read_roots = str(otree["repo"])
    else:
        read_roots = [str(otree["repo"]) if r == "ROOT" else r for r in read_roots]
    verdict = policy.check_command("ls", roots=[str(otree["ws"])], cwd=str(otree["ws"]), read_roots=read_roots)
    assert not verdict.allowed and "not set correctly" in verdict.reason


@pytest.mark.medium
def test_read_roots_alone_never_let_a_command_run(otree):
    verdict = policy.check_command("cat a.txt", roots=[], cwd=str(otree["repo"]), read_roots=[str(otree["repo"])])
    assert not verdict.allowed and "No folder is set" in verdict.reason


@pytest.mark.medium
@pytest.mark.parametrize("command", [*ALLOWED, *(c for c, _ in NEAR_MISSES), *SKIPS_HOOKS, "cd src", "cd ..", "cd"])
def test_a_worker_passing_no_read_roots_gets_the_same_verdict(tree, command):
    """Decision 3: workers pass no read_roots, so nothing about their verdicts changes."""
    root, _ = tree
    assert policy.check_command(command, roots=[str(root)], cwd=str(root), read_roots=()) == check(command, root)


# ===========================================================================
# #038 O6 R1: the hook's roots file (decision 4)
# ===========================================================================


def write_roots(path, data):
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def roots_data(t, *, chore=False):
    roots = [str(t["ws"])] + ([str(t["chore"])] if chore else [])
    return {"roots": roots, "read_roots": [str(t["repo"])]}


@pytest.mark.medium
def test_hook_roots_file_allows_reads_in_a_read_root_and_denies_writes(otree, tmp_path):
    rf = write_roots(tmp_path / "roots.json", roots_data(otree))
    for argv in (["--roots-file", str(rf)], [f"--roots-file={rf}"]):
        d, reason = decision(run_main(bash("git log --oneline", otree["repo"]), argv))
        assert d == "allow", reason
        d, _ = decision(run_main(bash(fill("cat {repo}/a.txt", otree), otree["ws"]), argv))
        assert d == "allow"
        d, reason = decision(run_main(bash("git commit -m x", otree["repo"]), argv))
        assert d == "deny" and "folder you may only read" in reason
        d, _ = decision(run_main(bash("touch x", otree["ws"]), argv))
        assert d == "allow"


@pytest.mark.medium
def test_hook_roots_file_is_read_at_every_call(otree, tmp_path):
    """A chore opened mid-session is covered at the next call, without restarting anything."""
    rf = write_roots(tmp_path / "roots.json", roots_data(otree))
    argv = ["--roots-file", str(rf)]
    command = bash(fill("touch {chore}/x", otree), otree["ws"])
    d, reason = decision(run_main(command, argv))
    assert d == "deny" and "is outside" in reason
    write_roots(rf, roots_data(otree, chore=True))
    d, reason = decision(run_main(command, argv))
    assert d == "allow", reason
    write_roots(rf, roots_data(otree))  # and a torn-down chore is gone again
    assert decision(run_main(command, argv))[0] == "deny"


@pytest.mark.medium
@pytest.mark.parametrize("content, cause", [
    (None, "the file is missing"),
    ("", "not valid JSON"),
    ("   \n", "not valid JSON"),
    ("{not json", "not valid JSON"),
    ("[1, 2]", "not a JSON object"),
    ('"roots"', "not a JSON object"),
    ({"read_roots": ["C:/x"]}, "it has no roots"),
    ({"roots": None, "read_roots": []}, "it has no roots"),
    ({"roots": []}, "its roots is empty"),
    ({"roots": "C:/x"}, "its roots is not a list"),
    ({"roots": ["C:/x", 5]}, "has an entry that is not a folder"),
    ({"roots": ["  "]}, "has an entry that is not a folder"),
    ({"roots": ["C:/x"], "read_roots": "C:/y"}, "its read_roots is not a list"),
    ({"roots": ["C:/x"], "write_roots": ["C:/y"]}, "an unknown key"),
    ({"roots": ["C:/x"] * (command_hook.ROOTS_FILE_MAX_ENTRIES + 1)}, "its roots is not a list"),
    (b"\xff\xfe{}", "not valid JSON"),
])
def test_hook_roots_file_that_cant_be_used_denies_with_the_cause(otree, tmp_path, content, cause):
    rf = tmp_path / "roots.json"
    if isinstance(content, bytes):
        rf.write_bytes(content)
    elif content is not None:
        write_roots(rf, content)
    d, reason = decision(run_main(bash("ls", otree["ws"]), ["--roots-file", str(rf)]))
    assert d == "deny"
    assert cause in reason and "could not read the list of your folders" in reason
    assert str(tmp_path) not in reason and fwd(tmp_path) not in reason  # the cause, never the path


@pytest.mark.medium
def test_hook_roots_file_too_large_denies(otree, tmp_path, monkeypatch):
    monkeypatch.setattr(command_hook, "ROOTS_FILE_MAX_BYTES", 64)
    rf = write_roots(tmp_path / "roots.json", roots_data(otree))
    d, reason = decision(run_main(bash("ls", otree["ws"]), ["--roots-file", str(rf)]))
    assert d == "deny" and "too large" in reason


@pytest.mark.medium
@pytest.mark.parametrize("argv", [
    ["--roots-file", "ROOTS", "--root", "ROOT"],
    ["--root", "ROOT", "--roots-file", "ROOTS"],
    ["--roots-file", "ROOTS", "--roots-file", "ROOTS"],
    ["--roots-file", ""],
    ["--roots-file="],
    ["--roots-file"],
])
def test_hook_roots_file_argument_errors_fail_closed(otree, tmp_path, argv):
    rf = write_roots(tmp_path / "roots.json", roots_data(otree))
    argv = [str(rf) if a == "ROOTS" else str(otree["ws"]) if a == "ROOT" else a for a in argv]
    d, reason = decision(run_main(bash("ls", otree["ws"]), argv))
    assert (d, reason) == ("deny", command_hook.GENERIC_DENY)


@pytest.mark.medium
def test_hook_roots_file_still_denies_powershell(otree, tmp_path):
    rf = write_roots(tmp_path / "roots.json", roots_data(otree))
    ps = {"tool_name": "PowerShell", "tool_input": {"command": "Get-ChildItem"}, "cwd": str(otree["ws"])}
    assert decision(run_main(ps, ["--roots-file", str(rf)])) == ("deny", command_hook.POWERSHELL_DENY)


@pytest.mark.medium
def test_hook_command_roots_file_form(tmp_path):
    rf = tmp_path / "orch" / "roots.json"
    line = command_hook.hook_command(roots_file=str(rf), python="C:\\Py\\python.exe")
    assert line == f'"C:/Py/python.exe" "{fwd(HOOK_PATH)}" --roots-file "{fwd(rf)}"'
    with pytest.raises(ValueError):
        command_hook.hook_command([str(tmp_path)], roots_file=str(rf))
    for bad in ("", "  ", 'a"b', "a$b", "%TEMP%/r.json"):
        with pytest.raises(ValueError):
            command_hook.hook_command(roots_file=bad)
    with pytest.raises(ValueError):
        command_hook.hook_command()


@pytest.mark.medium
def test_spawn_roots_file_allows_a_read_in_a_read_root(otree, tmp_path):
    """O6's first real spawn: the roots-file form, allowing `git log` in the read root."""
    rf = write_roots(tmp_path / "roots.json", roots_data(otree))
    proc, elapsed = spawn(json.dumps(bash("git log --oneline", otree["repo"])), ["--roots-file", fwd(rf)], tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["hookSpecificOutput"] == {
        "hookEventName": "PreToolUse", "permissionDecision": "allow",
        "permissionDecisionReason": "allowed by the command policy",
    }
    print(f"command hook (roots file) wall clock, one spawn: {elapsed * 1000:.0f} ms")


@pytest.mark.medium
def test_spawn_roots_file_missing_denies(otree, tmp_path):
    """O6's second real spawn: a missing roots file is a deny with its cause."""
    proc, _ = spawn(json.dumps(bash("ls", otree["ws"])), ["--roots-file", fwd(tmp_path / "none.json")], tmp_path)
    assert proc.returncode == 0
    assert json.loads(proc.stdout)["hookSpecificOutput"] == {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": command_hook.roots_file_deny("the file is missing"),
    }


# ===========================================================================
# #058 P2 S1: brace expansion and bracket globs (F1, F18, F2, F3)
# ===========================================================================


@pytest.mark.medium
@pytest.mark.parametrize(
    "command",
    [
        "cat {a.txt{b},'../outside/secret.txt'}",
        "git status {--ignored,a{b}}",
        "rm -f {a.txt{b},-r}",
        "echo {{a,b}}",
        "echo {a,{b..d}}",
    ],
)
def test_f1_nested_brace_with_comma_or_range_is_an_expansion(tree, command):
    root, _ = tree
    sc = policy.scan_command(command)
    assert "{…}" in sc.expansions
    assert policy.classify_command(command) == "approval"
    verdict = check(command, root)
    assert not verdict.allowed and verdict.klass == "approval"
    assert "shell expansion" in verdict.reason and "{…}" in verdict.reason


@pytest.mark.medium
@pytest.mark.parametrize(
    "command",
    [
        "git log HEAD@{1}",
        "git show stash@{0}",
        "git show HEAD^{tree}",
        "git rev-parse HEAD^{tree}",
        "cat '{a,b}.txt'",
    ],
)
def test_f1_git_ref_braces_without_comma_or_range_stay_allowed(tree, command):
    root, _ = tree
    (root / "{a,b}.txt").write_text("lit\n", encoding="utf-8")
    sc = policy.scan_command(command)
    assert "{…}" not in sc.expansions
    verdict = check(command, root)
    assert verdict.allowed, verdict.reason
    assert verdict.klass == "auto"
    assert policy. scan_command("git cat-file -p HEAD^{tree}").expansions == ()


@pytest.mark.medium
def test_f18_nested_brace_output_in_read_root_is_denied(otree):
    cmd = "git diff {'--output=../repo/written.txt',HEAD^{tree}}"
    verdict = policy.check_command(
        cmd,
        roots=[str(otree["ws"]), str(otree["chore"])],
        cwd=str(otree["ws"]),
        read_roots=[str(otree["repo"])],
    )
    assert not verdict.allowed
    assert verdict.klass == "approval"
    assert "{…}" in verdict.reason


@pytest.mark.medium
def test_f2_caret_bracket_glob_and_posix_bracket_classes(fresh_tree):
    root, outside = fresh_tree
    _link_out(root, outside, "zlink")
    # Leading `^` in `[...]` is negated like `!` in bash, so `[^a]link` matches `zlink` (points out).
    verdict = check("cat [^a]link/secret.txt", root)
    assert not verdict.allowed
    assert "is outside your folder" in verdict.reason

    # Inside the worktree, `[^z]*` and `[a-z]*.txt` stay allowed when all matches are inside.
    assert check("cat src/*.py", root).allowed
    assert check("cat [a-z]*.txt", root).allowed
    assert check("cat [^z].txt", root).allowed

    # POSIX character classes, equivalence classes, and collating symbols are denied as approval.
    for bad in ("cat [[:alpha:]]*.txt", "cat [a[:digit:]].txt", "cat [[=a=]].txt", "cat [[.ch.]].txt"):
        v = check(bad, root)
        assert not v.allowed, bad
        assert v.klass == "approval"
        assert "this glob form isn't supported; name the files" in v.reason


@pytest.mark.medium
def test_f3_glob_combined_with_dotdot_and_unmatched_glob_literal(fresh_tree):
    root, outside = fresh_tree
    for cmd in (
        "cat [^z]rc/../../outside/secret.txt",
        "git diff --no-index a.txt [z]/../../outside/secret.txt",
        "touch [s]rc/../../outside/new.txt",
        "cat */../../outside/secret.txt",
        "cat a?b/../c.txt",
    ):
        verdict = check(cmd, root)
        assert not verdict.allowed, cmd
        assert verdict.klass == "approval"
        assert "don't combine a pattern with `..`" in verdict.reason

    # Unmatched glob whose literal path points through a link outside is also denied (decision 3b).
    _link_out(root, outside, "[a]")
    v_lit = check("cat [a]/secret.txt", root)
    assert not v_lit.allowed
    assert "is outside your folder" in v_lit.reason


# ===========================================================================
# #058 P2 S2: option parsing (F7, F8, F9, F13, F14, F16)
# ===========================================================================


@pytest.mark.medium
def test_f7_grep_abbreviated_and_ambiguous_long_options(tree):
    root, _ = tree
    for cmd in (
        "grep --reg= ../outside/secret.txt",
        "grep --reg foo ../outside/secret.txt",
        "grep --fi ../outside/secret.txt a.txt",
        "grep --fi=../outside/secret.txt a.txt",
    ):
        verdict = check(cmd, root)
        assert not verdict.allowed, cmd
        assert "is outside your folder" in verdict.reason

    # Ambiguous long prefix matching entries with different kinds (_VALUE vs _PATH) is approval.
    for amb in ("grep --excl=*.py foo a.txt", "git commit --f msg.txt"):
        v = check(amb, root)
        assert not v.allowed, amb
        assert v.klass == "approval" == policy.classify_command(amb)
        assert "spell the option out in full" in v.reason

    # Unambiguous or exact long options and pattern options inside worktree stay allowed.
    assert check("grep --reg=foo a.txt", root).allowed
    assert check("grep -rn foo src", root).allowed
    assert check("grep -e foo -- a.txt", root).allowed


@pytest.mark.medium
def test_f8_findstr_dash_options_confinement(tree):
    root, _ = tree
    for cmd in (
        "findstr -d:../outside foo secret.txt",
        "findstr -f:../outside/secret.txt foo",
        "findstr -g:../outside/secret.txt a.txt",
    ):
        verdict = check(cmd, root)
        assert not verdict.allowed, cmd
        assert "is outside your folder" in verdict.reason

    assert check("findstr /s /i foo *.py", root).allowed
    assert check("findstr -s -i foo *.py", root).allowed
    assert check("findstr -c:../../outside/secret.txt a.txt", root).allowed


@pytest.mark.medium
def test_f1_findstr_option_clusters(tree):
    root, _ = tree
    for cmd in (
        "findstr -id:../outside OUTSIDE marker.txt",
        "findstr /id:../outside OUTSIDE marker.txt",
        "findstr -sid:.. OUTSIDE a.txt",
        "findstr -ig:../outside/marker.txt a.txt",
        "findstr -if:../outside/list.txt OUTSIDE",
    ):
        verdict = check(cmd, root)
        assert not verdict.allowed, cmd
        assert "is outside your folder" in verdict.reason

    assert check("findstr /s /i foo *.py", root).allowed
    assert check("findstr -n foo a.txt", root).allowed
    assert check("findstr /offline foo a.txt", root).allowed
    v_bad = check("findstr /unknown foo a.txt", root)
    assert not v_bad.allowed and v_bad.klass == "approval" 


@pytest.mark.medium
def test_f9_short_option_cluster_suffixes_are_checked_as_paths(tree):
    root, _ = tree
    for cmd in (
        "git ls-files -oX../outside/secret.txt",
        "git blame -sS../outside/secret.txt a.txt",
        "python -m pytest -qc../outside/secret.txt",
        "ls -laI../outside/secret.txt",
    ):
        verdict = check(cmd, root)
        assert not verdict.allowed, cmd
        assert "is outside your folder" in verdict.reason

    assert check("ls -la", root).allowed
    assert check("git log --oneline -5", root).allowed
    assert check("git diff --stat", root).allowed


@pytest.mark.medium
def test_f13_git_commit_attached_S_does_not_swallow_next_option(tree):
    root, _ = tree
    for cmd in (
        "git commit --allow-empty -Sm -F../outside/secret.txt --no-gpg-sign",
        "git commit -Sm -F ../outside/secret.txt",
        "git commit -unormal -F ../outside/secret.txt",
    ):
        verdict = check(cmd, root)
        assert not verdict.allowed, cmd
        assert "is outside your folder" in verdict.reason

    assert check('git commit -Skeyid -m "msg"', root).allowed
    assert check('git commit -m "msg"', root).allowed
    assert check('git commit -am "msg"', root).allowed


@pytest.mark.medium
def test_f14_git_commit_abbreviated_value_option_consumes_double_dash(tree):
    root, _ = tree
    for cmd in (
        "git commit --allow-empty --mes -- --no-verify",
        "git commit --mes -- -n",
        "git commit --aut -- --no-verify -m msg",
    ):
        verdict = check(cmd, root)
        assert not verdict.allowed, cmd
        assert verdict.klass == "approval" == policy.classify_command(cmd)
        assert "skips the repository's git hooks" in verdict.reason

    # And in _walk_args, `--` after `--mes` does not end option scanning early for `-F`:
    v_file = check("git commit --mes -- -F ../outside/secret.txt", root)
    assert not v_file.allowed
    assert "is outside your folder" in v_file.reason


@pytest.mark.medium
@pytest.mark.parametrize(
    "command",
    [
        "git rm -r src",
        "git rm -rf .",
        "git rm -fr src",
        "git rm --recursive src",
        "git rm --rec src",
        "git add -e a.txt",
        "git add --edit a.txt",
        "git add --ed a.txt",
        "git add -i a.txt",
        "git add --interactive a.txt",
        "git add --inter a.txt",
        "git add -p a.txt",
        "git add --patch a.txt",
        "git add --pat a.txt",
        "git add -ap a.txt",
        "git commit -e -m msg",
        "git commit --edit -m msg",
        "git commit --ed -m msg",
        "git commit -i -m msg",
        "git commit --interactive -m msg",
        "git commit --inter -m msg",
        "git commit -p -m msg",
        "git commit --patch -m msg",
        "git commit --pat -m msg",
        "git commit -ae -m msg",
    ],
)
def test_f16_git_rm_recursive_and_interactive_git_add_commit_are_approval(tree, command):
    root, _ = tree
    verdict = check(command, root)
    assert not verdict.allowed, command
    assert verdict.klass == "approval" == policy.classify_command(command)
    assert "needs the user's approval" in verdict.reason


# ===========================================================================
# #058 P2 S3: app data protection by real path (F20, F21)
# ===========================================================================


@pytest.mark.medium
def test_f20_engine_profiles_protected_by_normalized_text_and_real_path(tmp_path, monkeypatch):
    appdata = tmp_path / "appdata"
    sc_dir = appdata / "ShadowCursor"
    mcp_file = sc_dir / "engines" / "agents" / "claude" / "mcp.json"
    mcp_file.parent.mkdir(parents=True)
    mcp_file.write_text('{"token":"secret"}\n', encoding="utf-8")
    (sc_dir / "runs").mkdir(parents=True)
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "a.txt").write_text("hi\n", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(appdata))

    sc_posix = fwd(sc_dir)
    appdata_posix = fwd(appdata)
    for text_cmd in (
        f"cat {sc_posix}//engines/agents/claude/mcp.json",
        f"cat {sc_posix}/./engines/agents/claude/mcp.json",
        f"cat {sc_posix}/runs/../engines/agents/claude/mcp.json",
    ):
        assert policy._touches_protected_path(text_cmd)
        assert policy.classify_command(text_cmd) == "forbidden"

    variants = [
        (f"cat {sc_posix}//engines/agents/claude/mcp.json", wt),
        (f"cat {sc_posix}/./engines/agents/claude/mcp.json", wt),
        (f"cat {sc_posix}/runs/../engines/agents/claude/mcp.json", wt),
        (f"cat {sc_posix}/eng*/agents/claude/mcp.json", wt),
        (f"cat {sc_posix}/[e]ngines/agents/claude/mcp.json", wt),
        (f"cat {sc_posix}/engines/agents/claude/mcp.json", wt),
        (f"grep {sc_posix}/eng*/agents/claude/mcp.json a.txt", wt),
        (f"echo {sc_posix}/eng*/agents/claude/mcp.json", wt),
        ("cat engines/agents/claude/mcp.json", sc_dir),
        ("ls", sc_dir / "engines"),
    ]
    if WINDOWS:
        variants.append((f"cat {appdata_posix}/ShadowCursor./engines/agents/claude/mcp.json", wt))

    for cmd, cwd_dir in variants:
        for read_roots in ([], [str(sc_dir)]):
            verdict = policy.check_command(
                cmd, roots=[str(wt)], cwd=str(cwd_dir), read_roots=read_roots
            )
            assert not verdict.allowed, (cmd, read_roots)
            assert verdict.klass == "forbidden", (cmd, verdict)
            assert "a path under the app's engine profiles" in verdict.reason


@pytest.mark.medium
def test_f21_app_data_root_requires_approval_unless_granted_by_roots(tmp_path, monkeypatch):
    appdata = tmp_path / "appdata"
    sc_dir = appdata / "ShadowCursor"
    sc_dir.mkdir(parents=True)
    for name in ("orchestration.sqlite", "hud.json", "capture.json", "trust.json"):
        (sc_dir / name).write_text("app_data\n", encoding="utf-8")

    run_dir = sc_dir / "runs" / "run_058"
    ws_dir = run_dir / "orchestrator"
    ws_dir.mkdir(parents=True)
    (ws_dir / "notes.md").write_text("notes\n", encoding="utf-8")
    (run_dir / "summary.txt").write_text("summary\n", encoding="utf-8")

    wt_dir = sc_dir / "worktrees" / "w1"
    wt_dir.mkdir(parents=True)
    (wt_dir / "a.txt").write_text("ok\n", encoding="utf-8")

    monkeypatch.setenv("LOCALAPPDATA", str(appdata))
    sc_posix = fwd(sc_dir)

    for cmd in (
        f"cat {sc_posix}/orchestration.sqlite",
        f"cat {sc_posix}/hud.json",
        f"cat {sc_posix}/capture.json",
        f"cat {sc_posix}/hud*.json",
        "cat ../../orchestration.sqlite",
    ):
        verdict = policy.check_command(
            cmd, roots=[str(wt_dir)], cwd=str(wt_dir), read_roots=[str(run_dir)]
        )
        assert not verdict.allowed, cmd
        assert verdict.klass == "approval", (cmd, verdict)
        assert "a path in Shadow Cursor's own data" in verdict.reason

    # F6 (amends decision 8): non-path positions (echo words, grep pattern) outside engines are allowed:
    assert policy.check_command(
        f"echo {sc_posix}/hud.json",
        roots=[str(wt_dir)],
        cwd=str(wt_dir),
        read_roots=[str(run_dir)],
    ).allowed
    assert policy.check_command(
        f"grep {sc_posix}/orchestration.sqlite a.txt",
        roots=[str(wt_dir)],
        cwd=str(wt_dir),
        read_roots=[str(run_dir)],
    ).allowed

    # cwd inside ShadowCursor (outside roots/read_roots) is also approval:
    v_cwd = policy.check_command("ls", roots=[str(wt_dir)], cwd=str(sc_dir))
    assert not v_cwd.allowed and v_cwd.klass == "approval"
    assert "a path in Shadow Cursor's own data" in v_cwd.reason

    # Worktrees and run folders under ShadowCursor stay reachable through the roots that grant them:
    assert policy.check_command("cat a.txt", roots=[str(wt_dir)], cwd=str(wt_dir)).allowed
    assert policy.check_command(
        f"cat {fwd(run_dir)}/summary.txt",
        roots=[str(ws_dir)],
        cwd=str(ws_dir),
        read_roots=[str(run_dir)],
    ).allowed
    assert policy.check_command(
        "cat notes.md",
        roots=[str(ws_dir)],
        cwd=str(ws_dir),
        read_roots=[str(run_dir)],
    ).allowed


def test_f3_git_rm_glob_pathspec_is_approval():
    """F3: git rm with a glob pathspec (*, ?, [, :(, :/) removes recursively without -r; approval."""
    for cmd in ("git rm -f '*'", "git rm '*'", "git rm -f 'src/*'", "git rm -f ':(glob)**'", "git rm -- '*.txt'"):
        verdict = policy.check_command(cmd, roots=["C:/repo"], cwd="C:/repo")
        assert not verdict.allowed, cmd
        assert verdict.klass == "approval", cmd
        assert "git rm with -r or a glob pathspec" in verdict.reason

    # Non-glob pathspecs remain allowed:
    for cmd in ("git rm a.txt", "git rm --cached a.txt", "git rm -- a.txt"):
        assert policy.check_command(cmd, roots=["C:/repo"], cwd="C:/repo").allowed, cmd


def test_f4_git_interactive_variants():
    """F4: git restore -p/--patch and git commit -c/--reedit-message are approval."""
    for cmd in (
        "git restore -p a.txt",
        "git restore --patch a.txt",
        "git commit -c HEAD",
        "git commit --reedit-message=HEAD",
        "git commit -cHEAD",
    ):
        verdict = policy.check_command(cmd, roots=["C:/repo"], cwd="C:/repo")
        assert not verdict.allowed, cmd
        assert verdict.klass == "approval", cmd

    # Non-interactive variants stay allowed:
    assert policy.check_command("git restore a.txt", roots=["C:/repo"], cwd="C:/repo").allowed
    assert policy.check_command("git commit -C HEAD", roots=["C:/repo"], cwd="C:/repo").allowed
    assert policy.check_command("git commit --reuse-message=HEAD", roots=["C:/repo"], cwd="C:/repo").allowed


@pytest.mark.medium
def test_f6_app_data_non_path_tokens(tmp_path, monkeypatch):
    """F6: non-path positions under app-data worktrees stay allowed."""
    appdata = tmp_path / "appdata"
    sc_dir = appdata / "ShadowCursor"
    wt = sc_dir / "worktrees" / "repo" / "run1" / "w1"
    (wt / "src").mkdir(parents=True)
    (wt / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(appdata))

    for cmd in ("echo ../x", "grep -rn '../' src", "git log --grep=../ --oneline"):
        assert policy.check_command(cmd, cwd=str(wt), roots=[str(wt)]).allowed, cmd



@pytest.mark.medium
def test_settings_file_is_forbidden_across_aliases_and_roots(tmp_path, monkeypatch):
    """Decision 11: settings.json and its .tmp are forbidden under any alias, even when roots contain app data."""
    appdata = tmp_path / "appdata"
    sc_dir = appdata / "ShadowCursor"
    sc_dir.mkdir(parents=True)
    settings_file = sc_dir / "settings.json"
    settings_file.write_text('{"version": 1}\n', encoding="utf-8")
    tmp_file = sc_dir / "settings.json.tmp"
    tmp_file.write_text('{"version": 1}\n', encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(appdata))

    settings_bs = str(settings_file)
    settings_fwd = str(settings_file).replace("\\", "/")
    tmp_bs = str(tmp_file)
    tmp_fwd = str(tmp_file).replace("\\", "/")
    sc_posix = str(sc_dir).replace("\\", "/")

    drive = settings_file.drive.rstrip(":").lower()
    gitbash_path = "/" + drive + settings_fwd[len(settings_file.drive):]
    mixed_case = sc_posix + "/SeTtInGs.JsOn"
    dotdot_path = sc_posix + "/runs/../settings.json"
    glob_path = sc_posix + "/settings.*"

    variants = [
        f"cat {settings_bs}",
        f"cat {settings_fwd}",
        f"cat {gitbash_path}",
        f"cat {mixed_case}",
        f"cat {dotdot_path}",
        f"cat {glob_path}",
        f"cat {tmp_bs}",
        f"cat {tmp_fwd}",
        f"touch {settings_fwd}",
        f"rm {settings_fwd}",
    ]

    roots = [str(sc_dir)]
    read_roots = [str(sc_dir)]

    for cmd in variants:
        verdict = policy.check_command(cmd, roots=roots, cwd=str(sc_dir), read_roots=read_roots)
        assert not verdict.allowed, cmd
        assert verdict.klass == "forbidden", (cmd, verdict)
        assert "Shadow Cursor's settings file" in verdict.reason, (cmd, verdict)

    verdict = policy.check_command("cat settings.json", roots=roots, cwd=str(sc_dir), read_roots=read_roots)
    assert not verdict.allowed
    assert verdict.klass == "forbidden", verdict
    assert "Shadow Cursor's settings file" in verdict.reason
