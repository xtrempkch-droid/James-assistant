"""Lanca um ``llama-server`` para a GPU pedida, com os dados de ``models.json``.

Usa ``os.execvp`` de proposito: o processo Python e' substituido pelo
llama-server, entao o PID que o systemd acompanha e' o do servidor de verdade
(sinais, cgroup e ``Restart=`` funcionam sem processo pai intermediario).

Uso::

    python3 -m scripts.run_llama --gpu 0
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

logger = logging.getLogger("scripts.run_llama")

DEFAULT_CONFIG_DIR = "/config"
DEFAULT_LLAMA_SERVER = "/usr/local/bin/llama-server"
DEFAULT_CONTEXT = 4096
# Camadas offloaded: 99 e' "todas as que existirem" para o llama.cpp.
GPU_LAYERS_ALL = "99"

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_FATAL = 1


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = argparse.ArgumentParser(prog="run_llama",
                                     description="Lanca llama-server para uma GPU.")
    parser.add_argument("--gpu", type=int, required=True,
                        help="indice da GPU (0..N), igual a models.json")
    parser.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR,
                        help=f"diretorio com models.json (default {DEFAULT_CONFIG_DIR})")
    parser.add_argument("--llama-server", default=DEFAULT_LLAMA_SERVER,
                        help=f"binario do llama-server (default {DEFAULT_LLAMA_SERVER})")
    parser.add_argument("--flash-attn", action="store_true",
                        help="passa -fa on para o llama-server (builds antigos "
                             "usam --flash-attn; exige rebuild do binario)")
    parser.add_argument("--verbose", action="store_true", help="habilita DEBUG")
    return parser.parse_args(argv)


def _load_models(config_dir: Path) -> dict:
    """Le ``models.json``; ``ValueError`` se ausente ou invalido."""
    path = config_dir / "models.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"{path}: nao foi possivel ler ({exc})") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: JSON invalido ({exc})") from None
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: esperado um objeto JSON")
    return payload


def _find_model(models: dict, gpu: int) -> dict | None:
    """Primeiro modelo ``role=llm`` da GPU pedida."""
    for model in models.get("models") or []:
        if not isinstance(model, dict):
            continue
        if model.get("gpu") == gpu and model.get("role") == "llm":
            return model
    return None


def _context_size(model: dict) -> int:
    """``context_budget_tokens`` inteiro, ou o default quando for ``AUTO``.

    ``AUTO`` significa "o Hub calcula no boot via hub.budget". Como esta unit
    sobe ANTES do Hub, o llama-server recebe um valor inicial conservador; o
    Hub depois consulta ``/props`` e ajusta o seu proprio orcamento de contexto.
    """
    value = model.get("context_budget_tokens")
    if isinstance(value, bool) or not isinstance(value, int):
        logger.debug("context_budget_tokens=%r; usando %d", value, DEFAULT_CONTEXT)
        return DEFAULT_CONTEXT
    return value


def _build_argv(model: dict, llama_server: str, flash_attn: bool) -> list[str]:
    """Monta a linha de comando do llama-server."""
    argv = [
        llama_server,
        "--model", str(model["model_file"]),
        # Loopback: nenhum device fala com o llama-server direto (GDS secao 5).
        "--host", "127.0.0.1",
        "--port", str(int(model["port"])),
        "--ctx-size", str(_context_size(model)),
        "--n-gpu-layers", GPU_LAYERS_ALL,
        # Uma GPU por instancia: nao ha' o que dividir.
        "--split-mode", "none",
    ]
    if flash_attn:
        # Builds atuais aceitam `-fa on`; builds antigas usam `--flash-attn`
        # como flag booleana. O operador escolhe pelo --flash-attn daqui.
        argv.extend(["-fa", "on"])
    return argv


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; em sucesso nao retorna (``execvp`` substitui o processo)."""
    args = _parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format=LOG_FORMAT, force=True)

    if args.gpu < 0:
        logger.error("--gpu deve ser >= 0 (recebido %d)", args.gpu)
        return EXIT_USAGE

    try:
        models = _load_models(Path(args.config_dir))
    except ValueError as exc:
        logger.error("%s", exc)
        return EXIT_FATAL

    model = _find_model(models, args.gpu)
    if model is None:
        # ExecCondition ja deveria ter skipado. Se chegamos aqui, o registry
        # mudou entre a checagem e o exec (admin editando models.json).
        logger.info("GPU %d sem modelo llm; saindo (ExecCondition deveria ter skipado)",
                    args.gpu)
        return EXIT_OK

    for key in ("model_file", "port"):
        if model.get(key) in (None, ""):
            logger.error("modelo %r sem %s em models.json", model.get("name"), key)
            return EXIT_FATAL

    execution = _build_argv(model, args.llama_server, args.flash_attn)
    logger.info("GPU %d -> %s (porta %s, ctx %s)", args.gpu, model.get("name"),
                model["port"], _context_size(model))
    logger.info("exec: %s", " ".join(execution))

    try:
        os.execvp(execution[0], execution)
    except OSError as exc:
        logger.error("falha ao executar %s: %s", execution[0], exc)
        return EXIT_FATAL
    return EXIT_OK  # inalcancavel


if __name__ == "__main__":
    sys.exit(main())
