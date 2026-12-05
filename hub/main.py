"""Entrypoint do Hub Orquestrador (bootstrap only).

Este modulo faz a subida sequencial descrita no GDS secao 14: carrega o perfil de
hardware, confere as GPUs, calcula o context budget de cada modelo do registry e
valida a particao de CPUs antes de qualquer trafego de device. Os endpoints HTTP
vivem em ``hub/api.py`` e nao sao iniciados aqui.

Uso tipico:
    python3 -m hub.main --check-only
    python3 -m hub.main --profile gpu-simples
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import time
from pathlib import Path

from hub import __version__
from hub.budget import compute_for_model
from hub.gpu import detect_gpus
from hub.schema import load_and_validate

logger = logging.getLogger(__name__)

_SCHEMAS_DIR = Path(__file__).resolve().parents[1] / "doc" / "schemas"

DEFAULT_CONFIG_DIR = "/config"
DEFAULT_PROFILES_DIR = "/config/profiles"
DEFAULT_PROFILE = "gpu-simples"

#: Codigos de saida, na ordem dos passos de validacao.
EXIT_OK = 0
EXIT_CONFIG_ERROR = 2
EXIT_GPU_UNAVAILABLE = 3
EXIT_CPU_ERROR = 4


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Define e parseia os argumentos de linha de comando."""
    parser = argparse.ArgumentParser(
        prog="hub.main",
        description="Hub Orquestrador do James-assistant (bootstrap only).",
    )
    parser.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--profiles-dir", default=DEFAULT_PROFILES_DIR)
    parser.add_argument("--profile", default=DEFAULT_PROFILE)
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Valida tudo, imprime o resumo e sai sem dormir.",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Imprime a versao do Hub e sai.",
    )
    return parser.parse_args(argv)


def _load_profile(profiles_dir: str, profile_name: str) -> tuple[dict | None, int]:
    """Carrega e valida o perfil contra ``profile.schema.json``.

    Retorna ``(profile, exit_code)``; ``exit_code`` diferente de zero indica
    falha e ``profile`` vem ``None``.
    """
    profile_path = Path(profiles_dir) / f"{profile_name}.json"
    schema_path = _SCHEMAS_DIR / "profile.schema.json"

    if not profile_path.is_file():
        logger.error("perfil nao encontrado: %s", profile_path)
        return None, EXIT_CONFIG_ERROR

    if not schema_path.is_file():
        logger.error("schema de perfil ausente: %s", schema_path)
        return None, EXIT_CONFIG_ERROR

    ok, errors = load_and_validate(str(profile_path), str(schema_path))
    if not ok:
        for error in errors:
            logger.error("perfil invalido: %s", error)
        return None, EXIT_CONFIG_ERROR

    try:
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("falha ao ler %s: %s", profile_path, exc)
        return None, EXIT_CONFIG_ERROR

    logger.info("perfil carregado: %s", profile_path)
    return profile, EXIT_OK


def _check_cpu(profile: dict) -> int:
    """Confere se os nucleos declarados cabem na maquina.

    Retorna ``EXIT_OK`` ou ``EXIT_CPU_ERROR`` (GDS: falha explicita no boot).
    """
    available = os.cpu_count() or 0
    cpu = profile.get("cpu") or {}

    declared: list[int] = []
    for key in ("system_cores", "hub_cores", "tts_cores", "llm_cpu_cores"):
        declared.extend(int(core) for core in (cpu.get(key) or []))

    if not declared:
        logger.warning("perfil nao declara nucleos de CPU; pulando validacao")
        return EXIT_OK

    highest = max(declared)
    if highest >= available:
        logger.error(
            "perfil declara nucleo %d, mas a maquina tem apenas %d (GDS secao 2)",
            highest,
            available,
        )
        return EXIT_CPU_ERROR

    logger.info("CPUs: %d nucleos, maior indice declarado %d", available, highest)
    return EXIT_OK


def _check_gpus(profile: dict) -> tuple[list[dict], int]:
    """Detecta GPUs e decide se o boot pode continuar.

    Sem GPU quando o perfil exige uma e ``reject_on_gpu_unavailable``: erro.
    Sem GPU mas permissivo: ``WARNING`` e segue com lista vazia.
    """
    gpus = detect_gpus()
    needs_gpu = bool(profile.get("gpus"))
    reject = bool(profile.get("reject_on_gpu_unavailable"))

    if needs_gpu and not gpus:
        if reject:
            logger.error(
                "perfil %r exige GPU e nenhuma foi detectada (reject_on_gpu_unavailable=true)",
                profile.get("name"),
            )
            return [], EXIT_GPU_UNAVAILABLE
        logger.warning(
            "perfil %r exige GPU, nenhuma detectada; seguindo por reject_on_gpu_unavailable=false",
            profile.get("name"),
        )
        return [], EXIT_OK

    logger.info("GPUs detectadas: %d", len(gpus))
    return gpus, EXIT_OK


