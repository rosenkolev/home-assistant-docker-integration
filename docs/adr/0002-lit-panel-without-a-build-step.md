# The panel uses Lit, shipped as one file, without a build step

The Apps panel is made of Lit components, and Lit itself is a minified file in `www/`
next to them. The browser loads our source files as they are. We chose this because Lit
escapes values by itself and lets dialogs share components, while the panel still works
without internet access and needs no build.

## Considered Options

- **Plain web components that build HTML strings**: we did this, and dropped it. Every value
  had to be escaped by hand, and each dialog wrote its own rows and fields.
- **Lit from a CDN**: no panel on a host without internet access.
- **TypeScript with a bundler**: types and smaller files, but every change needs a build, and
  the built files have to be committed or made for each release.

## Consequences

- Lit is updated by hand: the first line of the file has its version and address.
- `PANEL_VERSION` has to be raised with every change to the panel files. Browsers keep the
  old files otherwise.
