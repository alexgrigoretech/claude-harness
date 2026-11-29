---
name: pr-brief
description: Write the two page A4 PDF brief that accompanies every pull request, from the branch's diff, line counts, commits, review findings and plan status. Use when the user says "pr brief", "brief for the PR", "the one pager", "the two pager", "write the PDF for the PR", or after a PR exists in the takeoff or merge skills. Not for the PR body itself, which the takeoff skill writes.
---

# PR brief

Two pages, A4, always two, for the person who merges without reading the diff. Page one is the high level read: the project, what the PR does, the line counts, before and after, what to know, and progress against the task and the long term plan. Page two is the detail: one diagram of how it works, the lines per file, the review outcome, the tests and what comes next. Show it, do not tell it: a number goes in a tile, a bar or a ring, and prose stays to a sentence or two per block. Local only: the HTML and the PDF live in `~/.claude/plans/pr-briefs/` and are never committed, never bundled and never attached to the PR.

The page is design content, so it is written by Fable or Opus (the session model when it is one of those, otherwise an Opus agent), never by Codex, Sonnet or Haiku. It follows the design skill: `DESIGN.md` next to this file holds the brief's tokens, its one bold element (the headline) and its decisions, and every brief is checked and scored as the Render section says. A change to `template.html` itself runs the design skill (review, then refine under its iteration gate) against that `DESIGN.md`, with two filled renders: a small merged PR, and a dense one (twelve files, failing tests, unreviewed, open, a two line title).

## Gather

Every number is pasted from a command run for this brief, never estimated.

1. The project: the repository's short name (the folder name of the clone, for example `harness`), shown as the project chip on both pages.
2. The branch against its base: `git log --oneline <base>..<branch>`, `git diff --shortstat <base>...<branch>` for the totals and `git diff --numstat <base>...<branch>` for the per file counts (a binary file prints `-`; count it as 0 lines and say "binary" in its row). After a squash merge, use the merge commit's parent and the merge commit. On a stacked branch, the base is the previous branch of the stack, so the brief describes only this PR's own commits.
3. Lines by kind, from the numstat rows, first match wins in this order: tests (a path with a `test` or `tests` part, or a name starting with `test_` or ending in `_test`, `.test` or `.spec` before the extension), docs (`.md`, `.txt`, `.rst`), config (`.json`, `.yml`, `.yaml`, `.toml`, `.ini`, `.cfg`), code (any other text source), other (binary). Each kind's lines are its insertions plus deletions.
4. The review: the findings from the pr-review or code-review run on this diff and what was done with each (fixed, declined, moved to follow-ups, still open). A finding with no recorded outcome is counted as unknown, never guessed. A brief for a change that was never reviewed says so in the review block and in what to know.
5. The plan counts. Where the plan tools are installed, `python tools/masterplan.py table` from the repository gives the decisions and their status; count done over live decisions, with rejected excluded and partial as half. Otherwise use the checklist in `docs/PLAN.md`. Where neither exists, the task count only. Always write the arithmetic next to the number, and show a partial both ways (counted as half, and as not done).
6. The task: how many pieces the task named in the handoff or plan has, which are merged, which this PR delivers, and the percent with and without this PR counted.
7. Tests: the suite counts the gate printed, with the commit, the shell and the log path.

## Write

