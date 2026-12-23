# Public WuwaTerm Web

The public workbench source is in [`web/`](../web) in this repository, with Web
CI in [`web.yml`](../.github/workflows/web.yml) and the dependency audit in
[`web-dependency-audit.yml`](../.github/workflows/web-dependency-audit.yml).
Its browser, same-origin BFF, Node dependencies, tests and hosting build are
maintained here. [My-Denia/WuwaTerm-Web](https://github.com/My-Denia/WuwaTerm-Web)
keeps the released history, the 0.17.0-era links and emergency releases; 0.18.0
and later are released from this repository's `web-v*` line.

- [Product and operating guide](../web/docs/sites.md)
- [Web development and validation](../web/README.md#development-and-verification)
- [Cross-repository contracts, deployment receipts and rollback order](../web/docs/cross-repository-delivery.md)
- [Original source-blob mapping](../web/migration/source.json)

The existing public beta remains at <https://wuwaterm.denia-official.chatgpt.site>.
Repository extraction does not publish a new hosting version or change its resource binding.

This repository retains Python core/application logic, the versioned
HTTP API (`/v1`), dictionary builder, VPS deployment tools, and the Web
workbench source in `web/`. Other products live in their own repositories:
[WuwaTerm-Web](https://github.com/My-Denia/WuwaTerm-Web) keeps the released Web
history, 0.17.0-era links and emergency releases (0.18.0 and later are released
from this repository's `web-v*` line; the legacy in-process Python Web UI was
retired from Core after `v0.16.0`),
[WuwaTerm-Telegram](https://github.com/My-Denia/WuwaTerm-Telegram) is the
standalone Telegram Bot (the legacy inline bot was retired from Core after
`v0.16.0`), and
[WuwaTerm-Windows](https://github.com/My-Denia/WuwaTerm-Windows) is the desktop
product.
The public Web consumes the API; it does not duplicate authoritative translation logic.
One existing Linear WuwaTerm Project coordinates linked changes across the repositories.

The backend contract job checks the exact Web commit in `contracts/web-ref.txt`.
See [Contributing](../CONTRIBUTING.md#web-consumer-contract) for commands.
The BFF keeps an allowlist of the response fields it reads and drops the rest, so
an added response field needs no consumer update; a removed or retyped field, or a
new enum value, still does. Web releases up to 0.19.0 instead reject an added
field. API version, report schema, matcher identity and manuscript format are
separate compatibility boundaries.

Source and CI evidence are not production adoption. Deployment receipts must pair
Web source/build identity with actual API application/image identity and dictionary
hash/provenance. Dictionary source commit is not the API application commit.
Production deployment requires its own current revision/target authorization.
