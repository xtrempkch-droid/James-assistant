"""Calculo de context budget no boot (GDS secao 6).

Le o header GGUF do modelo, deriva os parametros de KV cache e aplica a Regra
de Ouro de VRAM: o modelo pode ocupar no maximo 70% da placa, e o orcamento
final ainda reserva 15% para o fechamento da janela. Nada e escrito a mao:
todo numero vem de ``compute_for_model``.

Referencias: ``hub/gpu.py`` (deteccao de placa) e ``doc/schemas/models.schema.json``
(``context_budget_tokens: "AUTO"``).
"""

from __future__ import annotations

import logging
import struct
from pathlib import Path

from hub.gpu import detect_gpus

logger = logging.getLogger(__name__)

_GGUF_MAGIC = b"GGUF"
_SUPPORTED_VERSIONS = (2, 3)
_HEADER_MIN_BYTES = 24

_VRAM_FRACTION = 0.70
_WINDOW_CLOSING_FRACTION = 0.85
_MIN_FEASIBLE_TOKENS = 512

_ELEM_SIZE_CACHE = {"fp16": 2, "q8_0": 1}
_ELEM_SIZE_Q4_0_DIVISOR = 2

_DEFAULT_HEAD_DIM = 128

# Tipos de valor GGUF (enum gguf_type) e struct LE correspondente.
_SCALAR_STRUCTS = {
    0: "<B",
    1: "<b",
    2: "<H",
    3: "<h",
    4: "<I",
    5: "<i",
    6: "<f",
    7: "<B",
    10: "<Q",
    11: "<q",
    12: "<d",
}
_TYPE_STRING = 8
_TYPE_ARRAY = 9

# Chaves GGUF de interesse. A grafia "llama.*" convive com "general.*"/"qwen2.*".
_KEY_BLOCK_COUNT = "llama.block_count"
_KEY_HEAD_COUNT = "llama.attention.head_count"
_KEY_HEAD_COUNT_KV = "llama.attention.head_count_kv"
_KEY_KEY_LENGTH = "llama.attention.key_length"
_KEY_VALUE_LENGTH = "llama.attention.value_length"
_KEY_CONTEXT_LENGTH = "llama.context_length"
_KEY_EMBEDDING_LENGTH = "llama.embedding_length"


class _GGUFReader:
    """Cursor binario sobre o header GGUF com checagem de limites."""

    def __init__(self, handle, file_size: int) -> None:
        self._handle = handle
        self._file_size = file_size
        self.offset = 0

    def _read_exact(self, size: int) -> bytes:
        if size < 0 or self.offset + size > self._file_size:
            raise ValueError(f"header GGUF truncado ao ler {size} byte(s) em {self.offset}")
        data = self._handle.read(size)
        if len(data) != size:
            raise ValueError(f"header GGUF truncado: esperados {size} bytes")
        self.offset += size
        return data

    def _unpack(self, fmt: str) -> int | float:
        size = struct.calcsize(fmt)
        return struct.unpack(fmt, self._read_exact(size))[0]

    def read_uint32(self) -> int:
        """Le um uint32 little-endian."""
        return int(self._unpack("<I"))

    def read_uint64(self) -> int:
        """Le um uint64 little-endian."""
        return int(self._unpack("<Q"))

    def read_string(self) -> str:
        """Le uma string GGUF (uint64 de tamanho + bytes UTF-8)."""
        length = self.read_uint64()
        raw = self._read_exact(length)
        return raw.decode("utf-8", errors="replace")

    def read_value(self, value_type: int):
        """Le um valor GGUF do tipo informado (escalar, string ou array)."""
        if value_type == _TYPE_STRING:
            return self.read_string()
        if value_type == _TYPE_ARRAY:
            element_type = self.read_uint32()
            count = self.read_uint64()
            if count > self._file_size:
                raise ValueError(f"array GGUF com contagem absurda: {count}")
            return [self.read_value(element_type) for _ in range(count)]

        fmt = _SCALAR_STRUCTS.get(value_type)
        if fmt is None:
            raise ValueError(f"tipo de valor GGUF desconhecido: {value_type}")
        if value_type == 7:
            return bool(self._unpack(fmt))
        return self._unpack(fmt)


