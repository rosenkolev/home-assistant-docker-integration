# The panel follows one design agreement

Dialogs and app cards use only the text styles, spaces and colors of the
[design agreement](../DESIGN.md), through shared components. Each dialog was styled on its
own before, which left 10 text sizes and 61 spacing rules, and every fix to one dialog made
it look unlike the others. The panel tests measure the dialogs and fail when one leaves the
agreement.

## Considered Options

- **Home Assistant's own dialog and form elements**: they would look exactly like Home
  Assistant, but its frontend loads them only when it needs them itself.
- **The text sizes of the theme**: the panel would follow a user's larger text, but the
  spaces fit together only when the height of a line is known. Colors do come from the theme.

## Consequences

- A missing size or space is added to the agreement first, then used.
- The app launcher card is left out: it stands between other cards of a dashboard and should
  look like them.
- The app dialogs and the header of the app cards follow the agreement. The rest of the panel
  (store cards, number tiles, the update, remove, clean-up and log dialogs) does not yet.
