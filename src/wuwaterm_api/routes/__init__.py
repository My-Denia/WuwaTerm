"""Routes, one module per cluster of endpoints the app factory mounts.

A cluster is a set of endpoints that share a scope, a rate-limit window and a
kind of work, so a reader can go from the tag a response publishes to the code
that wrote it:

* :mod:`wuwaterm_api.routes.system` — the process surface: liveness, readiness,
  the credential probe and the operator-gated scrape endpoint;
* :mod:`wuwaterm_api.routes.dictionary` — meta-scoped reads over the dictionary
  and the companion knowledge base;
* :mod:`wuwaterm_api.routes.translate` — the model-backed translation endpoint
  for short text;
* :mod:`wuwaterm_api.routes.documents` — the streamed, resumable endpoint for
  whole documents;
* :mod:`wuwaterm_api.routes.review` — every endpoint that judges a
  source/target pair.

A handler reaches the layers it needs through :mod:`wuwaterm_api.dependencies`
and :mod:`wuwaterm_api.request_record`; nothing here imports
``wuwaterm_api.app``, which is what keeps the routers mountable in either order.
"""
