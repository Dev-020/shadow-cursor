# Conventions for working with workers

This file is yours. Shadow Cursor seeded it when your run started and never overwrites it.
Change it as you learn what works for this repository; your brief names this file after a restart.

## Planning
- Write the plan in `notes.md` before adding tasks, and keep it current.
- One task is one reviewable change. Give it a clear title, a description a newcomer can act on,
  and `touches` that list every file or folder it may change.
- Tasks that touch the same files run one after another (`depends_on`), never at once.

## Briefing a worker
- A worker sees only its own tasks, your brief and the repository's AGENTS.md / CLAUDE.md.
  Anything else it needs from this run goes in the brief or in mail.
- Say what "done" means: the tests to run, the behaviour to check, what to leave alone.
- Ask for a short session log in the commit message when the change is not obvious.

## While workers run
- Don't wait inside a turn (no polling `list_workers`, no sleep): end your turn. Reports,
  questions, close outcomes and the user's messages arrive as mail and start your next turn.
- Answer questions promptly: a waiting worker spends its turn.
- Prefer `mail` over `tell` for anything that can wait for the worker's next turn; `tell` costs
  it a turn now.
- Redirect early when a worker drifts; stop a worker whose task no longer makes sense.
- Relay what one worker learns to another only when it changes the other's work.

## Reviewing and closing
- Read the worker's report and its diff before `approve_result`.
- After a close is merged, check the base branch before starting work that depends on it.
- A close that waits on the user (protected paths, a dirty primary tree) is the user's to
  resolve: tell them with `notify_user` and carry on with other work.

## Ending the run
- End the run with `end_run` once every task is complete or cancelled, and tell the user what
  was done and what was not.