1. Copy `template.html` from this skill's folder to `~/.claude/plans/pr-briefs/<repo>-pr<n>.html`. Before a PR number exists, name it after the branch (`<repo>-<branch-slug>.html`) and copy it to the numbered name once the PR is open.
2. Fill every placeholder comment and delete the guidance comments. Keep the two `section class="page"` blocks and their order.
3. Page one, top: the project chip, the PR number, the state pill (`open`, `merged` or `draft` as the class), the date, the branch into its base, then a title that says what the PR does for the reader (at most two lines, never the branch name) and a one sentence lede.
4. The number strip: added, removed and net lines, files with the number of folders they sit in, commits, tests. Under it the ratio bar (insertions and deletions over their sum, widths adding up to 100) and one caption line on what the ratio says.
5. Before and after: two or three short sentences each, then one sentence on what it changes about the way we work. Name a file only where the reader must go there.
6. What to know: three bullets at most, each with a bold lead of a few words. A risk, a limitation, a decision owed, a number that changes what the reader does.
7. Progress: two rings, the task (pieces done over pieces, percent with this PR counted) and the long term plan (decisions done over live decisions). Each ring's `stroke-dasharray` is `<percent> 100` and its text is the same percent; the arithmetic sits next to it.
8. Page two, the diagram: one SVG in the template's 688 wide viewBox (one unit is one CSS pixel, so text stays at its point size), height 200 to 280 (280 with eight file rows is the most page two holds), at most ten boxes with the template's classes (`box`, `new`, `bad`, `arrow`, `mono`, `cap`). Budget about 6.2 units per character of sans text and 6.8 of mono, plus 12 of padding on each side of a box. Keep only the legend keys the diagram uses, and at most one sentence of caption.
9. Where the lines went: one row per file, largest churn first, at most eight rows; past eight files, one row per folder, and a last "n other files" row when that is still past eight. Each bar's widths are the row's insertions and deletions over the largest row's insertions plus deletions, so the largest row fills its track. Next to it the donut of lines by kind, one circle per kind present.
10. Review: one stacked bar whose segment `flex` values are the finding counts by outcome, with a key line per outcome. Tests: the count, the skips and failures, and where the run happened; add the `fail` class when anything failed.
11. What comes next: three items at most, each with an owner chip (`you`, `next PR`, `follow-up`).
12. House rules: no em dashes or double dashes in the copy (a command flag quoted as a command is not copy), sentence case, no AI phrasing, no closing line that restates. The copy goes through `python <install folder>/tools/check_writing.py` only when it is kept as prose; the HTML is checked by reading the render.

## Render

1. `python <install folder>/tools/render_design.py ~/.claude/plans/pr-briefs/<name>.html --pdf --out ~/.claude/plans/pr-briefs` writes `<name>.pdf` and prints its absolute path. The install folder is the harness clone or bundle named in `~/.claude/local/machine.md`.
2. `python <install folder>/tools/check_design.py --design <this skill's folder>/DESIGN.md ~/.claude/plans/pr-briefs/<name>.html` exits 0. The checker enforces colors and pixel values only; point sizes and spacing are checked by reading the render. A finding is fixed in the brief with a token from `DESIGN.md`; a value the brief needs and the file lacks is a template change, not a brief change. Write the PR number bare inside the `prn` spans; the `PR #` prefix comes from CSS, because the checker reads a three or four digit `#123` as a hex color.
3. Read the PDF back with the Read tool. Exactly two pages: a third page means a block is too long, so cut copy or rows, never shrink a font below 8pt; a page that looks empty means a block is missing. Diagram text clipped by its box is fixed in the SVG coordinates.
4. Score the render with the design skill's review (`references/rubric.md` and `references/tells.md` in the design skill's folder), adapted to print: the two PDF pages are the render, and the phone width, dark and reduced motion renders do not apply. Clipped or overlapping text, a third page or an unreadable number is a P0 and is fixed before the brief is opened; a tell that `DESIGN.md` does not decide is fixed in the brief. Report one line: the checker exit, the lowest dimension and its score, the tells count, the verdict.
5. Open the finished PDF in the person's default viewer without asking, every time a brief is rendered, including when the takeoff or merge skill or the pr_brief_nudge hook triggered it at PR creation: `Start-Process "<pdf>"` from PowerShell on Windows, `open "<pdf>"` on macOS, `xdg-open "<pdf>"` on Linux with a desktop. Skip it only on a host with no display (a headless `claude -p` run, an ssh session) and say so. Several briefs in one pass open together after the last one renders.
6. Print the PDF path and the design line in the reply. When the takeoff or merge skill called this skill, that skill prints the path in its report.

## Done means

Two A4 pages in `~/.claude/plans/pr-briefs/`, page one readable on its own, every number traceable to a command run for this brief with its arithmetic beside it, the design checker at exit 0 and a passing rubric verdict, rendered from the HTML next to it, and the path printed.
