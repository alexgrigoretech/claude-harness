---
# DESIGN.md for the PR brief. Tokens above the line are the only values template.html may use (the checker enforces the colors and pixel values; the rest is checked on the render); prose below the line is the intent the tokens cannot carry.
# Lint: python <harness>/tools/check_design.py --design claude/skills/pr-brief/DESIGN.md <brief html>.
name: "PR brief"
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
    other: "#d9d3c9"
    hatch: "#f1ede6"
  state:
    merged: "#5b3f8c"
    merged-soft: "#ece6f5"
  semantic:
    background: neutral.50
    surface: neutral.100
    figure: neutral.200
    text: neutral.900
    text-muted: neutral.700
    text-faint: neutral.500
    border: neutral.300
    declined: neutral.400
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

# PR brief design

A printed A4 document in three pages for the person who merges a pull request without reading the diff. Points are the unit in the template (the type scale above is the pixel equivalent of 7.5, 8, 10, 10.5, 16 and 22pt); the checker enforces only the colors and pixel values, so the spacing steps in points (2, 4, 6, 8, 12, 16 and 24) and the 8pt type floor are checked by reading the render. Text inside an SVG is sized in pixels: 11px is the smallest (8.25pt).

## The one bold element

The headline on page one: what the PR does for the reader, in the display face at 22pt bold, with the one sentence lede under it. Every number on the page is support for it and stays smaller (16pt in the number strip).

## What this product must never look like

- A dashboard: no stat cards in boxes, no tiles with icons, no gradient numbers.
- A status report: no tracked capital labels over every block, no meta strings joined with middle dots.
- A slide: no centered text, no one line per box, no decorative illustration.
- A diff viewer: no code hunks, no line numbers; the diff stays in the PR.

## References

- The first one page brief, approved on 2026-11-08: taken, the warm neutrals, the green accent, the serif body with sans headings, the highlighted big picture box; rejected, the single page that forced copy cuts.
- The GitHub pull request page header (any public PR, for example https://github.com/cli/cli/pulls): taken, the state pill colors (open green, merged violet) and the added and removed counts in green and red; rejected, the dense chrome and the file tree.

## Hierarchy

Three levels: the headline (display, 22pt, ink), section headings and the large numbers (display, 10.5 to 16pt semibold, ink), body and captions (serif 10pt ink, sans 8pt muted or faint). Section headings are in sentence case with no letter spacing. Groups are separated by 16pt; inside a group the steps are 4 to 8pt.

## Layout

A4 portrait, margins 13, 14, 12 and 14mm, one column of 182mm. Page one stacks the masthead, the number strip with its ratio bar, before and after as a pair, the big picture box and the two progress rings anchored to the bottom. Page two stacks a short masthead, what was achieved, the steps of how it was done, and constraints beside gaps as a pair; its free space stays at the bottom. Page three stacks a short masthead, the diagram panel that takes the free height, the lines per file with the kind donut beside them, review and tests as a pair, and what comes next. Exactly three pages; a fourth page is a defect.

## States

The template covers: state open, merged or draft; tests passing or failing (class `fail`); a review with fixed, declined, follow-up, open and unknown outcomes; an unreviewed PR (one open segment); one to eight file rows, folders or an "other files" row past that. Gaps carry one of four state pills: closed, known limit, not tested, follow-up. A dense render (twelve files, failing tests, unreviewed, open, a two line title, five steps, five gaps) must still be three pages.

## Copy voice

Plain words for a reader who did not write the code. Sentence case everywhere. Numbers carry their arithmetic. No em dashes or double dashes in the copy, no AI phrasing, no closing line that restates.

## Decisions

- 2026-11-29: a third page between the summary and the evidence explains in words what was achieved, how, the constraints and the gaps, and the diagram moves to the evidence page, where it fit at full density; the gaps list is where closed review findings and known limits live instead of becoming follow-up PRs.
- 2026-11-29: the number strip (added, removed, net, files, commits, tests) stays because the owner asked for the lines changed, plus and minus, on the brief; it has no boxes, no icons and smaller numbers than the headline, so it reads as a ledger line, not a stat row.
- 2026-11-29: the paper is pure white (`neutral.50`) because the brief is printed or read as a PDF page; tinting it would only grey the paper.
- 2026-11-29: the fonts load from Google Fonts at render time (the render tool waits for network idle). Offline, the stacks fall back to Segoe UI or the system sans, Georgia and Consolas, which keeps the layout but loses the display face.
- 2026-11-29: radius 4pt only on the before and after pair and the diagram panel, 2pt on bars and swatches, full on the state and owner pills; the number strip and the big picture box have none.
- 2026-11-29: the mono face is only for code identifiers (branch names, file paths, function names in the diagram), never for labels or numbers.
- 2026-11-29: text-faint darkened from #8a847c to #6f6962 so small captions reach 5:1 on white.
