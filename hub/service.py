"""Async request orchestration with one bounded FIFO queue per terminal."""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout


LOG = logging.getLogger("james.hub")


@dataclass(slots=True)
class Job:
    request_id: str
    terminal: dict[str, Any]
    text: str
    gpu_role: str
    future: asyncio.Future[dict[str, Any]]


class HubService:
    def __init__(self, config: dict[str, Any], client: ClientSession):
        self.config = config
        self.client = client
        self.terminals = config["hub"]["terminals"]
        self.gpus = {gpu["role"]: gpu for gpu in config["gpus"]}
        self.queue_size = int(config["hub"].get("queue_size_per_device", 8))
        if self.queue_size < 1:
            raise ValueError("hub.queue_size_per_device must be positive")
        self.timeout = ClientTimeout(total=float(config["hub"].get("gpu_timeout_seconds", 120)))
        self.queues: dict[str, asyncio.Queue[Job | None]] = {
            terminal["device_id"]: asyncio.Queue(maxsize=self.queue_size)
            for terminal in self.terminals
        }
        self.workers: list[asyncio.Task[None]] = []

    async def start(self) -> None:
        self.workers = [
            asyncio.create_task(self._worker(terminal), name=f"hub-worker-{terminal['device_id']}")
            for terminal in self.terminals
        ]

    async def close(self) -> None:
        for queue in self.queues.values():
            await queue.put(None)
        if self.workers:
            await asyncio.gather(*self.workers, return_exceptions=True)
        self.workers.clear()

    async def submit(self, terminal: dict[str, Any], text: str, gpu_role: str) -> dict[str, Any]:
        queue = self.queues[terminal["device_id"]]
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        job = Job(str(uuid.uuid4()), terminal, text, gpu_role, future)
        queue.put_nowait(job)
        # A disconnected client must not cancel work already accepted by the Hub.
        return await asyncio.shield(future)

    async def _worker(self, terminal: dict[str, Any]) -> None:
        queue = self.queues[terminal["device_id"]]
        while True:
            job = await queue.get()
            try:
                if job is None:
                    return
                try:
                    result = await self._route(job)
                except Exception as exc:  # Keep a single failed request from killing the device worker.
                    LOG.exception("Request %s failed for device %s", job.request_id, terminal["device_id"])
                    if not job.future.done():
                        job.future.set_exception(exc)
                else:
                    if not job.future.done():
                        job.future.set_result(result)
            finally:
                queue.task_done()

    async def _route(self, job: Job) -> dict[str, Any]:
        gpu = self.gpus.get(job.gpu_role)
        if gpu is None:
            raise LookupError(f"No configured GPU endpoint for role {job.gpu_role!r}")
        url = f"{gpu['base_url']}/completion"
        payload = {
            "prompt": job.text,
            "n_predict": int(gpu.get("n_predict", 256)),
            "stream": False,
        }
        try:
            async with self.client.post(url, json=payload, timeout=self.timeout) as response:
                if response.status >= 400:
                    body = (await response.text())[:500]
                    raise RuntimeError(f"GPU endpoint returned HTTP {response.status}: {body}")
                result = await response.json(content_type=None)
        except (ClientError, asyncio.TimeoutError) as exc:
            LOG.warning("GPU role %s unavailable for request %s: %s", job.gpu_role, job.request_id, exc)
            raise RuntimeError(f"GPU endpoint for role {job.gpu_role!r} is unavailable") from exc

        if not isinstance(result, dict):
            raise RuntimeError("GPU endpoint returned an invalid response")
        answer = result.get("content")
        if not isinstance(answer, str):
            # Accept OpenAI-compatible response bodies if the local backend is configured that way.
            choices = result.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                answer = choices[0].get("text")
                if not isinstance(answer, str):
                    message = choices[0].get("message")
                    answer = message.get("content") if isinstance(message, dict) else None
        if not isinstance(answer, str):
            raise RuntimeError("GPU endpoint response did not contain generated text")
        return {
            "request_id": job.request_id,
            "device_id": job.terminal["device_id"],
            "output_profile": job.terminal.get("output_profile"),
            "gpu_role": job.gpu_role,
            "text": answer,
        }
