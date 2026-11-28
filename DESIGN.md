# Design contract: RootBot docs

One system for every page of the documentation site. Do not invent one-off
values; extend this file instead.

## Direction

Notion style: a document on beige paper. The chrome recedes until only
the content is left. Interaction is low signal by design: hover shifts
the ground only, over 150ms, with no translation, no scale and no
shadow.

## Color

| Token | Value | Role |
| --- | --- | --- |
| `--color-ink` | `#37352f` | body, headings, icons |
| `--color-paper` | `#f7f6f3` | page canvas, the baseline every hover starts from |
| `--color-hover-grey` | `#efedea` | hover and selection ground, code surface |
| `--color-hairline` | `#e9e7e4` | every divider and border, always 1px |
| `--color-link-blue` | `#2eaadc` | links and clickable references, the one color that steps forward |
| `--color-marker-red` | `#eb5757` | deletion and errors only |
| white page | `#ffffff` | cards and raised surfaces |

The reference theme is light: both appearance modes resolve to this same
paper palette. No gradients, no glows, no colored shadows. Everything
but popovers stays flat.

## Type

One sans face: Inter, falling back to the system stack. Weights 400,
500, 600. Headings are semibold, never centred, with -0.01em tracking
on display sizes. Body copy runs 1.6 line height. JetBrains Mono
appears only inside code and the dashboard card, where the content
itself is monospaced.

## Shape and motion

Radius is 4px for cards, buttons, inputs and code blocks; pills are
the only exception. Hover and focus change background color only, over
150ms. Nothing lifts, scales or translates. Reduced-motion preferences
disable transitions entirely.

## The dashboard card

The one piece of product content on the home page: the bot's ASCII
dashboard, set on a white page surface with a hairline frame and ink
text, like a pasted code block. It is content, not decoration.
