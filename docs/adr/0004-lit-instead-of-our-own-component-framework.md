# The panel stays on Lit, not on a component framework of our own

We rewrote the whole panel on a small framework of our own to see if it would be simpler:
web components with HTML templates as strings, `*if`, `*for`, two-way binding, and signals
that update only the bindings whose value changed. It worked and looked the same, but it was
slower than Lit, used more memory and saved almost no code. The panel stays on Lit, as in
[ADR 0002](0002-lit-panel-without-a-build-step.md).

## Findings

Both panels had the same made-up data and showed the same text after every step. Times are
the median work of the browser's main thread, in Chrome 159 (December 2026).

| | Lit, 20 apps | Own, 20 apps | Lit, 100 apps, CPU 4x slower | Own, 100 apps, CPU 4x slower |
|---|---|---|---|---|
| Show all apps | 7.6 ms | 11.1 ms | 294 ms | 361 ms |
| Refresh, one CPU value changed | 2.7 ms | 4.0 ms | 32 ms | 136 ms |
| Search, one letter | 2.9 ms | 3.0 ms | 66 ms | 49 ms |
| Type 20 letters in a dialog | 20.0 ms | 19.5 ms | 119 ms | 116 ms |
| Memory | 2.5 MB | 5.5 MB | 4.9 MB | 16.3 MB |

- **Updating only what changed did not pay off.** Each refresh brings new objects for all
  apps, so every binding of every card ran again. Lit's templates did the same work for
  less, and both changed only one text in the page. Each binding also needs memory of its own.
- **Tuning did not change the result.** With a faster update queue, and with the objects of
  unchanged apps kept in both panels, one changed CPU value took 48 ms against 26 ms for Lit
  (100 apps, CPU 4x slower).
- **The size is the same**: about 169 KB each, library included. Our framework was not minified.
- **The templates were easier to read**, above all lists, conditions and two-way binding.
  But an editor does not check code in strings, and shared template parts became strings
  inside strings.

## Considered Options

- **Our own framework**: better templates, but slower, and ours to maintain. It also runs
  template code with `new Function`, which a strict content security policy blocks.
- **Only the browser's own features**: web components have no data binding. The proposals for
  it (DOM Parts, Template Instantiation, Signals) are not in browsers yet.

## Consequences

- What made the rewrite shorter also works with Lit, and the panel has it now: the `dialog()`
  helper, plain initial values for properties, and shared actions for the buttons.
- The time at normal CPU speed is a few milliseconds in both, so speed alone is no reason to
  change again. Look at this again when browsers have data binding of their own.
- Not measured: Safari, Firefox and a real Home Assistant.
