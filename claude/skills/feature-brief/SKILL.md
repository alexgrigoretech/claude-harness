---
name: feature-brief
description: Write the three page A4 PDF brief that comes before a new feature is built, with what gets built, a data flow diagram, the files it touches, the constraints, the risks and the decisions owed, then wait for the go. Use when the user says "feature brief", "brief before the build", "plan as a PDF", "show me what we will build", "explain the feature before building", or at the plan step of a new feature that touches three or more files or adds a data path. Not for a fix, a docs or config change, or a pull request that already exists, which gets the pr-brief skill.
---

# Feature brief

Three pages, A4, always three, for the person who decides whether a feature gets built as planned, read before the first edit. Page one says what gets built: the change for the reader, what is in and not in the build, the decisions owed and where the feature sits in the larger flow. Page two shows how the data flows: one diagram with numbered arrows, the files that get touched and a table of what moves along each arrow. Page three holds the limits and the order: the constraints with their source, the risks with a state, the build steps with who does each, what happens when it fails and what done means. Show it, do not tell it: a flow goes in the diagram, a count in the strip, and prose stays to a sentence or two per block. Local only: the HTML and the PDF live in `~/.claude/plans/feature-briefs/` and are never committed, never bundled and never sent anywhere.

The page is design content, so it is written by Fable or Opus (the session model when it is one of those, otherwise an Opus agent), never by Codex, Sonnet or Haiku. It follows the design skill: `DESIGN.md` next to this file holds the brief's tokens, its one bold element and its decisions, and every brief is checked as the Render section says. A change to `template.html` itself runs the design skill (review, then refine under its iteration gate) against that `DESIGN.md`, with two filled renders: a small feature of six files, and a dense one (twelve files in eight rows, eleven diagram boxes, seven numbered flows, a two line title, four decisions, six constraints, five risks, six steps, four failure cases).

## When it runs

At the plan step, before the first edit, by itself: for a new feature that touches three or more files or adds a data path (a new table, topic, endpoint, job or file that other code reads). Never for a fix, a refactor that keeps behaviour, docs or config; those get the plan as text. On an explicit ask it runs for anything.

In a session the person is sitting in, the brief is the plan and the build waits: nothing is edited, delegated or scaffolded until the person says go. A run with no person to answer does not wait: the auto skill, a headless `claude -p` or remote prompt, a subagent. There the brief stays `proposed`, every decision keeps its `owed` chip with the option the run took written first, the proposed file list and constraints are used as if approved, a file the build adds beyond that list is recorded in the final reply, and so is the brief's path.

## Gather

Nothing is written yet, so the brief carries planned counts and measured facts about what exists, and says which is which. No line counts, no hours, no percent.

1. The project: the repository's short name (the folder name of the clone), shown as the project chip on every page.
2. The ask: what the person wants, in their words, and the reading the plan takes of it. Two readings that would build different things is a decision owed, not a choice made silently.
3. The files: every file the build adds, changes or deletes, each confirmed against the repository (a changed file exists today, a new one does not), with its role in one line. Callers and tests of the changed code are found by search, never assumed.
4. The flow: what the feature reads, what it does and what comes out, and for each hop the form of the data (a schema, a file type, a message) and its size, measured where it exists (a row count from a query, a file size from the disk) and marked planned where it does not. An estimate shows its arithmetic.
5. Where it sits: the larger flow the feature joins (a pipeline, a request path, a working routine), five to seven steps, with the steps the person takes.
6. Constraints: the house rules, platforms, compatibility promises, budgets and data contracts that bound the build, from the project CLAUDE.md, the newest handoff and the plan, each with its source in one or two words.
7. Risks and gaps: what can go wrong, what nothing proves yet, what the build leaves out on purpose, each with a state.
8. Failure cases: what the finished feature does when an input is bad, a dependency is down or a check does not pass.
9. Decisions owed: every fork that is the person's to take, with the recommended option first and the other in one sentence. A fork the plan can settle from the repository is settled and not listed.
10. The build order: the steps in the order they will happen and who does each (the person, the implementer, the session model), and the checks that prove done: a command and the value it must print, a test count, a file that exists.

## Write

