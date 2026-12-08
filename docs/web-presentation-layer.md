# The owner-private web presentation layer (Retired from WuwaTerm Core)

The legacy in-process Python Web UI (`src/wuwaterm_api/web/`, mounted at `/wuwaterm-web` via `WUWATERM_API_WEB_ENABLED`) has been **retired from WuwaTerm Core** after release [v0.16.0](https://github.com/My-Denia/WuwaTerm/releases/tag/v0.16.0).

All active Web UI development and deployment now live in the standalone repository:

- Repository: [My-Denia/WuwaTerm-Web](https://github.com/My-Denia/WuwaTerm-Web)
- Deployment from Core: `./deploy/setup.sh --with-web --web-origin https://...` (see [Self-Hosting](self-hosting.md) and [Products](products.md))
- Upgrade guard: `WUWATERM_API_WEB_ENABLED` unset/empty/falsy starts cleanly; any truthy or unrecognised value fails closed on `wuwaterm-api serve` (`ApiConfigError`).
