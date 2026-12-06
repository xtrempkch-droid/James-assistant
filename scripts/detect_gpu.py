"""Debug de GPU e budget de contexto, sem subir o Hub.

Responde "por que o modelo X esta indisponivel?" mostrando VRAM detectada,
tamanho do GGUF, bytes por token, ``n_ctx_train`` e o budget final por modelo.

Nao escreve nada e nao precisa de ``sessions.db``.

Uso::

    python3 -m scripts.detect_gpu
    python3 -m scripts.detect_gpu --json
    python3 -m scripts.detect_gpu --model-file /models/outro.gguf --cache-type q8_0
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from hub.budget import compute_bytes_per_token, compute_for_model, read_gguf_header
from hub.gpu import detect_gpus
from hub.routing import ModelRegistry

logger = logging.getLogger("scripts.detect_gpu")

DEFAULT_CONFIG_DIR = "/config"
CACHE_TYPES = ("fp16", "q8_0", "q4_0")
MB = 1024 * 1024
# Regra de ouro do GDS: o modelo nao deve passar disso da VRAM, ou o KV cache
# nao cabe e o llama-server morre no primeiro turno longo.
VRAM_RULE_PCT = 70

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_NO_GPU = 2


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = argparse.ArgumentParser(prog="detect_gpu",
                                     description="Mostra GPUs, VRAM e budget por modelo.")
    parser.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR,
                        help=f"diretorio com models.json (default {DEFAULT_CONFIG_DIR})")
    parser.add_argument("--model-file", default=None,
                        help="analisa so' este GGUF e ignora models.json")
    parser.add_argument("--cache-type", default="fp16", choices=CACHE_TYPES,
                        help="tipo do KV cache (default fp16)")
    parser.add_argument("--json", action="store_true",
                        help="saida JSON em vez de tabela")
    parser.add_argument("--verbose", action="store_true", help="habilita DEBUG")
    return parser.parse_args(argv)


def _mb(value: object) -> str:
    """Converte bytes em ``N MB`` legivel."""
    try:
        return f"{int(value) // MB} MB"
    except (TypeError, ValueError):
        return "-"


def _models_to_check(args: argparse.Namespace) -> list[dict]:
    """Lista de modelos a analisar: um GGUF solto ou o registry inteiro."""
    if args.model_file:
        return [{"name": Path(args.model_file).name, "gpu": 0,
                 "role": "standalone", "model_file": args.model_file,
                 "cache_type": args.cache_type}]

    registry = ModelRegistry(f"{args.config_dir}/models.json")
    # schema_errors/load_errors sao properties, nao metodos.
    for error in [*registry.load_errors, *registry.schema_errors]:
        logger.warning("models.json: %s", error)
    return [model for model in registry.all()
            if model.get("role") in ("llm", "stt")]


def _header_fallback(model_file: str, cache_type: str) -> dict:
    """Le o GGUF direto quando ``compute_for_model`` devolveu zeros.

    Sem GPU detectada ou com ``gpu_index`` inexistente, o budget vem zerado e o
    operador perde a unica informacao que explica o problema: o tamanho do
    modelo. Ler o header aqui nao muda ``feasible`` (que continua sendo o
    veredito de ``compute_for_model``), so' preenche o diagnostico.
    """
    try:
        header = read_gguf_header(model_file)
    except (FileNotFoundError, ValueError, OSError) as exc:
        logger.debug("header de %s ilegivel: %s", model_file, exc)
        return {}
    return {"model_size_bytes": int(header.get("file_size_bytes", 0)),
            "bytes_per_token": compute_bytes_per_token(header, cache_type),
            "n_ctx_train": int(header.get("n_ctx_train", 0))}


def _budget_rows(models: list[dict], gpus: list[dict],
                 cache_type: str) -> list[dict]:
    """Calcula o budget de cada modelo reaproveitando a deteccao de GPU."""
    rows: list[dict] = []
    for model in models:
        gpu_index = model.get("gpu")
        if not isinstance(gpu_index, int) or isinstance(gpu_index, bool):
            logger.warning("%s: gpu ausente ou invalida; pulando", model.get("name"))
            continue
        effective_cache = model.get("cache_type") or cache_type
        budget = compute_for_model(gpu_index, str(model.get("model_file") or ""),
                                   effective_cache, gpus=gpus)
        gpu = next((item for item in gpus if item.get("index") == gpu_index), {})
        if int(budget.get("model_size_bytes", 0)) <= 0:
            budget = {**budget, **_header_fallback(str(model.get("model_file") or ""),
                                                   effective_cache)}
        rows.append({
            "name": str(model.get("name")),
            "role": str(model.get("role")),
            "gpu_index": gpu_index,
            "gpu_name": str(gpu.get("name") or "?"),
            "cache_type": effective_cache,
            "model_size_bytes": int(budget.get("model_size_bytes", 0)),
            "bytes_per_token": int(budget.get("bytes_per_token", 0)),
            "n_ctx_train": int(budget.get("n_ctx_train", 0)),
            "budget_final": int(budget.get("budget_final", 0)),
            "vram_total_bytes": int(budget.get("vram_total_bytes", 0)),
            "feasible": bool(budget.get("feasible")),
        })
    return rows


def _reason(row: dict) -> str:
    """Explica em uma linha por que um modelo nao cabe."""
    if row["feasible"]:
        return ""
    if row["vram_total_bytes"] <= 0:
        return "GPU inexistente ou sem VRAM legivel"
    if row["model_size_bytes"] <= 0:
        return "GGUF ilegivel ou ausente"
    limit = row["vram_total_bytes"] * VRAM_RULE_PCT // 100
    if row["model_size_bytes"] > limit:
        return (f"modelo > {VRAM_RULE_PCT}% da VRAM "
                f"({_mb(row['model_size_bytes'])} de {_mb(limit)} disponiveis "
                f"para pesos)")
    if row["budget_final"] <= 0:
        return "KV cache nao cabe na VRAM restante"
    return "budget abaixo do minimo de 512 tokens"


def _print_human(gpus: list[dict], rows: list[dict]) -> None:
    """Tabela legivel por humano."""
    print(f"GPUs detectadas ({len(gpus)}):")
    for gpu in gpus:
        apu = " [APU/iGPU]" if gpu.get("is_apu") else ""
        print(f"  GPU {gpu.get('index')}: {gpu.get('name')} "
              f"({gpu.get('vendor')}) - {_mb(gpu.get('vram_total_bytes'))} VRAM{apu}")

    print()
    print(f"Modelos analisados ({len(rows)}):")
    if not rows:
        print("  (nenhum modelo com role=llm ou stt em models.json)")
    for row in rows:
        print(f"  {row['name']} (gpu{row['gpu_index']}, role={row['role']})")
        print(f"    modelo: {_mb(row['model_size_bytes'])} | "
              f"bytes/token: {row['bytes_per_token']} | "
              f"n_ctx_train: {row['n_ctx_train']}")
        print(f"    budget: {row['budget_final']} tokens | "
              f"KV cache ({row['cache_type']}) | "
              f"feasible: {row['feasible']}")
        reason = _reason(row)
        if reason:
            print(f"    RAZAO: {reason}")
        print()

    bad = [row for row in rows if not row["feasible"]]
    if not rows:
        print("Nada a avaliar.")
    elif bad:
        print(f"{len(bad)} de {len(rows)} modelo(s) nao cabem.")
        print("Dica: reduza o modelo, aumente a VRAM, ou use "
              "--cache-type q8_0 para dobrar o contexto.")
    else:
        print("OK: todos os modelos cabem.")


def _run(args: argparse.Namespace) -> int:
    """Fluxo principal do diagnostico."""
    gpus = detect_gpus()
    if not gpus:
        logger.error("nenhuma GPU detectada (llama-cli/nvidia-smi/rocm-smi "
                     "ausentes ou sem hardware)")
        return EXIT_NO_GPU

    if args.model_file and not Path(args.model_file).is_file():
        logger.error("--model-file nao existe: %s", args.model_file)
        return EXIT_USAGE

    models = _models_to_check(args)
    rows = _budget_rows(models, gpus, args.cache_type)

    if args.json:
        print(json.dumps({"gpus": gpus, "models": rows}, indent=2,
                         ensure_ascii=False, default=str))
        return EXIT_OK

    _print_human(gpus, rows)
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; devolve o exit code do contrato."""
    args = _parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format=LOG_FORMAT, force=True)
    try:
        return _run(args)
    except KeyboardInterrupt:
        return EXIT_USAGE
    except Exception as exc:
        if logger.isEnabledFor(logging.DEBUG):
            logger.exception("erro inesperado: %s", exc)
        else:
            logger.error("erro inesperado: %s (use --verbose para o traceback)", exc)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
