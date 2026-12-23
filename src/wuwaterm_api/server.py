"""Server lifecycle shared by the local Core and the standalone API."""

import uvicorn

from wuwaterm.application import warm_model_tls

from .local import effective_llm_config


class CoreServer(uvicorn.Server):
    async def startup(self, sockets=None) -> None:
        # ASGI lifespan startup precedes the bind. Wait for the listener so
        # loading trust roots never delays readiness or competes with startup.
        await super().startup(sockets=sockets)
        if self.started:
            warm_model_tls(effective_llm_config(self.config.app))
