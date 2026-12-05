"""Async orchestration with per-device queues and text/PCM endpoints."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from .config import ConfigurationError, identify_terminal, load_config, probe_gpu

LOG = logging.getLogger("james.hub")
MAX_PROMPT_CHARS = 16_000
MAX_PCM_BYTES = 320_000
PCM_CONTENT_TYPE = "audio/pcm"


@dataclass(slots=True)
class Job:
    request_id: str
    terminal: dict[str, Any]
    payload: dict[str, Any]
    gpu_role: str
    future: asyncio.Future[dict[str, Any] | web.StreamResponse]


class HubService:
    def __init__(self, config: dict[str, Any], client: ClientSession):
        self.config = config
        self.client = client
        self.terminals = config["hub"]["terminals"]
        self.gpus = {gpu["role"]: gpu for gpu in config["gpus"]}
        self.queue_size = int(config["hub"].get("queue_size_per_device", 8))
        self.timeout = ClientTimeout(total=float(config["hub"].get("gpu_timeout_seconds", 120)))
        self.queues: dict[str, asyncio.Queue[Job | None]] = {
            terminal["device_id"]: asyncio.Queue(maxsize=self.queue_size) for terminal in self.terminals
        }
        self.workers: list[asyncio.Task[None]] = []
        self.gpu_status: dict[str, bool] = {role: False for role in self.gpus}
        self.tmp_dir = Path(config["assistant"]["audio_tmp_dir"])

    async def refresh_gpu_status(self) -> None:
        for role, gpu in self.gpus.items():
            self.gpu_status[role] = await probe_gpu(self.client, gpu)

    async def start(self) -> None:
        await self.refresh_gpu_status()
        self.workers = [
            asyncio.create_task(self._worker(terminal), name=f"hub-worker-{terminal['device_id']}")
            for terminal in self.terminals
        ]

    async def close(self) -> None:
        for queue in self.queues.values():
            await queue.put(None)
        if self.workers:
            await asyncio.gather(*self.workers, return_exceptions=True)

    def require_tmpfs(self) -> Path:
        if not self.tmp_dir.is_dir():
            raise RuntimeError(f"Temporary audio directory missing: {self.tmp_dir}")
        mount = ""
        try:
            for line in Path("/proc/self/mountinfo").read_text().splitlines():
                left, sep, right = line.partition(" - ")
                if not sep:
                    continue
                fields = left.split()
                mountpoint = Path(fields[4].replace("\\040", " "))
                try:
                    self.tmp_dir.resolve().relative_to(mountpoint)
                except ValueError:
                    continue
                fstype = right.split()[0]
                if len(str(mountpoint)) >= len(mount):
                    mount = str(mountpoint)
                    fs_type = fstype
            if mount == "" or fs_type != "tmpfs":
                raise RuntimeError("Refusing audio I/O outside tmpfs")
        except OSError as exc:
            raise RuntimeError("Cannot verify tmpfs audio directory") from exc
        return self.tmp_dir

    async def submit(self, terminal: dict[str, Any], payload: dict[str, Any], gpu_role: str) -> dict[str, Any]:
        queue = self.queues[terminal["device_id"]]
        try:
            queue.put_nowait(Job(str(uuid.uuid4()), terminal, payload, gpu_role, asyncio.get_running_loop().create_future()))
        except asyncio.QueueFull:
            raise
        job = await queue.get_nowait() if False else None
        # NOTE: implementation uses submit_text/submit_pcm below; this branch is replaced by them.
        raise RuntimeError("Internal queue submission method not used")

    async def submit_text(self, terminal: dict[str, Any], text: str, gpu_role: str) -> dict[str, Any]:
        queue = self.queues[terminal["device_id"]]
        future = asyncio.get_running_loop().create_future()
        job = Job(str(uuid.uuid4()), terminal, {"text": text, "kind": "text"}, gpu_role, future)
        queue.put_nowait(job)
        return await asyncio.shield(future)

    async def submit_pcm(self, terminal: dict[str, Any], pcm: bytes, gpu_role: str) -> tuple[bytes, str]:
        if len(pcm) > MAX_PCM_BYTES:
            raise ValueError("PCM payload is too large")
        tmp = self.require_tmpfs()
        fd, input_path = tempfile.mkstemp(prefix="pcm-input-", suffix=".pcm", dir=tmp)
        os.close(fd)
        path = Path(input_path)
        try:
            await asyncio.to_thread(path.write_bytes, pcm)
            queue = self.queues[terminal["device_id"]]
            future = asyncio.get_running_loop().create_future()
            job = Job(str(uuid.uuid4()), terminal, {"pcm_path": str(path), "kind": "pcm"}, gpu_role, future)
            queue.put_nowait(job)
            result = await asyncio.shield(future)
            response_path = result["audio_path"]
            output = await asyncio.to_thread(Path(response_path).read_bytes)
            return output, result["sample_rate"]
        finally:
            path.unlink(missing_ok=True)
            if "response_path" in locals():
                try:
                    Path(result["response_path"]).unlink(missing_ok=True)
                except Exception:
                    pass

    async def _worker(self, terminal: dict[str, Any]) -> None:
        queue = self.queues[terminal["device_id"]]
        while True:
            job = await queue.get()
            try:
                if job is None:
                    return
                try:
                    result = await self._route(job)
                    if not job.future.done():
                        job.future.set_result(result)
                except Exception as exc:
                    LOG.exception("Request %s failed for %s", job.request_id, terminal["device_id"])
                    if not job.future.done():
                        job.future.set_exception(exc)
            finally:
                queue.task_done()

    async def _route(self, job: Job) -> dict[str, Any]:
        gpu = self.gpus.get(job.gpu_role)
        if gpu is None:
            raise LookupError(f"No configured GPU role {job.gpu_role!r}")
        if not await probe_gpu(self.client, gpu):
            raise RuntimeError(f"GPU role {job.gpu_role!r} is unavailable")

        if job.payload["kind"] == "text":
            async with self.client.post(f"{gpu['base_url']}/completion", json={"prompt": job.payload["text"], "n_predict": int(gpu.get("n_predict", 256)), "stream": False}, timeout=self.timeout) as response:
                if response.status >= 400:
                    raise RuntimeError(f"GPU endpoint returned HTTP {response.status}")
                data = await response.json(content_type=None)
            answer = data.get("content")
            if not isinstance(answer, str):
                choices = data.get("choices")
                if isinstance(choices, list) and choices:
                    choice = choices[0]
                    answer = choice.get("text") if isinstance(choice, dict) else None
                    if not isinstance(answer, str) and isinstance(choice, dict) and isinstance(choice.get("message"), dict):
                        answer = choice["message"].get("content")
            if not isinstance(answer, str):
                raise RuntimeError("GPU returned no text")
            return {"request_id": job.request_id, "device_id": job.terminal["device_id"], "output_profile": job.terminal.get("output_profile"), "gpu_role": job.gpu_role, "text": answer}

        pcm_path = Path(job.payload["pcm_path"])
        pcm_bytes = await asyncio.to_thread(pcm_path.read_bytes)
        # PCM STT/LLM adapters are separate local services: this version routes
        # PCM to configured STT endpoint if present, then text to llm_main and TTS.
        stt = self.gpus.get("stt")
        if stt is None:
            raise RuntimeError("No local STT role is configured")
        async with self.client.post(f"{stt['base_url']}/transcribe", data=pcm_bytes, headers={"Content-Type": PCM_CONTENT_TYPE}, timeout=self.timeout) as response:
            if response.status >= 400:
                raise RuntimeError(f"STT endpoint returned HTTP {response.status}")
            transcription = await response.json(content_type=None)
        text = transcription.get("text")
        if not isinstance(text, str):
            raise RuntimeError("STT endpoint returned no text")
        llm = self.gpus.get("llm_main")
        async with self.client.post(f"{llm['base_url']}/completion", json={"prompt": text, "n_predict": int(llm.get("n_predict", 256)), "stream": False}, timeout=self.timeout) as response:
            if response.status >= 400:
                raise RuntimeError(f"LLM endpoint returned HTTP {response.status}")
            inferred = await response.json(content_type=None)
        answer = inferred.get("content")
        if not isinstance(answer, str):
            raise RuntimeError("LLM endpoint returned no text")

        tts_url = self.config.get("audio", {}).get("tts", {}).get("url", "http://127.0.0.1:8090/synthesize")
        async with self.client.post(tts_url, json={"text": answer}, timeout=self.timeout) as response:
            if response.status >= 400:
                raise RuntimeError(f"TTS endpoint returned HTTP {response.status}")
            wav = await response.read()
            sample_rate = response.headers.get("X-Audio-Sample-Rate", "24000")
        tmp = self.require_tmpfs()
        fd, response_path = tempfile.mkstemp(prefix="pcm-response-", suffix=".wav", dir=tmp)
        os.close(fd)
        await asyncio.to_thread(Path(response_path).write_bytes, wav)
        return {"request_id": job.request_id, "device_id": job.terminal["device_id"], "audio_path": response_path, "sample_rate": sample_rate}
