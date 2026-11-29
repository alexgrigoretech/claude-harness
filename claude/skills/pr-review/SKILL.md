---
name: pr-review
description: Run the tiered pull request review process. Use when the user says "pr", "pr review", "review this PR", "cheap review", "run the reviewers", "pre-push review", or asks for a pull request review before pushing.
---

# PR review

Run the tiers in order. Stop immediately when a deterministic gate fails and report its output. The takeoff skill calls this skill before it pushes.

## Tier 0: deterministic gates

1. Read the repository's `CLAUDE.md` and run its test and lint commands.
2. List changed documentation files. When there are any, run `python tools/check_writing.py <changed docs>` from the repository if that checker exists, otherwise use `python <harness install folder>/tools/check_writing.py <changed docs>`, where the install folder is the one named in `~/.claude/local/machine.md`. When the changed docs are the project's own prose (handoffs, plans, READMEs, skill files), run a second pass with `--rules hard-wrap` on those files (the option replaces the default set, so it is a separate run); never on vendored or upstream documents wrapped at 80 columns.
3. List the project's own changed UI files (css, scss, html, jsx, tsx, vue, svelte; not templates or skill files shipped under `claude/` or `templates/`). When there are any and the repository has a `DESIGN.md`, run `python <harness install folder>/tools/check_design.py --design DESIGN.md <changed UI files>` next to the writing checker. Without a DESIGN.md the design checker does not run in this tier; the design skill creates the file first.
4. When `gitleaks` is installed, run it against the working tree. Treat every nonzero result from a required test, lint, writing, design, or secret gate as a stop condition (the design checker's exit 2 for a malformed DESIGN.md or a missing path included).

## Tier 1: cheap reviewers (Gemini through agy, Codex read-only, Sonnet 5.5 at medium effort with one turn and no tools, Kimi and Muse where installed)

Before running the runner, mark new files with `git add -N <path>` by explicit path; the runner diffs the working tree against the base and would otherwise skip untracked files. Take the harness install folder from `~/.claude/local/machine.md` (the clone on the machine that holds it, the bundle folder elsewhere; `tools/` is present in both). Run `python <harness install folder>/tools/pr_review_runner.py --base <default branch>` with the interpreter the machine file names, then read `pr-review-findings.json`. The default reviewers are `agy` (Gemini 3.8 Flash at low effort through the Antigravity CLI wrapper `tools/agy_llm.py`, about 5 s a diff), `codex` (`codex_model` from the machine json, gpt-6.2-sol where the login has it, `--sandbox read-only`, about a minute a diff), `sonnet` (Sonnet 5.5 through `claude -p`, medium effort, one turn, no tools), `kimi` (Kimi Code on the Kimi for Coding subscription through `tools/kimi_llm.py`, about 8 s for a short prompt; the CLI takes no stdin, so the wrapper hands it the prompt as a file through a Read-only agent profile and deletes its own session afterwards) where Kimi Code is installed, and `muse` (Muse Wonder Full through Meta's Muse Code CLI and `tools/muse_llm.py`, about 11 s a diff on the subscription login) where Muse Code is installed. Haiku (claude-haiku-5-5 through `claude -p` through the claude on PATH (the pooled launcher where one is installed), effort from modelSettings, one turn, no tools) is opt-in since 2026-10-17 (low precision in the review log) and is included with `--reviewers agy,codex,sonnet,haiku`. The runner drops both kimi and muse on client machines, since the diff would leave the machine for Moonshot or Meta. Each reviewer sees only the diff and the body, so expect claims about symbols defined outside the diff (a missing import that sits on line 1, for example); tier 2 refutes those. A reviewer failure does not invalidate successful reviewer output, but no successful reviewer is a stop condition for this tier.

A machine level `pr_review_reviewers` list replaces the defaults entirely, so its Haiku entry must include `"optional": true` to keep Haiku opt-in. On a machine with codex_first false, the codex reviewer is absent and its failure is ignored like any other reviewer failure; such a machine sets pr_review_reviewers to the reviewers it has, each as a full entry with name, cmd and stdin copied from the runner's defaults.

## Tier 2: verification review (Claude)

Model rule (2026-09-14): tier 2 runs on Fable, the session model, because this tier is the last gate before push and the one that refutes cheap claims. Fall back to Opus only when the usage window is blocking work, and then only for diffs under about 300 lines that touch no auth, billing, data path or client repository, and where agy and Codex agree. `/code-review` runs on the session model, so an Opus review means a session started with `/model opus` (never saved on a host that runs headless jobs) or a subagent with a model override; say which model reviewed in the report.

Run `/code-review medium` once. Paste every tier 1 finding under the heading `claims to verify or refute`, each with its reviewer name. The resulting review must label every cheap finding as confirmed, refuted, or out of scope, and must include any independent findings from the high-confidence review.

## Tier 3: feedback to the implementer

A confirmed finding that fails safe, is a nit or is cosmetic is labelled closed: one line of reason, listed in the PR brief's gaps, not sent back for a fix and not carried. A confirmed finding outside the feature the pull request ships is labelled follow-up only when it can break something real; it is reported to the user with its file and line and becomes a PR only on the user's go, unless it is a defect the change itself introduced, which is fixed here. Send the remaining confirmed findings back to the session that produced the change: the delegate skill's resume step on the session or agent that produced the change with the findings as the brief (file, line, claim, evidence, and what "fixed" means for each). Re-run tier 0 after every fix cycle. Repeat tier 1 and tier 2 when a fix materially changes the reviewed logic. Report to the user per reviewer: findings, confirmed, refuted, and what was fixed.

After each real run, append one line to `~/.claude/plans/harness-pr-review-log.md` containing the date, repository, reviewer names, finding count, confirmed count, and refuted count. Keep the log free of diff content and client details so the decision after 10 pull requests has usable aggregate data.
