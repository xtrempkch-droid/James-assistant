"""Leitura e correcao dos metadados de um modelo ONNX, sem depender de `onnx`.

Motivo de existir: o `sherpa-onnx` exige a chave `attention_dims` no encoder,
mas **todos** os modelos de palavra-gatilho publicados oficialmente
(`kws-zipformer-gigaspeech-3.3M`, `kws-zipformer-wenetspeech-3.3M`,
`kws-zipformer-zh-en-3M`) foram exportados sem ela. O resultado, medido no
servidor real, e' o processo morrer com:

    online-zipformer-transducer-model.cc:InitEncoder:118
    'attention_dims' does not exist in the metadata

O dado necessario esta' no proprio modelo, em outras duas chaves
(`num_heads` e `query_head_dims`), entao `attention_dims` pode ser calculada:
`attention_dims[i] = num_heads[i] * query_head_dims[i]`.

A correcao e' feita escrevendo mais um campo `metadata_props` no fim do
arquivo. Em protobuf, campos repetidos podem vir em qualquer ordem, entao
acrescentar bytes no fim do arquivo e' valido e nao exige reescrever o modelo
inteiro (que tem 5 MB e nao caberia confortavelmente numa copia em RAM numa
maquina de 8 GB).

Nao ha' `pip install onnx` aqui de proposito: o sistema e' 100% offline e o
pacote nao existe para musl.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger("onnx_metadata")

# Campo 14 de ModelProto (repeated StringStringEntryProto metadata_props).
_METADATA_PROPS_FIELD = 14


def _read_varint(data: bytes, offset: int) -> tuple[int, int]:
    """Le um varint do protobuf; devolve (valor, novo offset)."""
    result = 0
    shift = 0
    while True:
        if offset >= len(data):
            raise ValueError("varint truncado")
        byte = data[offset]
        offset += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, offset
        shift += 7
        if shift > 63:
            raise ValueError("varint longo demais")


def _read_tag(data: bytes, offset: int) -> tuple[int, int, int]:
    """Le a tag do protobuf; devolve (campo, tipo_do_wire, novo offset)."""
    key, offset = _read_varint(data, offset)
    return key >> 3, key & 0x07, offset


def _skip(data: bytes, offset: int, wire_type: int) -> int:
    """Pula um campo de tipo desconhecido."""
    if wire_type == 0:
        _, offset = _read_varint(data, offset)
        return offset
    if wire_type == 1:
        return offset + 8
    if wire_type == 2:
        length, offset = _read_varint(data, offset)
        return offset + length
    if wire_type == 5:
        return offset + 4
    raise ValueError(f"tipo de campo protobuf nao suportado: {wire_type}")


def _parse_entry(data: bytes) -> tuple[str, str]:
    """Interpreta um StringStringEntryProto (key=1, value=2)."""
    key = value = b""
    offset = 0
    while offset < len(data):
        field, wire_type, offset = _read_tag(data, offset)
        if field in (1, 2) and wire_type == 2:
            length, offset = _read_varint(data, offset)
            chunk = data[offset:offset + length]
            offset += length
            if field == 1:
                key = chunk
            else:
                value = chunk
        else:
            offset = _skip(data, offset, wire_type)
    return key.decode("utf-8", "replace"), value.decode("utf-8", "replace")


def read_metadata(data: bytes) -> dict[str, str]:
    """Metadados do ModelProto, a partir dos bytes do arquivo."""
    metadata: dict[str, str] = {}
    offset = 0
    while offset < len(data):
        field, wire_type, offset = _read_tag(data, offset)
        if field == _METADATA_PROPS_FIELD and wire_type == 2:
            length, offset = _read_varint(data, offset)
            entry = data[offset:offset + length]
            offset += length
            key, value = _parse_entry(entry)
            if key:
                metadata[key] = value
        else:
            offset = _skip(data, offset, wire_type)
    return metadata


def read_metadata_file(path: Path) -> dict[str, str]:
    """Como ``read_metadata``, mas le o arquivo por ``mmap``.

    Importa porque um encoder fp32 passa de 140 MB e a maquina alvo tem 8 GB:
    carregar o arquivo inteiro em ``bytes`` so' para ler meia duzia de chaves
    seria desperdicio.
    """
    import mmap
    with open(path, "rb") as handle:
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
            return read_metadata(mapped)


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _encode_entry(key: str, value: str) -> bytes:
    """Serializa um StringStringEntryProto ja' com a tag do campo e o tamanho."""
    key_bytes = key.encode("utf-8")
    value_bytes = value.encode("utf-8")
    body = b""
    body += b"\x0a" + _encode_varint(len(key_bytes)) + key_bytes
    body += b"\x12" + _encode_varint(len(value_bytes)) + value_bytes
    tag = (_METADATA_PROPS_FIELD << 3) | 2
    return _encode_varint(tag) + _encode_varint(len(body)) + body


def attention_dims_from(metadata: dict[str, str]) -> str:
    """Calcula ``attention_dims`` a partir de ``num_heads``/``query_head_dims``.

    Devolve ``""`` quando o modelo nao traz as duas chaves -- nesse caso nao ha'
    como deduzir, e chutar dimensao de tensor produz erro de forma em tempo de
    execucao em vez de mensagem clara.
    """
    heads = metadata.get("num_heads") or ""
    query = metadata.get("query_head_dims") or ""
    if not heads or not query:
        return ""
    try:
        counts = [int(part) for part in heads.split(",")]
        dims = [int(part) for part in query.split(",")]
    except ValueError:
        return ""
    if len(counts) != len(dims) or not counts:
        return ""
    return ",".join(str(a * b) for a, b in zip(counts, dims))


def missing_keys(metadata: dict[str, str]) -> dict[str, str]:
    """Metadados que o sherpa exige e o modelo nao tem, ja' calculados."""
    extra: dict[str, str] = {}
    if not metadata.get("attention_dims"):
        computed = attention_dims_from(metadata)
        if computed:
            extra["attention_dims"] = computed
    return extra


def patch_bytes(data: bytes) -> tuple[bytes, dict[str, str]]:
    """Acrescenta os metadados que faltam; devolve (bytes novos, o que mudou)."""
    metadata = read_metadata(data)
    extra = missing_keys(metadata)
    if not extra:
        return data, {}
    appended = b"".join(_encode_entry(key, value) for key, value in extra.items())
    return data + appended, extra


def ensure_metadata(path: Path, destination: Path | None = None) -> tuple[Path, dict[str, str]]:
    """Garante que ``path`` tem os metadados exigidos pelo sherpa.

    Sem ``destination`` o arquivo e' corrigido no lugar (troca atomica via
    ``os.replace``). Com ``destination`` o modelo corrigido e' gravado la' e o
    original fica intacto -- e' o que o detector usa, porque ``/models`` e'
    somente-leitura para o usuario do servico.
    """
    metadata = read_metadata_file(path)
    if not missing_keys(metadata):
        return path, {}
    data = path.read_bytes()
    patched, changed = patch_bytes(data)
    target = Path(destination) if destination is not None else path
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".patching")
    tmp.write_bytes(patched)
    os.replace(tmp, target)
    logger.info("%s: metadados acrescentados %s", path.name,
                ", ".join(f"{key}={value}" for key, value in changed.items()))
    return target, changed
