"""Consolida um dia de conversa em ``daily_summary`` + fatos (GDS secao 9).

Le o raw JSONL de ``/memoria``, pede ao LLM um resumo e os fatos duraveis, e
grava via ``MemoryStore.write_daily_summary`` -- que ja valida contra o schema,
indexa no FTS5 e resolve conflito de fatos. Este script nao reimplementa nada
disso; so monta a entrada e o payload.

Idempotente por padrao: se o resumo do dia ja existe para aquele
(device, user), pula. ``--force`` regenera.

Roda no timer diario (``systemd/consolidate.timer``), 03:00.

Uso::

    python3 -m scripts.consolidate --day 2026-12-04 --dry-run
    python3 -m scripts.consolidate --device sala --force
"""

from __future__ import annotations

import argparse
import datetime
import json
import logging
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from hub.memory import MemoryStore
from hub.routing import ModelRegistry
from hub.schema import validate_json_schema

logger = logging.getLogger("scripts.consolidate")

DEFAULT_CONFIG_DIR = "/config"
DEFAULT_MEMORIA_DIR = "/memoria"
DEFAULT_SCHEMA_DIR = "/usr/share/james-assistant/schemas"
DEFAULT_TIMEOUT_S = 300
HEALTH_TIMEOUT_S = 3
ANON_USER = "__anon__"
SCHEMA_VERSION = 1
MAX_SUMMARY_TOKENS = 1024
# Faixa aceita pelo schema para ``confidence``; fora disso o fato e' clampado.
CONFIDENCE_RANGE = (0.0, 1.0)
# Keys que o schema aceita em um fato (``additionalProperties: false``).
FACT_KEYS = ("entity", "attribute", "value", "valid_from_ts", "confidence",
             "source_window")
FENCE_RE = re.compile(r"^```(?:json)?\n|\n```$")

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_NO_MEMORIA = 2
EXIT_LLM_DOWN = 3
EXIT_NO_MODEL = 4

SYSTEM_PROMPT = """Voce e um consolidador de memoria de um assistente residencial.
Sua tarefa e analisar turnos de conversa e produzir:

1. Um resumo em portugues brasileiro, conciso (maximo 400 tokens),
   cobrindo o que foi discutido, decisoes tomadas e preferencias
   declaradas.
2. Uma lista de fatos estruturados extraidos dos turnos. Um fato e
   uma afirmacao duravel sobre uma entidade (pessoa, lugar, objeto)
   com atributo e valor. Exemplo: ("geladeira",
   "temperatura_ideal", "4 graus").

Formato de resposta (APENAS o JSON, sem markdown, sem texto antes ou
depois):
{"summary": "...", "facts": [{"entity": "...", "attribute": "...",
"value": "...", "confidence": 0.0-1.0, "source_window": "..."}]}

Regras:
- Se nao houver fatos duraveis, "facts": [].
- NUNCA invente informacao. Se nao tiver certeza, confidence < 0.5.
- source_window e' o window_id do primeiro turno que menciona o fato.
- value deve ser string. Numeros em formato legivel
  ("4 graus", "10 minutos", "2026-12-05").
"""

RETRY_NUDGE = ("ATENCAO: sua resposta anterior nao era JSON valido. Responda "
               "APENAS com JSON, sem texto, sem markdown.")


class _Fatal(Exception):
    """Aborta com um exit code do contrato."""

    def __init__(self, code: int, message: str) -> None:
        """Guarda ``code`` e ``message`` para ``main`` logar e retornar."""
        super().__init__(message)
        self.code = code
        self.message = message


