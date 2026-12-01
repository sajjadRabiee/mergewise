# mergewise website

The project website: one static page (`index.html`, `style.css`, `site.js`) plus its images. No build step, no
dependencies, no external fonts or scripts; every link to a local file is relative, so the page works from any path.

## Preview

```sh
python3 -m http.server 8811 --directory site    # then open http://127.0.0.1:8811/
```

## Publishing

`.github/workflows/pages.yml` deploys `site/` to GitHub Pages on every push to `main` that changes `site/**` (and on
demand from the Actions tab). It is skipped while the repository is private.

Once the repository is public, enable Pages once: **Settings > Pages > Build and deployment > Source: GitHub
Actions**. The next push that touches `site/` publishes it at `https://<owner>.github.io/mergewise/`.

## Content rules

- Screenshots come from the dashboard and Herdr mod repositories (`docs/screenshots`), converted to WebP. They show
  example data only (acme, alice, bob); keep it that way.
- Colors and type follow the dashboard's tokens (`mergewise-dashboard/docs/mockups/dashboard.html`), with system
  fonts. The highlighter yellow marks only what is happening now.
- Facts on the page (commands, token scopes, the security model) come from the core README, `SECURITY.md` and
  `docs/architecture.md`; update the page when those change.
