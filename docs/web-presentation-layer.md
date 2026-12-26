# The owner-private web presentation layer (Retired from WuwaTerm Core)

The legacy in-process Python Web UI (`src/wuwaterm_api/web/`, mounted at `/wuwaterm-web` via `WUWATERM_API_WEB_ENABLED`) has been **retired from WuwaTerm Core** after release [v0.16.0](https://github.com/My-Denia/WuwaTerm/releases/tag/v0.16.0).

All active Web UI development now lives in this repository's Web workspace:

- Source: [`web/`](../web), with Web CI running from the root workflows; from `0.18.0` onward releases are published under this repository's `web-v*` line, while [My-Denia/WuwaTerm-Web](https://github.com/My-Denia/WuwaTerm-Web) keeps earlier history and emergency releases
- Deployment from Core: `./deploy/setup.sh --with-web --web-origin https://...` (see [Self-Hosting](self-hosting.md) and [Products](products.md))
- Upgrade guard: `WUWATERM_API_WEB_ENABLED` unset/empty/falsy starts cleanly; any truthy or unrecognised value fails closed on `wuwaterm-api serve` (`ApiConfigError`).