class _Parser(argparse.ArgumentParser):
    """``ArgumentParser`` que sai com ``EXIT_USAGE`` em vez do 2 do argparse."""

    def error(self, message: str) -> None:
        """Levanta ``_Fatal(EXIT_USAGE)`` preservando o texto do argparse."""
        raise _Fatal(EXIT_USAGE, f"argumentos invalidos: {message}")


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = _Parser(prog="consolidate",
                     description="Consolida um dia de conversa em daily_summary.")
    parser.add_argument("--day", default=None,
                        help="dia YYYY-MM-DD (default: ontem UTC)")
    parser.add_argument("--device", default=None,
                        help="device especifico (default: todos)")
    parser.add_argument("--model", default=None,
                        help="modelo llm (default: primeiro role=llm)")
    parser.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR,
                        help=f"diretorio de configuracao (default {DEFAULT_CONFIG_DIR})")
    parser.add_argument("--memoria-dir", default=DEFAULT_MEMORIA_DIR,
                        help=f"mount point da memoria (default {DEFAULT_MEMORIA_DIR})")
    parser.add_argument("--schema-dir", default=DEFAULT_SCHEMA_DIR,
                        help=f"schemas (default {DEFAULT_SCHEMA_DIR})")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S,
                        help=f"segundos por chamada LLM (default {DEFAULT_TIMEOUT_S})")
    parser.add_argument("--force", action="store_true",
                        help="regenera mesmo se o daily ja existe")
    parser.add_argument("--dry-run", action="store_true",
                        help="mostra o que faria; nao chama o LLM")
    parser.add_argument("--verbose", action="store_true", help="habilita DEBUG")
    return parser.parse_args(argv)


# ------------------------------- helpers ----------------------------------


def _utcnow_iso() -> str:
    """Agora em UTC, ``YYYY-MM-DDTHH:MM:SSZ`` (mesmo formato do MemoryStore)."""
    return datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z"


def _yesterday_utc() -> str:
    """Dia anterior em UTC, ``YYYY-MM-DD``."""
    return (datetime.datetime.utcnow().date() - datetime.timedelta(days=1)).isoformat()


def _parse_day(value: str) -> str:
    """Valida ``YYYY-MM-DD``; ``_Fatal(EXIT_USAGE)`` se malformado."""
    try:
        return datetime.date.fromisoformat(value).isoformat()
    except ValueError:
        raise _Fatal(EXIT_USAGE, f"--day invalido: {value!r} (esperado YYYY-MM-DD)")


def _load_schema(schema_dir: Path) -> dict:
    """Le ``daily_summary.schema.json`` uma vez."""
    path = schema_dir / "daily_summary.schema.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise _Fatal(EXIT_USAGE, f"schema ausente {path}: {exc}")
    except json.JSONDecodeError as exc:
        raise _Fatal(EXIT_USAGE, f"schema invalido {path}: {exc}")


def _pick_model(registry: ModelRegistry, name: str | None) -> dict:
    """Modelo pedido, ou o primeiro ``role=llm``; ``EXIT_NO_MODEL`` se nao houver."""
    if name:
        model = registry.get(name)
        if model is None:
            raise _Fatal(EXIT_NO_MODEL, f"modelo {name!r} nao existe em models.json")
        return model
    model = next((m for m in registry.all() if m.get("role") == "llm"), None)
    if model is None:
        raise _Fatal(EXIT_NO_MODEL, "nenhum modelo com role=llm em models.json")
    return model


