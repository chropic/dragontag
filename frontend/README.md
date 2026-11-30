# Frontend

dragontag uses server-rendered Jinja2 templates with HTMX and Alpine.js. The
interface is a compact music-library workspace; preserve the quiet terminal
identity without adding CRT effects or ornament.

## Visual contract

- **Palette:** OLED-black canvas `#000`, surface `#161616`, text `#eee`,
  secondary `#aaa`, accent `#C7F0C7`, warning `#F2C879`, and danger `#FFB4B4`.
  Verify contrast for text, field boundaries, and focus indicators.
- **Type:** use the vendored JetBrains Mono family with IBM Plex Mono fallback.
  Keep body and form controls comfortably readable; reserve compact text for
  metadata and labels that genuinely benefit from it.
- **Geometry:** square corners, quiet dividers, and the 4/8/12/16/24/32px
  spacing scale. Use at most one accent-filled primary action per section.
- **Hierarchy:** status uses words as well as color. Avoid scanlines, glow,
  blinking cursors, oversized ASCII art, and decorative meters. The running
  task bar is sticky; informational popups dismiss after ten seconds.
- **Navigation:** sticky 14rem sidebar from 64rem wide; below that, a labeled
  Menu disclosure in normal flow. Keep one main landmark, visible focus,
  current-page `aria-current`, and a footer link back to the top.
- **Responsive behavior:** split list/inspector layouts at 80rem; narrow detail
  views include a real Back link. Reflow at 320px and 400% zoom without page
  overflow or nested scroll traps.

Pages extend `dragontag/app/web/templates/base.html`; HTMX fragments use a
leading underscore. Keep native Enter, Space, and Escape behavior. Keep fonts and scripts vendored under
`dragontag/app/web/static`.

## Stylesheet build

After editing template classes or `frontend/app.input.css`, rebuild and commit
`dragontag/app/web/static/app.css`:

```bash
bash frontend/build_css.sh
```

The script uses Tailwind's standalone CLI; Node.js is not required.
Check desktop and narrow layouts in a real browser, including HTMX swaps,
plain forms, keyboard focus, contrast, and overflow. Report any checks you
could not run.
