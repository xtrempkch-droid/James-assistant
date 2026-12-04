"""HTTP API entry point. Run with ``python -m hub.main``."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

from aiohttp import ClientSession, ClientTimeout, web

from .config import ConfigurationError, identify_terminal, load_config
from .service import HubService

LOG = logging.getLogger("james.hub")
MAX_PROMPT_CHARS = 16_000


@web.middleware
async def authenticate(request: web.Request, handler):
    config = request.app["config"]
    key = request.headers.get("X-API-Key")
    terminal = identify_terminal(key, config["hub"]["terminals"])
    if terminal is None:
        raise web.HTTPUnauthorized(text="Missing or invalid X-API-Key")
    request["terminal"] = terminal
    return await handler(request)


async def health(request: web.Request) -> web.Response:
    service: HubService = request.app["service"]
    return web.json_response({"status": "ok", "device_workers": len(service.workers)})


async def interact(request: web.Request) -> web.Response:
    try:
        body: Any = await request.json()
    except (ValueError, web.HTTPBadRequest) as exc:
        raise web.HTTPBadRequest(text="Request body must be valid JSON") from exc
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="JSON body must be an object")
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        raise web.HTTPBadRequest(text="'text' must be a non-empty string")
    if len(text) > MAX_PROMPT_CHARS:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_PROMPT_CHARS, actual_size=len(text))

    service: HubService = request.app["service"]
    terminal = request["terminal"]
    gpu_role = body.get("gpu_role", request.app["default_gpu_role"])
    if not isinstance(gpu_role, str) or gpu_role not in service.gpus:
        raise web.HTTPBadRequest(text="'gpu_role' must name a configured local GPU role")
    queue = service.queues[terminal["device_id"]]
    try:
        result = await service.submit(terminal, text.strip(), gpu_role)
    except asyncio.QueueFull as exc:
        raise web.HTTPTooManyRequests(text="This device's request queue is full") from exc
    except LookupError as exc:
        raise web.HTTPServiceUnavailable(text=str(exc)) from exc
    except RuntimeError as exc:
        raise web.HTTPBadGateway(text=str(exc)) from exc
    return web.json_response(result)


async def create_app(config: dict[str, Any]) -> web.Application:
    app = web.Application(
        middlewares=[authenticate],
        client_max_size=MAX_PROMPT_CHARS + 1024,
    )
    app["config"] = config
    roles = [gpu["role"] for gpu in config["gpus"]]
    app["default_gpu_role"] = config["hub"].get("default_gpu_role", "llm_main" if "llm_main" in roles else roles[0])
    if app["default_gpu_role"] not in roles:
        raise ConfigurationError("hub.default_gpu_role must match a configured GPU role")

    async def start(app: web.Application) -> None:
        client = ClientSession(timeout=ClientTimeout(total=120))
        service = HubService(config, client)
        app["client"] = client
        app["service"] = service
        await service.start()

    async def stop(app: web.Application) -> None:
        service: HubService | None = app.get("service")
        if service:
            await service.close()
        client: ClientSession | None = app.get("client")
        if client:
            await client.close()

    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    app.router.add_get("/healthz", health)
    app.router.add_post("/v1/interact", interact)
    return app


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config_path = Path(os.environ.get("JAMES_CONFIG", "config/assistant.yaml"))
    try:
        config = load_config(config_path)
        app = asyncio.run(create_app(config))
    except ConfigurationError as exc:
        raise SystemExit(f"Invalid James Assistant configuration: {exc}") from exc

    web.run_app(app, host=config["hub"].get("host", "127.0.0.1"), port=int(config["hub"].get("port", 8000)))


if __name__ == "__main__":
    main()