def _check_llm_health(model: dict, timeout: int = HEALTH_TIMEOUT_S) -> bool:
    """``True`` se ``GET /health`` do modelo responde 2xx."""
    url = f"http://127.0.0.1:{int(model.get('port', 0))}/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return 200 <= int(response.status) < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _read_turns(path: Path) -> list[dict]:
    """Le o JSONL, pulando linhas invalidas com WARNING (nao aborta o arquivo)."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        logger.warning("%s ilegivel (%s); pulando", path, exc)
        return []

    turns: list[dict] = []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            logger.warning("%s:%d nao e' JSON valido; pulando a linha", path, number)
            continue
        if not isinstance(parsed, dict):
            logger.warning("%s:%d nao e' objeto JSON; pulando a linha", path, number)
            continue
        if parsed.get("__truncated__"):
            logger.debug("%s:%d ja truncado; ignorando", path, number)
            continue
        turns.append(parsed)
    return turns


def _group_by_speaker(turns: list[dict], device_id: str) -> dict[str, list[dict]]:
    """Agrupa turnos por ``speaker`` (v1.0: sempre ``__anon__``)."""
    groups: dict[str, list[dict]] = {}
    for turn in turns:
        speaker = turn.get("speaker")
        if not isinstance(speaker, str) or not speaker:
            speaker = ANON_USER
        groups.setdefault(speaker, []).append(turn)
    logger.debug("%s: %d turno(s) em %d grupo(s)", device_id, len(turns), len(groups))
    return groups


def _daily_path(memoria_dir: Path, day: str, device_id: str, user_id: str) -> Path:
    """Caminho canonico do daily summary (o mesmo que ``MemoryStore`` usa)."""
    return (memoria_dir / "daily" / day.replace("-", "/")
            / f"summary_{device_id}_{user_id}.json")


def _daily_exists(memoria_dir: Path, day: str, device_id: str, user_id: str) -> bool:
    """``True`` quando o daily summary daquele trio ja foi gravado.

    ``MemoryStore`` nao expoe consulta de existencia; o arquivo em
    ``daily/YYYY/MM/DD/`` e' a fonte que o proprio ``write_daily_summary``
    cria, entao ler o disco evita abrir conexao so' para perguntar.
    """
    return _daily_path(memoria_dir, day, device_id, user_id).is_file()


# --------------------------------- LLM ------------------------------------


def _build_user_prompt(day: str, device_id: str, user_id: str,
                       turns: list[dict]) -> str:
    """Monta o prompt com os turnos do dia."""
    blocks = [f"Turnos do dia {day} do device {device_id} (user {user_id}):", ""]
    for index, turn in enumerate(turns, 1):
        blocks.append(f"{index}: window={turn.get('window')}, ts={turn.get('ts')}")
        blocks.append(f"  in: {turn.get('text_in') or ''}")
        blocks.append(f"  out: {turn.get('text_out') or ''}")
        blocks.append("")
    blocks.append(f"Total: {len(turns)} turnos.")
    blocks.append("")
    blocks.append("Produza o JSON conforme instruido.")
    return "\n".join(blocks)


def _strip_fences(text: str) -> str:
    """Remove cerca markdown (```json ... ```) que o modelo insiste em usar."""
    return FENCE_RE.sub("", text.strip()).strip()


def _extract_json(content: str) -> dict | None:
    """Interpreta a resposta; ``None`` se nao for JSON valido com a forma certa."""
    try:
        parsed = json.loads(_strip_fences(content))
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    summary = parsed.get("summary")
    facts = parsed.get("facts")
    if not isinstance(summary, str) or not summary.strip():
        return None
    if not isinstance(facts, list):
        return None
    return {"summary": summary.strip(), "facts": facts}


def _post_chat(model: dict, messages: list[dict], timeout: int) -> str:
    """POST em ``/v1/chat/completions``; devolve o ``content`` do modelo."""
    port = int(model.get("port", 0))
    payload = json.dumps({
        "model": model.get("model_file") or model.get("name"),
        "messages": messages,
        "max_tokens": MAX_SUMMARY_TOKENS,
        "temperature": 0.2,
        # Aceito pelo llama-server; se a build ignorar, o _strip_fences cobre.
        "response_format": {"type": "json_object"},
    }).encode("utf-8")
    request = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions",
                                     data=payload, method="POST",
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = json.loads(response.read().decode("utf-8"))
    return str(body["choices"][0]["message"]["content"])


def _call_llm(model: dict, day: str, device_id: str, user_id: str,
              turns: list[dict], timeout: int = DEFAULT_TIMEOUT_S) -> dict | None:
    """Pede resumo + fatos ao modelo; ``None`` se falhar mesmo apos o retry."""
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": _build_user_prompt(day, device_id, user_id, turns)},
    ]
    started = time.monotonic()
    try:
        content = _post_chat(model, messages, timeout)
        # Nunca logar o conteudo: privacidade. So tamanho e latencia.
        logger.debug("LLM respondeu %d chars em %.0f ms", len(content),
                     (time.monotonic() - started) * 1000)
        parsed = _extract_json(content)
        if parsed is not None:
            return parsed

        logger.warning("resposta LLM invalida; tentando uma vez com correcao")
        retry_messages = messages + [
            {"role": "assistant", "content": content[:2000]},
            {"role": "user", "content": RETRY_NUDGE},
        ]
        content = _post_chat(model, retry_messages, timeout)
        parsed = _extract_json(content)
        if parsed is None:
            logger.warning("resposta LLM invalida apos retry")
        return parsed
    except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError) as exc:
        logger.warning("falha na chamada ao LLM: %s", exc)
        return None


# ----------------------------- payload diario -----------------------------


def _clamp_confidence(value: object) -> float:
    """Converte ``confidence`` em float dentro de ``[0, 1]``, com WARNING."""
    try:
        number = float(value) if not isinstance(value, bool) else float(int(value))
    except (TypeError, ValueError):
        logger.warning("confidence invalido (%r); usando 0.5", value)
        return 0.5
    low, high = CONFIDENCE_RANGE
    if number < low or number > high:
        clamped = max(low, min(high, number))
        logger.warning("confidence %s fora de [0, 1]; clampado para %s",
                       number, clamped)
        return clamped
    return number


def _normalize_facts(facts: list, turns: list[dict], valid_from: str) -> list[dict]:
    """Deixa cada fato no formato do schema (keys exatas, ``valid_from_ts``)."""
    first_window = None
    for turn in turns:
        if turn.get("window"):
            first_window = str(turn["window"])
            break

    normalized: list[dict] = []
    for raw in facts:
        if not isinstance(raw, dict):
            logger.warning("fato nao-mapa na resposta do LLM; ignorando")
            continue
        entity = raw.get("entity")
        attribute = raw.get("attribute")
        value = raw.get("value")
        if not all(isinstance(item, str) and item.strip()
                   for item in (entity, attribute, value)):
            logger.warning("fato incompleto (entity/attribute/value); ignorando")
            continue

        source = raw.get("source_window")
        fact = {
            "entity": entity.strip(),
            "attribute": attribute.strip(),
            "value": value.strip(),
            "valid_from_ts": valid_from,
            "confidence": _clamp_confidence(raw.get("confidence", 0.5)),
            "source_window": (str(source) if isinstance(source, str) and source
                              else first_window),
        }
        dropped = sorted(set(raw) - set(FACT_KEYS))
        if dropped:
            logger.debug("fato com chaves extras descartadas: %s", dropped)
        normalized.append(fact)
    return normalized


def _estimate_tokens(text: str) -> int:
    """Estimativa de tokens (palavras + pontuacao), sem dependencia externa.

    O schema exige um inteiro e o Hub usa isso para orcar contexto. Uma
    tokenizacao real exigiria o tokenizer do modelo; a aproximacao erra para
    cima, que e' o lado seguro para orcamento.
    """
    return max(len(text.split()), len(text) // 4)


def _build_payload(day: str, device_id: str, user_id: str, turns: list[dict],
                   llm_result: dict, model: dict) -> dict:
    """Monta o ``daily_summary`` completo, no formato do schema."""
    valid_from = f"{day}T00:00:00Z"
    windows = {str(turn["window"]) for turn in turns if turn.get("window")}
    return {
        "schema_version": SCHEMA_VERSION,
        "day": day,
        "device_id": device_id,
        "user_id": user_id,
        "generated_ts": _utcnow_iso(),
        "model_name": str(model.get("name")),
        "windows_covered": len(windows),
        "turns_covered": len(turns),
        "summary": llm_result["summary"],
        "summary_tokens": _estimate_tokens(llm_result["summary"]),
        "facts": _normalize_facts(llm_result.get("facts") or [], turns, valid_from),
        "raw_refs_days": [day.replace("-", "/")],
    }


# --------------------------------- run ------------------------------------


def _raw_files(memoria_dir: Path, day: str, device: str | None) -> list[Path]:
    """Arquivos ``device_*.jsonl`` do dia, opcionalmente de um device so'."""
    day_dir = memoria_dir / "raw" / day.replace("-", "/")
    if not day_dir.is_dir():
        return []
    if device:
        candidate = day_dir / f"device_{device}.jsonl"
        return [candidate] if candidate.is_file() else []
    return sorted(day_dir.glob("device_*.jsonl"))


