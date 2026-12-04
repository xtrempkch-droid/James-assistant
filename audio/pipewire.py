"""Small PipeWire CLI integration; audio stays in memory or a verified tmpfs."""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from typing import AsyncIterator


class PipeWireError(RuntimeError):
    """PipeWire CLI or stream operation failed."""


def require_tmpfs(path: str | os.PathLike[str]) -> Path:
    """Resolve path and ensure its containing mount is actually tmpfs."""
    target = Path(path).resolve()
    if not target.is_dir():
        raise PipeWireError(f"Audio tmpfs directory does not exist: {target}")
    best_match: tuple[int, str] | None = None
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise PipeWireError("Cannot verify the audio mount type") from exc
    for line in lines:
        left, separator, right = line.partition(" - ")
        if not separator:
            continue
        fields = left.split()
        if len(fields) < 5:
            continue
        mountpoint = Path(fields[4].replace("\\040", " ").replace("\\134", "\\"))
        try:
            target.relative_to(mountpoint)
        except ValueError:
            continue
        fstype = right.split()[0] if right.split() else ""
        if best_match is None or len(str(mountpoint)) > best_match[0]:
            best_match = (len(str(mountpoint)), fstype)
    if best_match is None or best_match[1] != "tmpfs":
        raise PipeWireError(f"Refusing audio I/O outside tmpfs: {target}")
    return target


def pipewire_env() -> dict[str, str]:
    env = os.environ.copy()
    if not env.get("XDG_RUNTIME_DIR"):
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    if not Path(env["XDG_RUNTIME_DIR"]).is_dir():
        raise PipeWireError("XDG_RUNTIME_DIR is unavailable; run the audio daemon in the PipeWire user session")
    return env


async def capture_pcm(
    *, rate: int = 16000, channels: int = 1, chunk_bytes: int = 4096
) -> AsyncIterator[bytes]:
    """Yield signed 16-bit little-endian PCM from pw-record, without disk files."""
    executable = shutil.which("pw-record")
    if not executable:
        raise PipeWireError("pw-record not found; install PipeWire's pw-record utility")
    process = await asyncio.create_subprocess_exec(
        executable,
        "--raw",
        "--format", "s16",
        "--rate", str(rate),
        "--channels", str(channels),
        "-",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=pipewire_env(),
    )
    assert process.stdout is not None
    try:
        while True:
            chunk = await process.stdout.read(chunk_bytes)
            if not chunk:
                break
            yield chunk
        status = await process.wait()
        if status:
            stderr = await process.stderr.read() if process.stderr else b""
            raise PipeWireError(f"pw-record exited {status}: {stderr.decode(errors='replace')[-500:]}")
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=2)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()


async def play_file(path: str | os.PathLike[str]) -> None:
    """Play a WAV file through the current PipeWire sink."""
    executable = shutil.which("pw-play")
    if not executable:
        raise PipeWireError("pw-play not found; install PipeWire's pw-play utility")
    process = await asyncio.create_subprocess_exec(
        executable, str(path),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        env=pipewire_env(),
    )
    _, stderr = await process.communicate()
    if process.returncode:
        raise PipeWireError(f"pw-play exited {process.returncode}: {stderr.decode(errors='replace')[-500:]}")
