---
name: auto
description: Autonomously complete a task with a checkable goal by planning, delegating implementation through the delegate skill, verifying, reviewing and looping until the goal holds, stopping with a written decision list when something needs the user. Use when the user says "auto", "just get it done", "run autonomously", "finish this while I am away", or hands over a goal and leaves.
---

# Auto

Take a goal and finish it without the user, or stop with a list of the decisions only they can make. Never guess through a fork; never take an irreversible or outward-facing action.

## Contract

The argument is a checkable condition, the same contract as `/goal`: a test count, an exit code, a file that exists, a status output, a command that prints an expected value. A goal given as prose or as a file path is turned into a checkable condition first, stated back in one line, and pursued under that reading. Two readings that would produce materially different work is a stop condition, not a coin flip.

Budget flags, given by the user or defaulted: `--max-iterations` (default 5) and `--max-minutes` (default 90). A hit budget is a stop condition.

## Loop

1. Plan once: read the repository, the newest handoff and the plan file for this project, decide the approach and the file list, and write the goal check as a command that exits 0 when the goal holds. Run it first; a goal that already holds ends the run. When the goal is a new feature that touches three or more files or adds a data path, write the plan with the feature-brief skill at this step and continue without waiting for a go: the brief stays proposed, each decision it lists is taken with the recommended option and repeated on the decision list, its file list and constraints go into the delegate brief as if approved, a file the run adds beyond that list is named on the decision list, and its path goes in the final reply.
2. Implement through the delegate skill: one brief per iteration, the machine's implementer implements (Codex or a Sonnet agent, the delegate skill decides from codex_first), this skill never edits source itself. Follow-ups on the same task go through the delegate skill's resume step, never a fresh run.
3. Verify through the verify-pass skill on every implementer report. A refuted claim goes back through resume with the measurement attached.
4. Review: first mark every new file with `git add -N <path>` by explicit path so the runner's diff includes it (the runner diffs the working tree against the base and skips untracked files), then run the pr-review skill at tier 0 and tier 1 on the diff. Tier 2 runs only when tier 1 reports a finding or the diff touches auth, billing, a data path or a client repository. Confirmed findings go back through resume.
5. Run the goal check. Holds: go to Finish. Does not hold: next iteration, with the failing output in the brief.

The diff serves the goal and nothing else. A side issue the run notices (an unrelated bug, a cleanup, a review finding outside the goal) goes on the decision list with its file and line; it is never fixed in this run's branch.

Each iteration appends one row to `auto-trail.tsv` next to the newest handoff in the project (create it): iteration, what was done, why, evidence (the command and its observed value), result. Local only, never committed.

## Stop conditions

Any one of these ends the loop immediately and produces the decision list instead of another attempt:

- An action on the ask-first list of the user's CLAUDE.md: dropping tables, force pushes, history rewrites, deleting data, replaying into a live consumer, sending anything to a client or a shared channel, pushing to a remote, deploying, registering scheduled tasks or services, editing another machine.
- A permission denial from a hook or the classifier. Do not retry the denied action another way.
- An implementer quota exhaustion (Codex: exit 0 with no output file; a Claude agent: a usage-limit error). Record the session or agent id so the next session can resume it.
- The same finding failing after two resumes.
- A fork in the task that different readings would implement differently, or a fact the run needs that is not in the repository, the docs or the handoff.
- The iteration or minute budget.

## Finish

Whether the goal holds or a stop condition fired:

1. Commit once, here and nowhere earlier in the run: iterations leave their work in the tree and no iteration commits. Commit on a branch this run created (`auto/<goal-slug>`), staging by explicit path, when the tree has changes that pass tier 0; when that branch already carries this run's or today's unpushed commit, amend it instead of adding another. Never push. On a client repository, commit only if the project CLAUDE.md allows local commits from agents; otherwise leave the tree and say so.
2. Run the save skill with the handoff trigger so a fresh session can resume.
3. Reply with: the goal and whether it holds (with the check's output), the iterations used, the branch and commit hash if any, and the decision list: one bullet per decision the user must make, each with the reason it is theirs in one sentence and the recommended option first.

## Not done when

A state on this list looks finished and is not. Report it as the state it is, never as done; the status skill reads this list too.

- The goal check held in an earlier iteration but was not run on the final tree.
- The goal check was never seen to fail. Step 1 runs it before any work; when it passes there and the work is not already done, it tests the wrong thing. A goal that cannot run on the base (a file that does not exist yet) counts as failing there; say so in the trail.
- The commit exists but the handoff does not.
