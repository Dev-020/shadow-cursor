"""
Stand-in for a Claude-engine worker CLI that actually touches the git worktree it runs in, for
O3's merge tests (close() needs a worker whose branch really has -- or doesn't have -- commits
ahead of base). Same stream-json protocol and stdin/stdout shape as fake_worker.py (see
internal notes); the payload is a text-only task brief and the
worker uses one Bash tool_use to run real git commands in its current working directory (the
caller is expected to launch this with cwd=<worktree path>, same as worker.py launches the real
CLI there).

Behaviour is chosen by a marker substring in the brief text, same convention as fake_worker.py's
"FAIL_TASK":
  "COMMIT_CHANGES"   -> writes a file and commits it (git author left as whatever `git config`
                        the repo/global config already provides -- the caller's fixture sets one)
  "EDIT_NO_COMMIT"   -> writes a file, leaves it staged-or-not but never committed
  "NO_CHANGES"       -> touches nothing; the tree is byte-identical to HEAD when this exits
Anything else raises at import/run time -- there is no silent default, so a merge test that
forgets a marker fails loudly instead of exercising the wrong variant.
"""

import json
import subprocess
import sys

VARIANTS = ("COMMIT_CHANGES", "EDIT_NO_COMMIT", "NO_CHANGES")


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def _git(*args):
    subprocess.run(["git", *args], capture_output=True, text=True, check=True)


def _select_variant(brief: str) -> str:
    matches = [v for v in VARIANTS if v in brief]
    if len(matches) != 1:
        raise ValueError(
            f"fake_worker_committing.py: brief must contain exactly one of {VARIANTS}, "
            f"found {matches!r} in {brief!r}"
        )
    return matches[0]


def run_variant(variant: str) -> str:
    """Performs the variant's real git work in the current directory and returns the result
    text. Split out from the stream-json loop so the smoke test can call it directly without
    piping stdin through a subprocess."""
    if variant == "NO_CHANGES":
        return "Looked at it; nothing needed changing."

    with open("fake_worker_committing_output.txt", "a", encoding="utf-8") as f:
        f.write(f"touched by {variant}\n")

    if variant == "COMMIT_CHANGES":
        _git("add", "fake_worker_committing_output.txt")
        _git("commit", "-m", f"fake_worker_committing: {variant}")
        return "Edited the file and committed it."

    return "Edited the file but left it uncommitted."  # EDIT_NO_COMMIT


def main():
    for line in sys.stdin:
        content = json.loads(line)["message"]["content"]
        brief = "".join(block.get("text", "") for block in content if block.get("type") == "text")
        variant = _select_variant(brief)

        emit({"type": "system", "subtype": "init", "model": "fake-worker-committing"})
        emit({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": f"# {variant}"}},
        ]}})

        try:
            result_text = run_variant(variant)
        except subprocess.CalledProcessError as exc:
            emit({"type": "result", "subtype": "error_during_execution", "is_error": True,
                  "result": f"fake worker: git failed: {exc.stderr or exc.stdout}"})
            continue

        emit({"type": "assistant", "message": {"content": [
            {"type": "text", "text": result_text},
        ]}})
        emit({"type": "result", "subtype": "success", "is_error": False,
              "result": result_text,
              "duration_api_ms": 1800, "usage": {"input_tokens": 300, "output_tokens": 90}})


if __name__ == "__main__":
    main()
