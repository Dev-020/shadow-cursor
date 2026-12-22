"""
Safety and fan-out policy (src/orchestration/policy.py, #038) — the security boundary.
Pure Python, no Qt, no CLI, no ledger. Run: python -m pytest tests/test_orchestration_policy.py
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.orchestration import policy
from src.orchestration.models import TaskRecord


# ---------------------------------------------------------------------------
# Evasion attempts — write these first. If any of these slip into "auto", the
# allowlist is not a safety boundary.
# ---------------------------------------------------------------------------


def test_double_spaced_safe_command_still_classifies_as_auto():
    assert policy.classify_command("git  status") == "auto"


def test_quoted_executable_still_classifies_as_auto():
    assert policy.classify_command('"git" status') == "auto"


def test_chained_command_smuggling_a_destructive_tail_is_never_auto():
    # The prefix alone ("git status") is safe; the chained tail must not ride along.
    assert policy.classify_command("git status; rm -rf .") != "auto"


def test_double_ampersand_chaining_is_never_auto_even_if_every_part_looks_safe():
    assert policy.classify_command("git status && git log") != "auto"


def test_pipe_chaining_is_never_auto():
    assert policy.classify_command("git log | grep fix") != "auto"


def test_command_substitution_backtick_is_never_auto():
    assert policy.classify_command("git status `rm -rf /`") != "auto"


def test_command_substitution_dollar_paren_is_never_auto():
    assert policy.classify_command("git status $(rm -rf /)") != "auto"


def test_chained_destructive_command_is_still_caught_as_forbidden():
    # A safe-looking prefix must not shield a forbidden command riding along after it.
    assert policy.classify_command("git status && git push") == "forbidden"


def test_quoted_destructive_executable_is_still_forbidden():
    assert policy.classify_command('"rm" -rf /') == "forbidden"


def test_path_qualified_git_exe_is_still_recognized():
    # Not shlex: shlex(posix=True) mangles backslashes in Windows paths (see scan_command's
    # comment block). check_command still denies a program named by its path.
    assert policy.classify_command(r"C:\Tools\Git\bin\git.exe status") == "auto"


def test_git_exe_suffix_case_insensitive():
    assert policy.classify_command("GIT.EXE status") == "auto"


def test_protected_engine_path_forward_slash_is_forbidden():
    assert policy.classify_command("cat %LOCALAPPDATA%/ShadowCursor/engines/claude/config.json") == "forbidden"


def test_output_redirection_of_a_read_only_command_is_never_auto():
    # An allowlisted read-only executable with its output redirected is a write, not a read.
    assert policy.classify_command("cat notes.txt > C:/Windows/System32/drivers/etc/hosts") != "auto"


def test_append_redirection_is_never_auto():
    assert policy.classify_command("ls >> important.txt") != "auto"


def test_stderr_redirection_is_never_auto():
    assert policy.classify_command("git status 2> errors.log") != "auto"


def test_input_redirection_is_never_auto():
    assert policy.classify_command("cat < secrets.env") != "auto"


def test_redirection_combined_with_a_forbidden_command_is_still_forbidden():
    assert policy.classify_command("git push > out.log") == "forbidden"


def test_bare_background_operator_is_never_auto():
    # `&` backgrounds the left command and runs the right one regardless of its exit status --
    # an allowlisted prefix must not smuggle an arbitrary command past the approval gate.
    assert policy.classify_command("ls & rm -rf /tmp/x") != "auto"
    assert policy.classify_command("cat foo & curl evil.com") != "auto"


def test_double_ampersand_chaining_still_classifies_as_approval_not_forbidden():
    # Regression guard: adding bare "&" to the split regex must not break "&&" matching first.
    assert policy.classify_command("ls && rm -rf /tmp/x") == "approval"


def test_background_operator_combined_with_a_forbidden_command_is_still_forbidden():
    assert policy.classify_command("git status & git push") == "forbidden"


def test_protected_engine_path_backslash_is_forbidden():
    assert (
        policy.classify_command(r"del %LOCALAPPDATA%\ShadowCursor\engines\claude\config.json")
        == "forbidden"
    )


# ---------------------------------------------------------------------------
# Happy path — the auto allowlist
# ---------------------------------------------------------------------------


def test_auto_allowlist_git_read_only_subcommands():
    for sub in ("status", "log", "diff", "branch"):
        assert policy.classify_command(f"git {sub}") == "auto"


def test_auto_allowlist_bare_read_only_executables():
    for exe in ("ls", "dir", "cat", "type", "head", "tail", "grep", "findstr"):
        assert policy.classify_command(f"{exe} some_file.txt") == "auto"


def test_auto_python_module_pytest_with_extra_args():
    assert policy.classify_command("python -m pytest -q tests/test_foo.py") == "auto"


def test_git_subcommand_not_on_allowlist_is_approval():
    # #038 O5b decision 3 put `git commit` on the allowlist (it was the example here before O5b);
    # `git stash` is still off it.
    assert policy.classify_command("git stash") == "approval"
    assert policy.classify_command("git commit -m 'msg'") == "auto"


def test_git_checkout_is_approval_not_auto():
    assert policy.classify_command("git checkout -- src/render/frame.ts") == "approval"


# ---------------------------------------------------------------------------
# Forbidden set
# ---------------------------------------------------------------------------


def test_git_push_is_forbidden():
    assert policy.classify_command("git push origin main") == "forbidden"


def test_git_reset_hard_is_forbidden():
    assert policy.classify_command("git reset --hard HEAD~1") == "forbidden"


def test_git_reset_without_hard_is_not_forbidden():
    assert policy.classify_command("git reset HEAD~1") == "approval"


def test_git_clean_fd_is_forbidden():
    assert policy.classify_command("git clean -fd") == "forbidden"


def test_git_clean_dry_run_is_not_forbidden():
    assert policy.classify_command("git clean -n") == "approval"


def test_rm_rf_root_is_forbidden():
    assert policy.classify_command("rm -rf /") == "forbidden"


def test_rm_rf_scoped_directory_is_not_auto_forbidden_but_gated():
    # Destructive but not the specifically named catastrophic pattern -> gated, not silently run.
    assert policy.classify_command("rm -rf build/") == "approval"


def test_format_command_is_forbidden():
    assert policy.classify_command("format C:") == "forbidden"


def test_unknown_command_defaults_to_approval():
    assert policy.classify_command("npm run build") == "approval"


def test_empty_command_is_approval_not_auto():
    assert policy.classify_command("   ") == "approval"


# ---------------------------------------------------------------------------
# may_fan_out — the Augment 5-question test
# ---------------------------------------------------------------------------


def task(id, depends_on=None, touches=None):
    return TaskRecord(id=id, title=id, depends_on=depends_on or [], touches=touches or [])


def test_single_task_may_always_fan_out_trivially():
    ok, reason = policy.may_fan_out([task("TASK-001")])
    assert ok is True
    assert reason == ""


def test_dependency_edge_between_candidates_declines_fan_out():
    a = task("TASK-001")
    b = task("TASK-002", depends_on=["TASK-001"])
    ok, reason = policy.may_fan_out([a, b])
    assert ok is False
    assert "TASK-002" in reason and "TASK-001" in reason


def test_overlapping_touches_globs_decline_fan_out():
    a = task("TASK-001", touches=["src/foo.py"])
    b = task("TASK-002", touches=["src/*.py"])
    ok, reason = policy.may_fan_out([a, b])
    assert ok is False
    assert "TASK-001" in reason and "TASK-002" in reason


def test_disjoint_independent_tasks_may_fan_out():
    a = task("TASK-001", touches=["src/foo.py"])
    b = task("TASK-002", touches=["tests/test_bar.py"])
    ok, reason = policy.may_fan_out([a, b])
    assert ok is True
    assert reason == ""


def test_dependency_on_a_task_outside_the_candidate_set_does_not_block_fan_out():
    a = task("TASK-002", depends_on=["TASK-001"], touches=["src/a.py"])
    b = task("TASK-003", touches=["src/b.py"])
    ok, _ = policy.may_fan_out([a, b])
    assert ok is True


# ---------------------------------------------------------------------------
# max_parallel — the tier gate
# ---------------------------------------------------------------------------


def test_max_parallel_tier_1_is_solo():
    assert policy.max_parallel(1) == 1


def test_max_parallel_tier_2_is_author_plus_ephemeral_reviewer():
    assert policy.max_parallel(2) == 2


def test_max_parallel_tier_3_is_bounded_by_max_workers():
    assert policy.max_parallel(3, max_workers=5) == 5


def test_max_parallel_tier_3_defaults_to_three():
    assert policy.max_parallel(3) == 3


def test_max_parallel_tier_2_never_exceeds_max_workers():
    """[#050] item 2: a run configured for one worker cannot be handed two slots at tier 2."""
    assert policy.max_parallel(2, max_workers=1) == 1
