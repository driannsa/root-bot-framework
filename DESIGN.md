# Design contract — RootBot docs

One system for every page of the documentation site. Do not invent one-off
values; extend this file instead.

## Direction

The product is a headless terminal bot whose only interface is an ASCII
TUI dashboard in chat. The docs borrow that world: graphite ink neutrals,
one amber accent (a VU meter / on-air lamp — the audio the bot plays),
mono display type. Chrome stays quiet; the terminal card is the one rich
moment.

## Color

| Token | Light | Dark | Role |
| --- | --- | --- | --- |
| `--c-bg` | `#fbfbfa` | `#0f1114` | page background |
| `--c-bg-light` | `#f4f4f1` | `#16191e` | raised surface |
| `--c-text` | `#1d2129` | `#e8eaed` | primary text |
| `--c-text-light` | `#4a5058` | `#b6bcc4` | secondary text |
| `--c-border` | `#e0e0dc` | `#262b33` | hairlines |
| `--c-brand` | `#b45309` | `#f5b544` | the one accent (AA on its background) |
| `--code-bg-color` | `#f1f0eb` | `#171a1f` | code surface |

No gradients, no glows, no colored shadows. Depth is surface steps and
hairlines.

## Type

- Body: IBM Plex Sans, 400/500, hierarchy from size and color.
- Display and code: JetBrains Mono 400/600 — wordmark, hero title,
  feature titles, all code.
- Sentence case everywhere. No uppercase tracked labels.

## Signature

The terminal card (`.term-card` in `docs/.vuepress/styles/index.scss`):
always dark, amber status dot, the bot's real dashboard format inside.
It appears on the home page and nowhere else.