def _consolidate_group(store: MemoryStore, day: str, device_id: str,
                       user_id: str, turns: list[dict], model: dict,
                       schema: dict, timeout: int) -> str:
    """Consolida um grupo; devolve ``written`` ou ``failed``.

    A decisao de pular um resumo existente mora em ``_run``, que e' quem conhece
    ``--force``; duplicar a checagem aqui faria ``--force`` nao ter efeito.
    """
    llm_result = _call_llm(model, day, device_id, user_id, turns, timeout=timeout)
    if llm_result is None:
        return "failed"

    payload = _build_payload(day, device_id, user_id, turns, llm_result, model)
    errors = validate_json_schema(payload, schema)
    if errors:
        logger.error("%s/%s: payload invalido (%s); nada gravado",
                     device_id, user_id, "; ".join(errors))
        return "failed"

    try:
        store.write_daily_summary(day, device_id, user_id, payload)
    except (ValueError, RuntimeError) as exc:
        logger.error("%s/%s: falha ao gravar (%s)", device_id, user_id, exc)
        return "failed"

    logger.info("consolidado %s/%s: %d turnos, %d fatos", device_id, user_id,
                len(turns), len(payload["facts"]))
    return "written"


def _print_summary(summary: dict) -> None:
    """Imprime o sumario no stdout, no formato do contrato."""
    print("consolidate:")
    for key, value in summary.items():
        print(f"  {key}: {value}")


