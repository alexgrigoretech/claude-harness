---
# DESIGN.md for the feature brief. Tokens above the line are the only values template.html may use (the checker enforces the colors and pixel values; the rest is checked on the render); prose below the line is the intent the tokens cannot carry.
# The tokens are the PR brief's, so the plan and the report of one feature read as one pair. A token change is made in both files.
# Lint: python <harness>/tools/check_design.py --design claude/skills/feature-brief/DESIGN.md <brief html>.
name: "Feature brief"
version: 1
base_unit: 4
color:
  primary:
    100: "#e4efec"
    500: "#0f5c4f"
  neutral:
    50: "#ffffff"
    100: "#f7f5f0"
    200: "#fbfaf7"
    300: "#ddd7cd"
    400: "#b9b2a6"
    500: "#6f6962"
    700: "#5d5853"
    900: "#1c1a17"
  accent:
    500: "#0f5c4f"
  kind:
    tests: "#4f8a73"
    docs: "#c49a5a"
    config: "#8a847c"
  semantic:
    background: neutral.50
    surface: neutral.100
    figure: neutral.200
    text: neutral.900
    text-muted: neutral.700
    text-faint: neutral.500
    border: neutral.300
    action: primary.500
    action-hover: primary.500
    action-text: neutral.50
    focus: accent.500
    success: "#2e7d4f"
    warning: "#9a4a0e"
    warning-soft: "#f8ecdf"
    danger: "#b03a2e"
    danger-strong: "#9b2c2c"
    danger-soft: "#f6e3e3"
type:
  display:
    family: "IBM Plex Sans"
    weights: [600, 700]
  body:
    family: "Source Serif 4"
    weights: [400, 600]
  mono:
    family: "IBM Plex Mono"
    weights: [400, 600]
  scale:
    xs: 10
    sm: 11
    md: 13
    lg: 14
    xl: 21
    2xl: 29
  line_length_max_ch: 95
  line_height:
    body: 1.45
    heading: 1.15
spacing:
  scale: [4, 8, 12, 16, 24, 32]
radius:
  sm: 2
  md: 4
  full: 9999
shadow:
  sm: "none"
  md: "none"
motion:
  hover_ms: 0
  enter_ms: 0
  exit_ms: 0
  easing: "linear"
  reduced_motion: required
breakpoints:
  phone: 390
  laptop: 1280
  wide: 1920
icons: "none; marks are drawn in inline SVG with the tokens above"
---

# Feature brief design

A printed A4 document in three pages for the person who decides whether a feature gets built as planned, read before the first edit. It is the planning twin of the PR brief and shares its tokens: the same paper, ink, green accent, serif body and sans headings, so the picture of the plan and the picture of what was built read as one pair. Points are the unit in the template (the type scale above is the pixel equivalent of 7.5, 8, 10, 10.5, 16 and 22pt); the checker enforces only the colors and pixel values, so the spacing steps in points (2, 3, 4, 6, 8, 9, 10, 12 and 16) and the 8pt type floor are checked by reading the render. Text inside an SVG is sized in pixels: 11px is the smallest (8.25pt).

## The one bold element

The headline on page one: what the feature does for the reader, in the display face at 22pt bold, with the one sentence lede under it. The data flow diagram on page two is the largest thing in the document, and it stays quiet: tinted boxes, one arrow color, no decoration.

## What this product must never look like

- A specification: no numbered requirement lists, no tables of fields, no paragraphs past three sentences.
- A dashboard: no stat cards in boxes, no tiles with icons, no gradient numbers.
- A slide: no centered text, no one line per box, no decorative illustration.
- An estimate: no line counts, no hours, no percent done. Nothing is written yet, so the only numbers are planned counts and measured facts about what exists.

## References

- The PR brief template in this repository (`claude/skills/pr-brief/`): taken, every token, the masthead, the number strip, the before and after pair, the diagram panel and its legend; rejected, the progress rings and the lines per file, which describe work that exists.
- A data flow diagram in the Yourdon and DeMarco style (sources left, processes in the middle, stores right, labelled flows): taken, the three lanes and a label on every flow, here as a number that points to a table row; rejected, the circles and open-ended store symbols, which a reader outside the method has to learn.

## Hierarchy

Three levels: the headline (display, 22pt, ink), section headings and the large numbers (display, 10.5 to 16pt semibold, ink), body and captions (serif 10pt ink, sans 8 to 8.5pt muted or faint). Section headings are in sentence case with no letter spacing. Groups are separated by 10pt; rows inside a list by a hairline and 3pt.

## Layout

A4 portrait, margins 13, 14, 12 and 14mm, one column of 182mm. Page one stacks the masthead, the strip of planned counts, today against with this feature as a pair, in and not in this build as a pair, the decisions box, and the strip that shows where the feature sits, anchored to the bottom. Page two stacks a short masthead, the data flow diagram in its panel, the files that get touched, and the table of what moves along the numbered arrows. Page three stacks a short masthead, the constraints, the risks, the build order and the failure cases as hairline lists, and who writes what beside done means, anchored to the bottom. Exactly three pages; a fourth page is a defect.

## States

The template covers: the brief proposed or approved (the pill on all three pages); decisions owed (the warm box, an owed chip each, the count in the warning color), all decided (the neutral box with the accent edge, a decided chip each) or none; files new, changed or deleted; risks as known limit, not tested, later or accepted; a diagram box as existing, this feature, the person's step or a destructive outcome. A dense render (twelve files in eight rows, eleven diagram boxes, seven numbered flows, a two line title, four decisions, six constraints, five risks, six steps, four failure cases) must still be three pages.

## Copy voice

Plain words for a reader who will not write the code. Sentence case everywhere. Every list row is one line. Numbers are planned counts or measured facts, and say which. No em dashes or double dashes in the copy, no AI phrasing, no closing line that restates.

## Decisions

- 2026-12-15: three pages, like the PR brief: what gets built and the decisions owed, the data flow with the files, the limits with the build order. The owner approved the first sample in that shape.
- 2026-12-15: the strip of six numbers on page one is kept from the PR brief, with no boxes, no icons and numbers smaller than the headline. It holds planned counts only, each the length of a list further on, so it works as a table of contents with sizes and not as a stat row.
- 2026-12-15: the numbers in front of the decisions and the build steps are real references (the copy says "decision 3", the steps are a sequence), not decoration.
- 2026-12-15: every arrow that carries data has a number, and the table under the diagram says what moves along it, in what form and size, and where it lives. The diagram alone showed the shape of the flow and not the data.
- 2026-12-15: the scope pair (in this build, not in this build) sits on page one, above the decisions, because the first question of the reader is what they will and will not get.
- 2026-12-15: a failure section on page three, because a plan that only shows the working path hides the part a reviewer asks about first.
- 2026-12-15: the brief is rendered again after the person's answer, with the state approved and the decisions marked decided, so the file on disk is the plan that was agreed and not the first proposal.
- 2026-12-15: the person's steps are drawn in the warning tint (`warning-soft` with a `warning` stroke) in both figures, the same tint as the decisions box, so everything that waits on the reader has one color.
- 2026-12-15: page gaps are 10pt and list rows 3pt, tighter than the PR brief, because the dense render spilled each page by one to three lines at the PR brief's spacing.
- 2026-12-15: the mono face is only for code identifiers (file paths, table and job names, commands), never for labels or numbers.
