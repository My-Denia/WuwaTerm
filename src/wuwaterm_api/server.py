"""Server lifecycle shared by the local Core and the standalone API."""

from typing import Any

import uvicorn

from wuwaterm.application import warm_model_tls


class CoreServer(uvicorn.Server):
    async def startup(self, sockets=None) -> None:
        # ASGI lifespan startup precedes the bind. Wait for the listener so
        # loading trust roots never delays readiness or competes with startup.
        await super().startup(sockets=sockets)
        if self.started:
            app: Any = self.config.app
            warm_model_tls((app.state.local_runtime or app.state).llm_config)