def _run(args: argparse.Namespace) -> int:
    """Fluxo principal da consolidacao."""
    started = time.monotonic()
    day = _parse_day(args.day or _yesterday_utc())
    memoria_dir = Path(args.memoria_dir)
    schema_dir = Path(args.schema_dir)

    if not memoria_dir.is_dir():
        raise _Fatal(EXIT_NO_MEMORIA,
                     f"{memoria_dir} nao existe; rode scripts.init_db primeiro")

    registry = ModelRegistry(f"{args.config_dir}/models.json")
    model = _pick_model(registry, args.model)
    logger.info("consolidando %s com %s (porta %s)", day, model.get("name"),
                model.get("port"))

    if args.dry_run:
        logger.info("dry-run: LLM nao sera' chamado")
    elif not _check_llm_health(model):
        raise _Fatal(EXIT_LLM_DOWN,
                     f"modelo {model.get('name')} indisponivel em "
                     f":{model.get('port')}; o timer tentara' amanha")

    files = _raw_files(memoria_dir, day, args.device)
    if not files and args.device:
        raise _Fatal(EXIT_USAGE,
                     f"sem raw para {day} do device {args.device!r}")
    if not files:
        logger.info("sem raw para %s; nada a consolidar", day)
        _print_summary({"day": day, "model": model.get("name"), "groups_total": 0,
                        "consolidated": 0, "skipped_existing": 0, "failed": 0,
                        "total_time_s": round(time.monotonic() - started, 3)})
        return EXIT_OK

    schema = _load_schema(schema_dir) if not args.dry_run else {}
    counts = {"groups_total": 0, "consolidated": 0, "skipped_existing": 0,
              "failed": 0}
    store = None if args.dry_run else MemoryStore(str(memoria_dir), str(schema_dir))
    try:
        if store is not None:
            store.init()
        for path in files:
            device_id = path.stem.replace("device_", "", 1)
            turns = _read_turns(path)
            if not turns:
                logger.info("%s sem turnos utilizaveis; pulando", path.name)
                continue
            for user_id, group in _group_by_speaker(turns, device_id).items():
                counts["groups_total"] += 1
                if args.dry_run:
                    print(f"would consolidate: {device_id}/{user_id}: "
                          f"{len(group)} turnos")
                    continue
                if not args.force and _daily_exists(memoria_dir, day, device_id, user_id):
                    logger.info("%s/%s ja consolidado; skip", device_id, user_id)
                    counts["skipped_existing"] += 1
                    continue
                outcome = _consolidate_group(store, day, device_id, user_id,
                                             group, model, schema, args.timeout)
                if outcome == "written":
                    counts["consolidated"] += 1
                elif outcome == "skipped":
                    counts["skipped_existing"] += 1
                else:
                    counts["failed"] += 1
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                logger.debug("falha ao fechar a memoria", exc_info=True)

    _print_summary({"day": day, "model": model.get("name"),
                    "groups_total": counts["groups_total"],
                    "consolidated": counts["consolidated"],
                    "skipped_existing": counts["skipped_existing"],
                    "failed": counts["failed"],
                    "total_time_s": round(time.monotonic() - started, 3)})
    if counts["failed"]:
        logger.warning("%d grupo(s) falharam; o timer tenta de novo amanha",
                       counts["failed"])
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; devolve o exit code do contrato."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, force=True)
    try:
        args = _parse_args(argv)
        if args.verbose:
            logging.getLogger().setLevel(logging.DEBUG)
        return _run(args)
    except _Fatal as exc:
        logger.error("%s", exc.message)
        logger.debug("traceback", exc_info=True)
        return exc.code
    except KeyboardInterrupt:
        logger.warning("interrompido pelo usuario")
        return EXIT_USAGE
    except Exception as exc:
        if logger.isEnabledFor(logging.DEBUG):
            logger.exception("erro inesperado: %s", exc)
        else:
            logger.error("erro inesperado: %s (use --verbose para o traceback)", exc)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
