# MOMOKA website (`webpage` branch)

Official site: **https://coffin299.github.io/ProjectMOMOKA/**

GitHub Pages is a project site, so the public base path is `/ProjectMOMOKA/`. There is no custom domain (`CNAME` is not used).

## URL structure

Docs use clean paths (no `.html` in the browser):

| Path | File |
|---|---|
| `/ProjectMOMOKA/` | `index.html` |
| `/ProjectMOMOKA/overview/` | `overview/index.html` |
| `/ProjectMOMOKA/faq/` | `faq/index.html` |
| `/ProjectMOMOKA/troubleshooting/` | `troubleshooting/index.html` |
| `/ProjectMOMOKA/commands/` | `commands/index.html` |
| `/ProjectMOMOKA/terms/` | `terms/index.html` |
| `/ProjectMOMOKA/privacy/` | `privacy/index.html` |

Legacy `*.html` files at the repo root are thin redirects to the clean paths. Shared assets stay at `/ProjectMOMOKA/style.css`, `/ProjectMOMOKA/script.js`, `/ProjectMOMOKA/mermaid-docs.js`, `/ProjectMOMOKA/assets/...`.

`/ProjectMOMOKA/overview/` is the feature overview: architecture and per-feature Mermaid diagrams (bot host only; excludes this website and the dashboard), with zoom/pan controls. Diagrams load Mermaid from the jsDelivr CDN via `mermaid-docs.js`. Code-oriented docs: [DeepWiki](https://deepwiki.com/coffin299/ProjectMOMOKA).

Do not commit local filesystem paths (`C:\...`, `file://...`). Use site-relative (`/ProjectMOMOKA/faq/`) or public URLs (`https://coffin299.github.io/ProjectMOMOKA/...`) only.

## Updating the site

Use a separate worktree to avoid repeatedly switching branches:

```bash
git switch master
git worktree add ../ProjectMOMOKA-webpage webpage
```

Then update the website separately:

```bash
cd ../ProjectMOMOKA-webpage

# Edit HTML, CSS, JavaScript, etc.

git add .
git commit -m "Update website"
git push origin webpage
```