def _load_models(config_dir: str) -> tuple[list[dict], int]:
    """Le ``models.json`` e devolve ``(modelos, exit_code)``.

    Sem registry o Hub nao tem o que rotear, entao arquivo ausente ou invalido
    e falha de configuracao (``EXIT_CONFIG_ERROR``), nunca um sucesso silencioso.
    """
    models_path = Path(config_dir) / "models.json"
    try:
        payload = json.loads(models_path.read_text(encoding="utf-8"))
    except OSError as exc:
        logger.error("nao foi possivel ler %s: %s", models_path, exc)
        return [], EXIT_CONFIG_ERROR
    except json.JSONDecodeError as exc:
        logger.error("JSON invalido em %s: %s", models_path, exc)
        return [], EXIT_CONFIG_ERROR

    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        logger.error("%s: campo 'models' ausente ou invalido", models_path)
        return [], EXIT_CONFIG_ERROR

    valid = [model for model in models if isinstance(model, dict)]
    logger.info("registry carregado: %d modelo(s) em %s", len(valid), models_path)
    return valid, EXIT_OK


def _evaluate_models(
    models: list[dict],
    profile: dict,
    gpus: list[dict],
) -> tuple[list[dict], list[dict]]:
    """Calcula o budget de cada modelo e separa disponiveis de indisponiveis.

    A lista de GPUs ja detectada no boot e repassada a ``compute_for_model``
    para que a deteccao aconteca uma unica vez (e nao uma por modelo).
    Modelo infactivel nao derruba o Hub: apenas fica de fora do roteamento
    (``unavailable``), que e o comportamento descrito no GDS.
    """
    available: list[dict] = []
    unavailable: list[dict] = []
    reject = bool(profile.get("reject_on_gpu_unavailable"))

    for model in models:
        name = str(model.get("name", "?"))
        gpu_index = model.get("gpu")

        if not isinstance(gpu_index, int):
            logger.warning("modelo %s sem 'gpu' valido; marcado como indisponivel", name)
            unavailable.append({"name": name, "budget": 0, "reason": "sem gpu declarada"})
            continue

        result = compute_for_model(
            int(gpu_index),
            str(model.get("model_file", "")),
            str(model.get("cache_type", "fp16")),
            gpus=gpus,
        )
        entry = {
            "name": name,
            "gpu_index": gpu_index,
            "budget": int(result.get("budget_final", 0)),
            "feasible": bool(result.get("feasible")),
        }

        if entry["feasible"]:
            available.append(entry)
            continue

        if reject:
            logger.warning(
                "modelo %s indisponivel: budget=%d em GPU %s",
                name,
                entry["budget"],
                gpu_index,
            )
        else:
            logger.info(
                "modelo %s sem budget utilizavel (%d); segue como indisponivel",
                name,
                entry["budget"],
            )
        unavailable.append(entry)

    return available, unavailable


def _print_summary(
    profile: dict,
    gpus: list[dict],
    available: list[dict],
    unavailable: list[dict],
    check_only: bool,
) -> None:
    """Imprime o sumario de estado do boot."""
    cpu = profile.get("cpu") or {}
    usable_gpus = sum(1 for gpu in gpus if not gpu.get("is_apu"))

    print(f"Profile: {profile.get('name')}")
    print(
        f"CPUs: {os.cpu_count() or 0} nucleos, partição "
        f"system={cpu.get('system_cores')}, hub={cpu.get('hub_cores')}, "
        f"tts={cpu.get('tts_cores')}"
    )
    print(f"GPUs: {len(gpus)} encontradas ({usable_gpus} utilizaveis)")
    print("Modelos:")
    for entry in available:
        print(
            f"  {entry['name']} (gpu{entry['gpu_index']}) -> "
            f"budget={entry['budget']} tokens, feasible={entry['feasible']}"
        )
    for entry in unavailable:
        budget = entry.get("budget", 0)
        feasible = entry.get("feasible", False)
        print(
            f"  {entry['name']} (gpu{entry.get('gpu_index', '?')}) -> "
            f"budget={budget} tokens, feasible={feasible} [indisponivel]"
        )
    print(f"Modo: {'check-only' if check_only else 'normal'}")


def _install_signal_handlers() -> None:
    """Faz SIGTERM/SIGINT encerrarem limpo com exit code 0."""

    def _handler(signum: int, _frame: object) -> None:
        logger.info("recebido sinal %d; encerrando", signum)
        sys.exit(EXIT_OK)

    signal.signal(signal.SIGTERM, _handler)
    signal.signal(signal.SIGINT, _handler)


def _sleep_forever() -> None:
    """Mantem o processo vivo ate um sinal (modo normal)."""
    logger.info("hub em modo bootstrap; aguardando sinal")
    while True:
        time.sleep(1)


def main(argv: list[str] | None = None) -> int:
    """Executa o bootstrap do Hub e retorna o exit code do processo."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    args = _parse_args(argv)

    if args.version:
        print(__version__)
        return EXIT_OK

    logger.info("James-assistant Hub v%s", __version__)

    profile, exit_code = _load_profile(args.profiles_dir, args.profile)
    if profile is None:
        return exit_code

    exit_code = _check_cpu(profile)
    if exit_code != EXIT_OK:
        return exit_code

    gpus, exit_code = _check_gpus(profile)
    if exit_code != EXIT_OK:
        return exit_code

    models, exit_code = _load_models(args.config_dir)
    if exit_code != EXIT_OK:
        return exit_code

    available, unavailable = _evaluate_models(models, profile, gpus)

    _print_summary(profile, gpus, available, unavailable, args.check_only)

    if args.check_only:
        return EXIT_OK

    _install_signal_handlers()
    _sleep_forever()
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