1. Copy `template.html` from this skill's folder to `~/.claude/plans/feature-briefs/<repo>-<slug>.html`, where the slug is two to four words in kebab case that name the feature.
2. Fill every placeholder comment and delete the guidance comments. Keep the three `section class="page"` blocks and their order. Every list row is one line; a row that wraps is reworded shorter, never set smaller, and no item is dropped to make room: files past the row limit fold into folder rows, and a list past its limit merges its closest items into one row.
3. Page one, top: the project chip, the state pill (`proposed`), the date, then a title that says what the feature does for the reader (at most two lines, never a branch or file name) and a lede of at most two lines.
4. The number strip: new files, changed files, build steps, constraints, risks, decisions. Each number equals the length of its list on pages two and three; the decisions tile takes the class `owed` while any is owed. The caption under it carries at most one more sentence, for a number that needs its source.
5. Today and with this feature: two or three short sentences each.
6. In this build and not in this build: two to four items each. The second list names what a reader could expect and will not get.
7. Decisions: at most four, each a bold lead, the call, the other option and an `owed` chip. With none, the box keeps one sentence saying so.
8. Where it sits: the strip of five to seven boxes, this feature as the wide `new` box, the person's steps as `you`.
9. Page two, the diagram: one SVG in the template's 688 wide viewBox (one unit is one CSS pixel, so text stays at its point size), height 240 to 322, at most twelve boxes in three lanes: what it reads, what it does, what comes out. Classes `box` (exists today), `new` (this feature), `you` (the person's step), `bad` (a destructive outcome), `arrow`, `back` (a dashed return path), `mono` (code identifiers only), `cap`, `lane`. Budget about 6.2 units per character of sans text and 6.8 of mono, plus 12 of padding on each side of a box. Every arrow that carries data gets a numbered dot, drawn last so no line crosses it; at most seven. Keep only the legend keys the diagram uses.
10. What gets touched: one row per file, new files first, at most eight rows; past eight files, one row per folder with its file count, and a last "n other files" row when that is still past eight. A path of more than about 34 characters wraps to a second line, which fits up to six rows; at seven or eight rows every path stays on one line.
11. What moves along the arrows: one row per numbered dot, with what moves, its form and size, and where it lives (and whether it is only read).
12. Page three: three to six constraints with a source chip; two to five risks with a state chip (`c-limit` known limit, `c-untested` not tested, `c-follow` later on the person's go, plain for accepted); three to six build steps with who does each, the person's go first while the brief is proposed; two to four failure cases.
13. Who writes what: one bar segment per kind of file present, its `flex` equal to the file count (`s-code` source by the implementer, `s-page` pages and CSS by the session model, `s-docs` docs, rules and config, `s-tests`), with a key line each. Done means: two to four checks that can be run.
14. House rules: no em dashes or double dashes in the copy (a command flag quoted as a command is not copy), sentence case, no AI phrasing, no closing line that restates. No client data, real identifiers or credentials on the page.

## Render

1. `python <install folder>/tools/render_design.py ~/.claude/plans/feature-briefs/<name>.html --pdf --out ~/.claude/plans/feature-briefs` writes `<name>.pdf` and prints its absolute path. The install folder is the harness clone or bundle named in `~/.claude/local/machine.md`. A PDF that is open in a viewer cannot be overwritten on Windows: render under a new name with `--name <name>-v2` and say so.
2. `python <install folder>/tools/check_design.py --design <this skill's folder>/DESIGN.md ~/.claude/plans/feature-briefs/<name>.html` exits 0. The checker enforces colors and pixel values only. A finding is fixed in the brief with a token from `DESIGN.md`; a value the brief needs and the file lacks is a template change, not a brief change.
3. Read the PDF back with the Read tool. Exactly three pages: a fourth page means a block is too long, so shorten the copy or fold rows together as the Write section says, never drop an item and never shrink a font below 8pt. A footer alone on a page is the usual sign of one wrapped row. Diagram text clipped by its box, or a line through a numbered dot, is fixed in the SVG coordinates.
4. Open the finished PDF in the person's default viewer without asking: `Start-Process "<pdf>"` from PowerShell on Windows, `open "<pdf>"` on macOS, `xdg-open "<pdf>"` on Linux with a desktop. Skip it only on a host with no display (a headless `claude -p` run, an ssh session) and say so.
5. Reply with the PDF path, the checker exit and the page count, then the decisions owed, one line each with the recommended option first, and end by asking for the go. Do not restate the brief in the chat.

## After the answer

1. Changes: edit the same HTML, render and check again, open it, and ask again. The brief is never left describing a plan that was talked past.
2. The go: set the state pill to `approved` on all three pages, mark each decision `decided` with the option that was taken, switch the decisions box to its `decided` class, and render once more. The approved file is the record of what was agreed.
3. The build starts from the approved brief: its file list is the allowed file list of the delegate brief, its constraints go into the brief's constraints, and its done means are the acceptance checks. A file the build needs and the brief does not list is said to the person before it is touched.
4. No answer: nothing is built. The brief stays `proposed`, and the save skill's handoff names its path so the next session can pick it up.

## Done means

Three A4 pages in `~/.claude/plans/feature-briefs/`, page one readable on its own, every arrow that carries data numbered and explained, every number a planned count or a measured fact that says which, the design checker at exit 0, the PDF read back at exactly three pages and opened, and either the person's go recorded on an approved render or the brief left proposed with nothing built.