def _as_int(value: object) -> int | None:
    """Converte um valor de metadata em inteiro, ou ``None`` se nao for numero."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, list) and value:
        return _as_int(value[0])
    return None


def _lookup(metadata: dict[str, object], key: str) -> object | None:
    """Busca ``key`` e, se ausente, a mesma chave sob outro prefixo de arquitetura.

    GGUF prefixa a metadata com a arquitetura (``llama.block_count``,
    ``qwen2.block_count``, ``gemma3.block_count``...). A chave exata tem
    prioridade; o fallback casa pelo sufixo para que o budget funcione com os
    modelos que o projeto realmente usa.
    """
    if key in metadata:
        return metadata[key]

    suffix = key.split(".", 1)[1] if "." in key else key
    for candidate in sorted(metadata):
        if candidate.endswith(f".{suffix}"):
            logger.debug("chave %r ausente; usando %r", key, candidate)
            return metadata[candidate]
    return None


def read_gguf_header(path: str) -> dict:
    """Le o header de um ``.gguf`` e extrai os parametros de KV cache.

    Le apenas metadata (tensores sao ignorados). Chaves ausentes sao derivadas
    quando possivel: ``n_embd_head_k``/``n_embd_head_v`` caem para
    ``n_embd // n_head`` e, na falta disso, para 128. Lanca ``FileNotFoundError``
    quando o arquivo nao existe e ``ValueError`` se o magic nao for ``GGUF``, se
    a versao nao for 2/3 ou se o header truncar.
    """
    file_path = Path(path)
    metadata: dict[str, object] = {}

    try:
        file_size = file_path.stat().st_size
        handle = file_path.open("rb")
    except FileNotFoundError:
        # Mensagem curta e sem encadeamento: o caller loga uma linha so.
        raise FileNotFoundError(f"modelo nao encontrado: {path}") from None

    with handle:
        if file_size < _HEADER_MIN_BYTES:
            raise ValueError(f"arquivo pequeno demais para GGUF: {file_size} byte(s)")

        magic = handle.read(4)
        if magic != _GGUF_MAGIC:
            raise ValueError(f"magic GGUF invalido: {magic!r}")

        reader = _GGUFReader(handle, file_size)
        reader.offset = 4

        version = reader.read_uint32()
        if version not in _SUPPORTED_VERSIONS:
            raise ValueError(f"versao GGUF nao suportada: {version}")

        _tensor_count = reader.read_uint64()
        kv_count = reader.read_uint64()

        for _ in range(kv_count):
            key = reader.read_string()
            value_type = reader.read_uint32()
            metadata[key] = reader.read_value(value_type)
            logger.debug("gguf %s: %s = %r", file_path.name, key, metadata[key])

    n_layer = _as_int(_lookup(metadata, _KEY_BLOCK_COUNT)) or 0
    n_ctx_train = _as_int(_lookup(metadata, _KEY_CONTEXT_LENGTH)) or 0

    raw_head_count_kv = _lookup(metadata, _KEY_HEAD_COUNT_KV)
    n_head_kv = _as_int(raw_head_count_kv) or 0
    if isinstance(raw_head_count_kv, list) and n_head_kv:
        logger.debug(
            "head_count_kv e array (%d entradas); usando o primeiro valor %d",
            len(raw_head_count_kv),
            n_head_kv,
        )

    n_embd = _as_int(_lookup(metadata, _KEY_EMBEDDING_LENGTH)) or 0
    n_head = _as_int(_lookup(metadata, _KEY_HEAD_COUNT)) or 0

    head_dim_default = 0
    if n_embd and n_head:
        head_dim_default = n_embd // n_head

    n_embd_head_k = _as_int(_lookup(metadata, _KEY_KEY_LENGTH)) or head_dim_default
    n_embd_head_v = _as_int(_lookup(metadata, _KEY_VALUE_LENGTH)) or head_dim_default

    if not n_embd_head_k:
        n_embd_head_k = _DEFAULT_HEAD_DIM
        logger.debug("key_length ausente; usando default %d", _DEFAULT_HEAD_DIM)
    if not n_embd_head_v:
        n_embd_head_v = _DEFAULT_HEAD_DIM
        logger.debug("value_length ausente; usando default %d", _DEFAULT_HEAD_DIM)

    header = {
        "n_layer": int(n_layer),
        "n_head_kv": int(n_head_kv),
        "n_embd_head_k": int(n_embd_head_k),
        "n_embd_head_v": int(n_embd_head_v),
        "n_ctx_train": int(n_ctx_train),
        "file_size_bytes": int(file_size),
    }
    logger.debug("header GGUF %s: %s", file_path.name, header)
    return header


def compute_bytes_per_token(header: dict, cache_type: str = "fp16") -> int:
    """Bytes de KV cache por token para o modelo descrito em ``header``.

    Formula: ``2 * n_layer * n_head_kv * (n_embd_head_k + n_embd_head_v) *
    elem_size`` onde ``elem_size`` e 2 (fp16), 1 (q8_0) ou 0.5 (q4_0,
    arredondado para cima). Se ``n_head_kv`` vier como lista, usa o primeiro.
    """
    n_layer = max(_as_int(header.get("n_layer")) or 0, 0)
    n_head_kv = max(_as_int(header.get("n_head_kv")) or 0, 1)
    head_k = max(_as_int(header.get("n_embd_head_k")) or 0, 0)
    head_v = max(_as_int(header.get("n_embd_head_v")) or 0, 0)

    if cache_type == "q4_0":
        elements = 2 * n_layer * n_head_kv * (head_k + head_v)
        return (elements + 1) // _ELEM_SIZE_Q4_0_DIVISOR

    elem_size = _ELEM_SIZE_CACHE.get(cache_type)
    if elem_size is None:
        logger.warning("cache_type %r desconhecido; assumindo fp16", cache_type)
        elem_size = _ELEM_SIZE_CACHE["fp16"]

    return 2 * n_layer * n_head_kv * (head_k + head_v) * elem_size


def compute_budget(
    vram_total_bytes: int,
    model_size_bytes: int,
    bytes_per_token: int,
    n_ctx_train: int,
) -> int:
    """Aplica a Regra de Ouro de VRAM e devolve o budget final em tokens.

    ``budget_total = vram * 0.70``; o que sobra depois do modelo vira KV cache.
    Retorna ``0`` quando o modelo nao cabe nem nos 70%, quando
    ``bytes_per_token`` e invalido, ou quando nada resta apos os 15% de reserva.
    """
    if vram_total_bytes <= 0 or bytes_per_token <= 0:
        logger.debug(
            "budget impossivel: vram=%s bytes_per_token=%s",
            vram_total_bytes,
            bytes_per_token,
        )
        return 0

    budget_total = vram_total_bytes * _VRAM_FRACTION
    kv_budget = budget_total - model_size_bytes
    if kv_budget <= 0:
        logger.info(
            "modelo de %.2f GiB nao cabe nos 70%% de %.2f GiB de VRAM",
            model_size_bytes / (1024**3),
            vram_total_bytes / (1024**3),
        )
        return 0

    max_tokens = int(kv_budget // bytes_per_token)
    if n_ctx_train <= 0:
        logger.warning("n_ctx_train ausente ou invalido (%s); budget forcado a 0", n_ctx_train)
        return 0

    budget_final = int(min(max_tokens * _WINDOW_CLOSING_FRACTION, n_ctx_train))
    return max(0, budget_final)


def _infeasible_result(gpu_index: int) -> dict:
    """Resultado padrao quando nao ha GPU utilizavel para o modelo."""
    return {
        "gpu_index": gpu_index,
        "vram_total_bytes": 0,
        "model_size_bytes": 0,
        "bytes_per_token": 0,
        "n_ctx_train": 0,
        "budget_final": 0,
        "feasible": False,
    }


def compute_for_model(
    gpu_index: int,
    model_file: str,
    cache_type: str = "fp16",
    gpus: list[dict] | None = None,
) -> dict:
    """Calcula o budget de um modelo na GPU ``gpu_index``.

    Orquestra ``detect_gpus`` -> ``read_gguf_header`` -> ``compute_bytes_per_token``
    -> ``compute_budget``. Nunca lanca: qualquer falha (GPU ausente, APU, header
    ilegivel) vira um dict com ``feasible: False`` e um ``WARNING`` de uma linha
    no log (o traceback fica em ``DEBUG``).

    ``gpus`` permite reaproveitar uma deteccao ja feita: no boot o Hub detecta
    uma vez e passa a lista para todos os modelos, em vez de pagar ~250 ms por
    ``rocm-smi``/``nvidia-smi`` a cada um. ``feasible`` e False se o budget final
    ficar abaixo de 512 tokens ou se a placa for APU/iGPU.
    """
    if gpus is None:
        try:
            gpus = detect_gpus()
        except Exception:
            logger.warning("deteccao de GPU falhou ao calcular budget")
            logger.debug("detalhe da falha de deteccao", exc_info=True)
            return _infeasible_result(gpu_index)

    gpu = next((item for item in gpus if item.get("index") == gpu_index), None)
    if gpu is None:
        logger.warning(
            "GPU %s nao encontrada (detectadas: %s); modelo %s fica indisponivel",
            gpu_index,
            [item.get("index") for item in gpus],
            model_file,
        )
        return _infeasible_result(gpu_index)

    vram_total_bytes = int(gpu.get("vram_total_bytes") or 0)

    try:
        header = read_gguf_header(model_file)
        bytes_per_token = compute_bytes_per_token(header, cache_type)
        budget_final = compute_budget(
            vram_total_bytes,
            header["file_size_bytes"],
            bytes_per_token,
            header["n_ctx_train"],
        )
    except (OSError, ValueError, struct.error) as exc:
        # Uma linha no journal: o traceback completo so em DEBUG.
        if isinstance(exc, FileNotFoundError):
            logger.warning("%s", exc)
        else:
            logger.warning("modelo %s indisponivel: %s", model_file, exc)
        logger.debug("detalhe da falha ao ler o header GGUF", exc_info=True)
        result = _infeasible_result(gpu_index)
        result["vram_total_bytes"] = vram_total_bytes
        return result

    is_apu = bool(gpu.get("is_apu"))
    if is_apu:
        logger.warning(
            "GPU %s (%s) e APU/iGPU com VRAM compartilhada; use cpu-only ou GPU dedicada",
            gpu_index,
            gpu.get("name", "?"),
        )

    feasible = not is_apu and budget_final >= _MIN_FEASIBLE_TOKENS
    if not feasible and not is_apu:
        logger.warning(
            "budget de %d tokens abaixo do minimo de %d para %s",
            budget_final,
            _MIN_FEASIBLE_TOKENS,
            model_file,
        )

    result = {
        "gpu_index": gpu_index,
        "vram_total_bytes": vram_total_bytes,
        "model_size_bytes": header["file_size_bytes"],
        "bytes_per_token": bytes_per_token,
        "n_ctx_train": header["n_ctx_train"],
        "budget_final": budget_final,
        "feasible": feasible,
    }
    logger.info(
        "budget GPU %s: %d tokens (vram=%.2f GiB, modelo=%.2f GiB, %s)",
        gpu_index,
        budget_final,
        vram_total_bytes / (1024**3),
        header["file_size_bytes"] / (1024**3),
        cache_type,
    )
    return result
