"""Deteccao de GPUs sem dependencias de vendor no Python.

Todo o trabalho e feito por ``subprocess`` (``llama-cli``, ``nvidia-smi``,
``rocm-smi``, ``xpu-smi``) e por leitura de ``/sys/class/drm``. Nenhuma excecao
de deteccao escapa: falha de um metodo apenas gera ``WARNING`` e o proximo e
tentado. Usado no boot para calcular o context budget (GDS secao 6).
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024
_TIMEOUT_S = 5
_APU_VRAM_THRESHOLD_BYTES = 512 * _MIB

_DRM_VENDORS = {
    "0x10de": "nvidia",
    "0x1002": "amd",
    "0x8086": "intel",
}

_LLAMA_DEVICE_RE = re.compile(
    r"^\s*(?P<backend>[A-Za-z]+)(?P<backend_index>\d+)?\s*:\s*"
    r"(?P<name>.+?)\s+\((?P<total>\d+)\s*MiB,\s*\d+\s*MiB free\)\s*$"
)
_LLAMA_COMPUTE_RE = re.compile(
    r"^\s*Device\s+(?P<index>\d+)\s*:\s*(?P<name>.+?)"
    r"(?:,\s*compute capability\s*[\d.]+)?\s*$"
)


def _run(command: list[str]) -> str | None:
    """Executa ``command`` com timeout curto e devolve o stdout ou ``None``.

    ``FileNotFoundError``, ``TimeoutExpired``, ``CalledProcessError`` e demais
    ``OSError`` sao registrados em ``WARNING`` e convertidos em ``None``; nunca
    propagados, porque a deteccao precisa continuar para o proximo metodo.
    """
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_S,
            check=True,
        )
    except FileNotFoundError:
        logger.warning("comando nao encontrado: %s", command[0])
        return None
    except subprocess.TimeoutExpired:
        logger.warning("timeout de %ss em: %s", _TIMEOUT_S, " ".join(command))
        return None
    except subprocess.CalledProcessError as exc:
        logger.warning(
            "%s retornou codigo %s: %s",
            " ".join(command),
            exc.returncode,
            (exc.stderr or "").strip()[:200],
        )
        return None
    except OSError as exc:
        logger.warning("falha ao executar %s: %s", command[0], exc)
        return None

    return completed.stdout


def _vendor_from_name(name: str) -> str:
    """Infere o vendor pelo nome da GPU; ``unknown`` quando nao ha pista."""
    lowered = name.lower()
    if any(token in lowered for token in ("nvidia", "geforce", "quadro", "tesla", "rtx", "gtx")):
        return "nvidia"
    if any(token in lowered for token in ("amd", "radeon", "instinct", "firepro")):
        return "amd"
    if "intel" in lowered or "arc" in lowered:
        return "intel"
    return "unknown"


def _detect_apu(name: str, vram_total_bytes: int) -> bool:
    """Marca APU/iGPU por nome conhecido ou por VRAM suspeitamente pequena."""
    lowered = name.lower()

    if "radeon graphics" in lowered or "intel uhd" in lowered or "intel iris" in lowered:
        return True
    if "vega" in lowered and "rx" not in lowered:
        return True
    if 0 < vram_total_bytes < _APU_VRAM_THRESHOLD_BYTES:
        logger.debug("VRAM de %s bytes em %r: tratando como APU", vram_total_bytes, name)
        return True

    return False


def _build_entry(index: int, name: str, vram_total_bytes: int, vendor: str) -> dict:
    """Monta um item no formato publico de ``detect_gpus()``."""
    return {
        "index": index,
        "vram_total_bytes": max(int(vram_total_bytes), 0),
        "vendor": vendor,
        "name": name.strip(),
        "is_apu": _detect_apu(name, vram_total_bytes),
    }


def list_llama_devices(llama_cli_path: str = "llama-cli") -> list[dict] | None:
    """Lista devices via ``llama-cli --list-devices``.

    E a fonte primaria porque cobre CUDA, Vulkan, ROCm e SYCL de uma vez.
    Retorna ``None`` se o binario nao existir, falhar, ou nao listar nenhuma GPU
    (para que os fallbacks por vendor possam rodar). A ordem dos itens segue a
    enumeracao de backends do proprio llama.cpp, que e a referencia para
    ``--device``/``--tensor-split``.
    """
    output = _run([llama_cli_path, "--list-devices"])
    if output is None:
        return None

    devices: list[dict] = []

    for line in output.splitlines():
        match = _LLAMA_DEVICE_RE.match(line)
        if match is None:
            continue

        backend = match.group("backend").lower()
        if backend in {"cpu", "blas", "rpc"}:
            logger.debug("ignorando backend %r em --list-devices", backend)
            continue

        name = match.group("name").strip()
        vram_total = int(match.group("total")) * _MIB
        vendor = _vendor_from_name(name)
        if vendor == "unknown":
            vendor = {"cuda": "nvidia", "rocm": "amd", "hip": "amd", "sycl": "intel"}.get(
                backend, "unknown"
            )

        devices.append(_build_entry(len(devices), name, vram_total, vendor))
        logger.debug("llama device %s: %s (%s)", backend, name, vendor)

    if not devices:
        for line in output.splitlines():
            match = _LLAMA_COMPUTE_RE.match(line)
            if match is None:
                continue
            name = match.group("name").strip()
            devices.append(_build_entry(len(devices), name, 0, _vendor_from_name(name)))
            logger.debug("llama device legado: %s", name)

    if not devices:
        logger.debug("llama-cli nao listou GPUs; usando fallback por vendor")
        return None

    logger.info("llama-cli listou %d GPU(s)", len(devices))
    return devices


def _detect_nvidia() -> list[dict] | None:
    """Detecta GPUs NVIDIA via ``nvidia-smi`` (memoria em MiB no CSV)."""
    output = _run(
        [
            "nvidia-smi",
            "--query-gpu=index,name,memory.total",
            "--format=csv,noheader,nounits",
        ]
    )
    if output is None:
        return None

    devices: list[dict] = []
    for line in output.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3:
            logger.debug("linha do nvidia-smi ignorada: %r", line)
            continue

        try:
            vram_total = int(float(parts[2])) * _MIB
        except ValueError:
            logger.debug("VRAM invalida no nvidia-smi: %r", parts[2])
            continue

        devices.append(_build_entry(len(devices), parts[1], vram_total, "nvidia"))

    if not devices:
        return None

    logger.info("nvidia-smi detectou %d GPU(s)", len(devices))
    return devices


def _rocm_cards() -> dict[str, dict] | None:
    """Le nomes e VRAM via ``rocm-smi --json``; ``None`` se indisponivel."""
    names_raw = _run(["rocm-smi", "--showproductname", "--json"])
    mem_raw = _run(["rocm-smi", "--showmeminfo", "vram", "--json"])
    if names_raw is None or mem_raw is None:
        return None

    try:
        names = json.loads(names_raw)
        memory = json.loads(mem_raw)
    except json.JSONDecodeError as exc:
        logger.warning("JSON invalido do rocm-smi: %s", exc)
        return None

    if not isinstance(names, dict) or not isinstance(memory, dict):
        return None

    cards: dict[str, dict] = {}
    for card_id, info in names.items():
        if not isinstance(info, dict):
            continue
        name = str(info.get("Card Series") or info.get("Card SKU") or card_id)
        cards[card_id] = {"name": name, "vram_total_bytes": 0}

    for card_id, info in memory.items():
        if card_id not in cards or not isinstance(info, dict):
            continue
        for key, value in info.items():
            if "Total Memory" not in key:
                continue
            try:
                cards[card_id]["vram_total_bytes"] = int(float(value))
            except (TypeError, ValueError):
                logger.debug("VRAM invalida em %s: %r", key, value)
            break

    return cards or None


def _detect_amd_sysfs() -> list[dict] | None:
    """Fallback AMD/Intel: le ``mem_info_vram_total`` e ``vendor`` do sysfs."""
    devices: list[dict] = []

    try:
        cards = sorted(
            Path("/sys/class/drm").glob("card[0-9]*/device/mem_info_vram_total"),
            key=lambda path: path.parts[-3],
        )
    except OSError as exc:
        logger.warning("falha ao varrer /sys/class/drm: %s", exc)
        return None

    for path in cards:
        try:
            vram_total = int(path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            logger.debug("VRAM ilegivel em %s", path)
            continue

        device_dir = path.parent
        vendor = "unknown"
        try:
            vendor = _DRM_VENDORS.get(
                device_dir.joinpath("vendor").read_text(encoding="utf-8").strip().lower(),
                "unknown",
            )
        except OSError:
            logger.debug("vendor ilegivel em %s", device_dir)

        card_name = device_dir.parts[-2]
        label = vendor.upper() if vendor != "unknown" else "GPU"
        name = f"{label} {card_name}"
        devices.append(_build_entry(len(devices), name, vram_total, vendor))

    if not devices:
        return None

    logger.info("sysfs detectou %d GPU(s)", len(devices))
    return devices


def _detect_amd() -> list[dict] | None:
    """Detecta GPUs AMD via ``rocm-smi`` e, se falhar, via sysfs."""
    cards = _rocm_cards()
    if cards is not None:
        devices = [
            _build_entry(index, str(card["name"]), int(card["vram_total_bytes"]), "amd")
            for index, card in enumerate(cards.values())
        ]
        logger.info("rocm-smi detectou %d GPU(s)", len(devices))
        return devices

    logger.warning("rocm-smi indisponivel; tentando /sys/class/drm")
    return _detect_amd_sysfs()


def _detect_intel() -> list[dict] | None:
    """Detecta GPUs Intel via ``xpu-smi discovery --dump 1 --json`` (best-effort)."""
    output = _run(["xpu-smi", "discovery", "--dump", "1", "--json"])
    if output is None:
        return None

    try:
        payload = json.loads(output)
    except json.JSONDecodeError as exc:
        logger.warning("JSON invalido do xpu-smi: %s", exc)
        return None

    raw_devices = payload.get("device_list") if isinstance(payload, dict) else payload
    if isinstance(raw_devices, dict):
        raw_devices = [raw_devices]
    if not isinstance(raw_devices, list):
        logger.debug("formato inesperado do xpu-smi: %r", type(payload).__name__)
        return None

    devices: list[dict] = []
    for item in raw_devices:
        if not isinstance(item, dict):
            continue

        name = str(item.get("device_name") or item.get("name") or "Intel GPU")
        vram_total = 0
        for key in ("memory_physical_size_byte", "memory_physical_size", "vram_total_bytes"):
            if key in item:
                try:
                    vram_total = int(float(item[key]))
                except (TypeError, ValueError):
                    logger.debug("VRAM invalida em %s: %r", key, item[key])
                break

        devices.append(_build_entry(len(devices), name, vram_total, "intel"))

    if not devices:
        return None

    logger.info("xpu-smi detectou %d GPU(s)", len(devices))
    return devices


def detect_gpus() -> list[dict]:
    """Detecta as GPUs da maquina tentando os metodos em ordem de preferencia.

    Ordem: ``llama-cli --list-devices`` (primario), ``nvidia-smi``, ``rocm-smi``
    ou ``/sys/class/drm``, ``xpu-smi``. Para no primeiro metodo que retornar
    GPUs. Nunca lanca excecao: retorna ``[]`` quando nada e encontrado.
    """
    methods: tuple[tuple[str, Callable[[], list[dict] | None]], ...] = (
        ("llama-cli", list_llama_devices),
        ("nvidia-smi", _detect_nvidia),
        ("rocm-smi/sysfs", _detect_amd),
        ("xpu-smi", _detect_intel),
    )

    for label, method in methods:
        try:
            devices = method()
        except Exception:  # defesa contra parsing inesperado de saida de vendor
            logger.warning("detector %s falhou de forma inesperada", label, exc_info=True)
            continue

        if devices:
            logger.info("encontradas %d GPU(s) via %s", len(devices), label)
            return devices

        logger.debug("detector %s nao encontrou GPUs", label)

    logger.info("nenhuma GPU encontrada")
    return []
