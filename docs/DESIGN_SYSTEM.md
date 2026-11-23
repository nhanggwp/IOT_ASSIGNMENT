# HomePilot Dashboard — Design System

> Source: the UI/UX reference supplied by the project owner
> ("Calm academic surface, playful accents"). These are the only
> colours and type styles the dashboard uses. Tokens live in
> `frontend/src/theme/tokens.css` and are mirrored into Tailwind.

## Palette

| Token     | Hex       | Role                                   |
|-----------|-----------|----------------------------------------|
| `mist`    | `#C9E1E6` | Screens / page background              |
| `surface` | `#EBF2F2` | Cards, panels, raised surfaces         |
| `ink`     | `#23232D` | Text, dark buttons                     |
| `cyan`    | `#09EFF8` | Actions (primary buttons, live state)  |
| `purple`  | `#4F18E9` | Selection, focus, active nav, eyebrows |
| `pink`    | `#E31665` | Likes / alerts / anomalies             |

Neutrals are derived from `ink` at reduced opacity rather than introducing
new greys, so the surface stays "calm academic".

## Typography

| Family                | Usage                                  |
|-----------------------|----------------------------------------|
| **Fraunces SemiBold** | Page titles, editorial headings, big numbers |
| **DM Sans**           | Body, buttons, chips, chat, labels, data |

Section eyebrows (e.g. `03 · UI/UX DESIGN`) are DM Sans, uppercase,
letter-spaced, in `purple`.

## Shape & spacing

- Pill buttons: **48–52 px** tall, fully rounded.
- Cards: **30 px** radius.
- Touch targets: **48 px** minimum.
- Button hierarchy: `cyan` filled (primary) → `ink` filled (secondary)
  → `purple` outline (tertiary / "Research" style).
