"""Leitura do log cru de turnos (``/memoria/raw/...``).

O raw e' a fonte da verdade da memoria: cada turno vira uma linha em
``raw/YYYY/MM/DD/device_<id>.jsonl``, append-only. Este modulo so' **le**.

Existe separado de ``hub.memory`` porque tem dois consumidores com necessidades
opostas: o Hub precisa reidratar uma janela (poucos turnos, caminho quente) e o
painel precisa listar conversas para a barra lateral (varredura de varios dias,
caminho frio). Nenhum dos dois quer abrir o SQLite, e o painel nem tem por que
saber que ele existe.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# Quantos dias para tras a varredura olha. A retencao configurada no projeto e'
# de 30 dias por padrao (``retention.py``); 60 da' folga para consultar o que
# ainda nao foi apagado, sem varrer o disco inteiro.
DEFAULT_LOOKBACK_DAYS = 60

# Teto de turnos por conversa. Uma janela de 60 s nao chega perto disso; o teto
# existe para uma janela que ficou aberta horas nao travar a pagina.
MAX_TURNS_PER_CONVERSATION = 2000

# Quantas conversas a barra lateral mostra.
MAX_CONVERSATIONS = 100

# Titulo da conversa na barra lateral: primeira pergunta, cortada.
TITLE_CHARS = 64


class RawLogError(ValueError):
    """Identificador invalido (tentativa de sair do diretorio de memoria)."""


def _safe_id(value: object) -> str:
    """Valida um id usado como nome de arquivo.

    ``device_id`` vem da configuracao e ``window_id`` do corpo do pedido; os
    dois acabam em caminho de arquivo. Recusar separador, ``..`` e vazio aqui
    e' o que impede um ``device_id`` malicioso de ler outro diretorio.
    """
    text = str(value or "").strip()
    if not text or "/" in text or "\\" in text or ".." in text or "\0" in text:
        raise RawLogError(f"identificador invalido: {value!r}")
    return text


def _recent_days(days: int) -> list[date]:
    """Dias de ``days`` atras ate' hoje, do mais antigo para o mais novo."""
    today = datetime.now(timezone.utc).date()
    count = max(1, int(days))
    return [today - timedelta(days=offset) for offset in range(count - 1, -1, -1)]


def raw_path(memoria_dir: str | Path, day: date, device_id: str) -> Path:
    """Caminho do JSONL de um aparelho num dia."""
    safe = _safe_id(device_id)
    return (Path(memoria_dir) / "raw" / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"
            / f"device_{safe}.jsonl")


def _iter_file(path: Path):
    """Linhas JSON validas de um arquivo, ignorando o que estiver corrompido.

    Uma linha truncada nao pode derrubar a pagina: append-only com queda de
    energia deixa a ultima linha pela metade, e perder *essa* conversa inteira
    por causa disso seria pior que ignorar a linha.
    """
    try:
        handle = path.open("r", encoding="utf-8")
    except OSError:
        return
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                yield payload


def device_turns(memoria_dir: str | Path, device_id: str, *,
                 days: int = DEFAULT_LOOKBACK_DAYS) -> list[dict]:
    """Todos os turnos de um aparelho na janela de dias, em ordem cronologica."""
    turns: list[dict] = []
    for day in _recent_days(days):
        path = raw_path(memoria_dir, day, device_id)
        if not path.is_file():
            continue
        for payload in _iter_file(path):
            turns.append(payload)
    return turns


def _title_of(turns: list[dict]) -> str:
    """Primeira pergunta da conversa, cortada, como titulo."""
    for turn in turns:
        text = str(turn.get("text_in") or "").strip()
        if text:
            single_line = " ".join(text.split())
            if len(single_line) > TITLE_CHARS:
                return single_line[:TITLE_CHARS - 1].rstrip() + "…"
            return single_line
    return "(sem texto)"


def conversations(memoria_dir: str | Path, device_id: str, *,
                  days: int = DEFAULT_LOOKBACK_DAYS,
                  limit: int = MAX_CONVERSATIONS) -> list[dict]:
    """Conversas do aparelho, da mais recente para a mais antiga.

    Agrupa por ``window`` -- e' a unidade que o Hub abre e fecha, entao e' a
    unidade que faz sentido mostrar na barra lateral.
    """
    grouped: dict[str, list[dict]] = {}
    order: list[str] = []
    for turn in device_turns(memoria_dir, device_id, days=days):
        window_id = str(turn.get("window") or "")
        if not window_id:
            continue
        if window_id not in grouped:
            grouped[window_id] = []
            order.append(window_id)
        bucket = grouped[window_id]
        if len(bucket) < MAX_TURNS_PER_CONVERSATION:
            bucket.append(turn)

    result: list[dict] = []
    for window_id in order:
        turns = grouped[window_id]
        if not turns:
            continue
        stamps = [str(turn.get("ts") or "") for turn in turns]
        result.append({
            "window_id": window_id,
            "turns": len(turns),
            "title": _title_of(turns),
            "started_ts": stamps[0],
            "last_ts": stamps[-1],
        })
    # A ordem de coleta e' cronologica; a pagina quer a mais recente primeiro.
    result.sort(key=lambda item: item["last_ts"], reverse=True)
    return result[:max(1, int(limit))]


def window_turns(memoria_dir: str | Path, device_id: str, window_id: str, *,
                 days: int = DEFAULT_LOOKBACK_DAYS) -> list[dict]:
    """Turnos de uma conversa especifica, em ordem de ``turn``.

    Devolve ``[]`` quando a conversa nao existe mais (retencao apagou o raw).
    """
    wanted = _safe_id(window_id)
    found = [turn for turn in device_turns(memoria_dir, device_id, days=days)
             if str(turn.get("window") or "") == wanted]
    # `turn` e' 1-based no log; usar como chave primaria evita que a ordem de
    # leitura (por dia) se sobreponha a ordem real da conversa.
    found.sort(key=lambda turn: (int(turn.get("turn") or 0), str(turn.get("ts") or "")))
    return found[:MAX_TURNS_PER_CONVERSATION]


def messages_for_display(turns: list[dict]) -> list[dict]:
    """Converte turnos do log em pares ``user``/``assistant`` para a tela."""
    messages: list[dict] = []
    for turn in turns:
        text_in = str(turn.get("text_in") or "")
        text_out = str(turn.get("text_out") or "")
        if text_in:
            messages.append({"role": "user", "text": text_in,
                             "ts": str(turn.get("ts") or "")})
        if text_out:
            messages.append({"role": "assistant", "text": text_out,
                             "ts": str(turn.get("ts") or "")})
    return messages
