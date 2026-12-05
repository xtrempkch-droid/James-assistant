"""HTTP entry point for text and PCM Hub interactions."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

from aiohttp import ClientSession, ClientTimeout, web

from .config import ConfigurationError, identify_terminal, load_config
from .service import HubService, MAX_PCM_BYTES, PCM_CONTENT_TYPE

MAX_PROMPT_CHARS = 16_000


@web.middleware
async def authenticate(request: web.Request, handler):
    terminal = identify_terminal(request.headers.get("X-API-Key"), request.app["config"]["hub"]["terminals"])
    if terminal is None:
        raise web.HTTPUnauthorized(text="Missing or invalid X-API-Key")
    request["terminal"] = terminal
    return await handler(request)


async def health(request: web.Request) -> web.Response:
    service: HubService = request.app["service"]
    await service.refresh_gpu_status()
    available = {role: status for role, status in service.gpu_status.items()}
    return web.json_response({"status": "degraded" if not all(available.values()) else "ok", "gpus": available, "device_workers": len(service.workers)}, status=200)


async def interact(request: web.Request) -> web.Response:
    try:
        body: Any = await request.json()
    except Exception as exc:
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
    if gpu_role not in service.gpus:
        raise web.HTTPBadBadRequest if False else web.HTTPBadRequest(text="Unknown gpu_role")
    try:
        result = await service.submit_text(terminal, text.strip(), gpu_role)
    except asyncio.QueueFull:
        raise web.HTTPTooManyRequests(text="This device queue is full")
    except RuntimeError as exc:
        raise web.HTTPBadGateway(text=str(exc))
    return web.json_response(result)


async def pcm_interact(request: web.Request) -> web.StreamResponse:
    content_type = request.headers.get("Content-Type", "")
    if not content_type.startswith(PCM_CONTENT_TYPE):
        raise web.HTTPUnsupportedMediaType(text="Content-Type must be audio/pcm")
    pcm = await request.read()
    if not pcm:
        raise web.HTTPBadRequest(text="PCM body is empty")
    if len(pcm) > MAX_PCM_BYTES:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_PCM_BYTES, actual_size=len(pcm))
    service: HubService = request.app["service"]
    terminal = request["terminal"]
    try:
        wav, sample_rate = await service.submit_pcm(terminal, pcm, "llm_main")
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc))
    except RuntimeError as exc:
        raise web.HTTPBadGateway(text=str(exc))
    return web.Response(body=wav, content_type="audio/wav", headers={"X-Audio-Sample-Rate": sample_rate})


async def create_app(config: dict[str, Any]) -> web.Application:
    app = web.Application(middlewares=[authenticate], client_max_size=MAX_PCM_BYTES + 1024)
    app["config"] = config
    roles = [gpu["role"] for gpu in config["gpus"]]
    app["default_gpu_role"] = config["hub"].get("default_gpu_role", "llm_main")
    if app["default_gpu_role"] not in roles:
        raise ConfigurationError("hub.default_gpu_role must match a configured role")

    async def start(application: web.Application) -> None:
        client = ClientSession(timeout=ClientTimeout(total=120))
        service = HubService(config, client)
        application["client"] = client
        application["service"] = service
        await service.start()

    async def stop(application: web.Application) -> None:
        service: HubService | None = application.get("service")
        if service:
            await service.close()
        client: ClientSession | None = application.get("client")
        if client:
            await client.close()

    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    app.router.add_get("/healthz", health)
    app.router.add_post("/v1/interact", interact)
    app.router.add_post("/v1/audio/interact", pcm_interact)
    return app


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config_path = Path(os.environ.get("JAMES_CONFIG", "config/assistant.yaml"))
    try:
        config = load_config(config_path)
        app = asyncio.run(create_app(config))
    except ConfigurationError as exc:
        raise SystemExit(f"Invalid James Assistant configuration: {exc}") from exc
    web.run_app(app, host=config["hub"].get("host", "127.0.0.1"), port=int(config["hub"].get("port", 8000)))


if __name__ == "__main__":
    main()
