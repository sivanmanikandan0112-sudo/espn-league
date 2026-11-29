# League HQ design system

League HQ is a phone-first site for one 12-team fantasy football league. People check it on game days for live scores and odds, and between games for history and trash talk. The design has one job: make the numbers easy to read at a glance, then get out of the way.

The site has one bold idea. Numbers read like a stadium scoreboard (Archivo, widened), set on a field-green masthead marked with yard lines. Everything else stays quiet and consistent.

All values live as CSS custom properties at the top of `site/style.css`. Use the tokens; don't hard-code colors.

## Color

| Token | Light | Dark | Use for |
|---|---|---|---|
| `--bg` | #f1f4f2 | #0b1310 | the page |
| `--surface` | #ffffff | #121d19 | cards, panels |
| `--surface-2` | #e8eeea | #1a2823 | inset rows, chips, hover |
| `--ink` | #0f1a16 | #e6efea | main text |
| `--ink-2` | #4a5852 | #93a59c | secondary text |
| `--ink-3` | #56645e | #879890 | secondary text inside a dimmed row |
| `--line` | #d5ddd8 | #23332d | dividers, card edges |
| `--head` | #0c2a20 | #07100d | masthead (field green) |
| `--accent` | #19a463 | #2bc47b | turf green: bars, fills, active marks |
| `--hot` | #e2522f | #f06a48 | live, losses, alerts |
| `--qb` `--rb` `--wr` `--te` | blue, green, orange, purple | brighter versions | position colors |

### Fills and text are different tokens

The bright accent and position colors are for **fills** (bars, dots, chips). As text on a light background they fall below 4.5:1, so text uses the `-text` version:

- Text in an accent color: `color: var(--accent-text)`, also `--hot-text`, `--qb-text`, `--rb-text`, `--wr-text`, `--te-text`, `--warn-text`. In dark mode these are the bright colors, which pass there.
- White text on a colored fill: `background: var(--accent-fill); color: var(--accent-ink)` (also `--hot-fill` with `--on-hot`). In dark mode the fill stays bright and the text turns dark.
- Labels inside position bars: `--on-qb`, `--on-rb`, `--on-wr`, `--on-te`.
- Injury and weather tags: `--warn-fill`, `--doubt-fill`, `--out-fill`, `--sus-fill`, with white text.
- On the masthead, `--accent-text` is set back to the bright green, because that background is dark.

### Dimmed rows

Bench players, finished games and losses are dimmed by switching the text tokens, never with `opacity` (opacity pulls text below 4.5:1):

```css
.thing.dim { --ink: var(--ink-2); --ink-2: var(--ink-3); color: var(--ink); }
```

`opacity` is fine for disabled controls and for decoration.

## Type

- Headings: h1 is 30px (27px on phones), h2 is 23px (21px), both widened slightly.
- **Archivo** (variable, width axis 62–125%) for headings and every scoreboard number: scores, ranks, headline stats and point changes. Numbers use `font-stretch: var(--stretch-score)` (118%); page titles use `--stretch-title` (112%).
- **Inter** for everything else. Body text is 15px (14px in the compact layout).
- **Minimum size 11px.** The only exceptions are the bottom-nav labels (10px, each beside its icon) and chart axis text inside the SVG.
- **Labels are sentence case**, 12px, weight 600, in `--ink-2`. No tracked all-caps. All-caps is kept for short status badges (FINAL, LIVE, OUT) and the league wordmark.
- Every number that can change uses `font-variant-numeric: tabular-nums`, so live updates don't shift the layout.
- Headings use `text-wrap: balance`; paragraphs use `text-wrap: pretty`.

## Shape and space

- Cards: `--radius` (14px), a 1px `--line` border and `--shadow`. Inner elements use 6–10px radii, so the inner radius plus the padding roughly equals the outer one.
- Spacing steps: 4, 6, 8, 10, 12, 14, 16, 22, 28px.

## Components

- **Player photos** (`pPhoto(p)` in app.js): ESPN headshots resized by ESPN's image server (~9 KB each), or the team logo for a defense. They appear in box scores, rosters, Big plays, the Watch guide, waiver targets, trades and the record book. They're 22–64px and round, with `alt=""` because the name always sits beside them, and a fixed size so nothing shifts while they load. A photo that fails to load turns into the player's initials. Use them where a row is about one player.
- **Points by week chart** (`weekChart(t)`, on My team → Schedule): one series of bars plus a dashed league-median line. Wins are solid and losses are outlined, with a W/L/T label under every bar, so the result never depends on color alone. Each bar is a link with an `aria-label`, and hover or keyboard focus shows a tooltip. The schedule list below it is the table version.
- **Score bug** (`scoreBug(o)` in app.js): every matchup card, this week's and upcoming ones. Both teams' logos face each other, the scores sit large underneath (40px, 34px on phones), a win-chance bar runs across the card, and each side's top three scorers appear as photos. A losing side is dimmed with the token swap, not opacity. The status chip is red only while the game is live.
- **Top performers** (`topPerformers(wk)`, Matchups → Weekly): the week's ten best starters as a row of photo cards you can scroll sideways. Tapping one opens that player's stat card, and your players are outlined in green.
- **Lists sit on the page.** Standings and the record book are ruled lists (a 2px ink rule on top, hairlines between rows) rather than a box per row. Keep boxes for things you tap as one unit: matchup cards, panels and tiles.
- **Status badges** (inj-tag, wg-close, win-tag) are short, uppercase and filled, with white or dark text that passes 4.5:1.

## Icons

One line-icon set for interface controls: `ic(name)` in app.js (play, lock, calculator, smile-plus, chat, check, x,
trophy), 24px grid, 1.75 stroke, round caps, drawn in `currentColor` and sized to the text (`.ic`). Icons are always
decorative (`aria-hidden`); the button's label or a visually hidden word says what it means. Badge emoji stay: they
are the badges' art, not controls.

## Interaction

- Tap targets are at least 40px. Where a control has to look smaller, a transparent `::after` with `inset: -9px` stretches its tap area.
- `:focus-visible` draws a 2px outline in `--accent-text` (in `--head-ink` on the masthead).
- Buttons and pills shrink to `scale(.97)` when pressed, and transitions list exact properties (never `transition: all`).
- Under `prefers-reduced-motion: reduce`, the press effect and transitions are turned off.
- Motion is only for answering a person's action or showing a live change: a score that changes counts up to its new number with a brief green highlight, and the win-chance bar slides (`tickScores()`). Nothing animates on page load.

## Checks

- `node check_site.mjs` runs axe-core on the main pages in light, dark and phone views. Serious issues show up as a warning on the GitHub Actions run.
- Before adding a color, check its contrast: 4.5:1 for text, 3:1 for icons, bars and chart marks, against `--surface`, `--bg` and `--surface-2` in both themes.
