---
title: Design agreement
---

# Design agreement

The text styles, spaces and colors of the Docker Apps panel. The app dialogs and the header of the app cards use these and nothing else; the rest of the panel follows later. Why: see [ADR 0003](adr/0003-one-design-agreement-for-the-panel.md).

Something missing? Add it here first, then to `TEXT` or `SPACE` in `docker-apps-panel.js`, then use it. The panel tests named "Design" measure the dialogs and fail when one leaves the agreement.

## Text

| Style | Size / line height | Weight | Use |
| - | - | - | - |
| App title | 20 / 26 px | medium | App name in About and Install, title of a dialog |
| Title | 16 / 22 px | medium | App name on the app card and in the other dialogs |
| Heading | 14 / 20 px | medium | Tips, Services, Requirements, General |
| Text | 14 / 20 px | normal | Descriptions, names in lists, field labels, buttons |
| Subtitle | 13 / 18 px | normal, gray | Below a title or name: tagline, version, image |
| Label | 12 / 16 px | normal | installed, always on, from app; code |

## Space

| Space | Use |
| - | - |
| 0 px | A title and its subtitle: the lines touch, on the app card and in dialogs |
| 4 px | A heading and what is below it; lines in a note; a label and its field |
| 8 px | Between blocks; above and below a row; between buttons; above and below the text in a field or button; the sides of a label |
| 12 px | Inside a block; between an icon and its text; between fields; the sides of a field |
| 16 px | The sides of a dialog and of a button; between the large app icon and the app title |

## Color

Colors are Home Assistant's theme variables, so they follow the user's theme.

| Color | Meaning |
| - | - |
| Text color | Names, values, descriptions |
| Gray | Subtitles, section headings, things that can't be changed, names of image variants |
| Blue | Links, buttons, headings of notes |
| Blue panel | Information |
| Orange panel | It works, but look at it |
| Red panel | It stops you: something is missing |
| Green label | All good |
| Gray label | Off, optional, and code |

## Parts

* **Block:** an icon, a heading, and the content below it, in line with the heading. A **note** is a block with a color; a **section** is a block without one.
* **Row:** a name, a subtitle, and one control or label on the right. Rows of a list have a thin line between them. Services, folders, variants and switches are rows.
* **Field:** the description, the name of the variable on the right, and the input below.
* **App header:** the icon, the name and a subtitle. Large in About and Install, small in the other dialogs.

## Rules

* Below every heading the first line starts 4 px lower, whether it is text, a row, a field or a requirement.
* A row has one thing on the right, never two.
* Code style is for what a user could type: paths, ports, images, variables.
* Never show a state by color alone: add a word or an icon.
* **Save** works only while something is changed.
