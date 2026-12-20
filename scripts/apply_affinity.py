"""Escreve os drop-ins de CPUAffinity para o hardware onde o sistema roda.

O `CPUAffinity=` nao pode ser fixado no arquivo da unit: o valor correto
depende do perfil **e** da quantidade de CPUs da maquina. Uma imagem gerada
num host de 28 nucleos e instalada num alvo de 2 nucleos faria o systemd
recusar TODOS os servicos com::

    status=215/CPUAFFINITY
    Failed to set up CPU affinity: Invalid argument

Por isso a unit nao declara afinidade e este script roda no boot
(``james-affinity.service``), no hardware real.

Regras:
  * perfil com nucleos que existem na maquina -> usa o perfil
  * perfil com nucleos que nao existem      -> redistribui por modulo
  * sem perfil legivel                      -> limpa a afinidade (CPUAffinity=)

Redistribuir (e nao limpar) preserva o isolamento relativo do GDS: com 2 CPUs
e perfil [4, 5] para o TTS, o TTS fica em [0, 1] - separado do Hub sempre que
possivel - em vez de perder o pinning inteiro.

Uso::

    python3 -m scripts.apply_affinity --dry-run
    sudo python3 -m scripts.apply_affinity --reload

Exit codes: 0 ok | 1 uso invalido | 2 perfil ausente/invalido.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import logging

logger = logging.getLogger("scripts.apply_affinity")

DEFAULT_CONFIG_DIR = "/config"
DEFAULT_UNITS_DIR = "/etc/systemd/system"
DEFAULT_PROFILE_FILE = "/etc/hub/profile"
DEFAULT_PROFILE = "gpu-simples"

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_CONFIG = 2

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# unit -> chave do perfil (cpu.<chave>)
UNIT_CORE_KEYS = {
    "hub": "hub_cores",
    "consolidate": "hub_cores",
    "prerender-greetings": "hub_cores",
    "retention": "hub_cores",
    "wake-word": "hub_cores",
    "voice-loop": "hub_cores",
    "whisper-stt": "hub_cores",
    "admin": "system_cores",
    "kokoro": "tts_cores",
}

DROPIN_DIR_SUFFIX = ".service.d"
DROPIN_NAME = "10-affinity.conf"


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = argparse.ArgumentParser(
        prog="apply_affinity",
        description="Escreve drop-ins de CPUAffinity conforme o hardware real.",
    )
    parser.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--units-dir", default=DEFAULT_UNITS_DIR)
    parser.add_argument("--profile-file", default=DEFAULT_PROFILE_FILE,
                        help=f"arquivo com o perfil instalado (default {DEFAULT_PROFILE_FILE})")
    parser.add_argument("--profile", default=None,
                        help="forca um perfil em vez de ler --profile-file")
    parser.add_argument("--dry-run", action="store_true",
                        help="mostra o que faria, sem escrever")
    parser.add_argument("--reload", action="store_true",
                        help="roda `systemctl daemon-reload` ao terminar")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(argv)


def _read_profile_name(path: Path, explicit: str | None) -> str:
    """Nome do perfil instalado: ``--profile`` ou o conteudo do arquivo."""
    if explicit:
        return explicit
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        logger.warning("%s ilegivel; assumindo %s", path, DEFAULT_PROFILE)
        return DEFAULT_PROFILE
    return value or DEFAULT_PROFILE


def _load_profile(config_dir: Path, name: str) -> dict:
    """Le ``<config-dir>/profiles/<nome>.json``."""
    path = config_dir / "profiles" / f"{name}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"perfil ilegivel {path}: {exc}") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"perfil invalido {path}: {exc}") from None
    if not isinstance(payload, dict):
        raise ValueError(f"perfil deve ser um objeto JSON: {path}")
    return payload


def _fit(cores: list[int], ncpu: int) -> list[int]:
    """Ajusta uma lista de nucleos a maquina de ``ncpu`` CPUs.

    Nucleos validos passam intactos. Os que nao existem sao redistribuidos por
    modulo, o que mantem o *espalhamento* do perfil (dois nucleos continuam
    sendo dois nucleos) e nunca devolve um valor que o systemd recuse.
    """
    if ncpu <= 0:
        ncpu = 1
    if not cores:
        return []
    if all(0 <= c < ncpu for c in cores):
        return cores
    fitted = []
    for core in cores:
        candidate = core % ncpu
        if candidate not in fitted:
            fitted.append(candidate)
    return fitted or [0]


def _plan(profile: dict, ncpu: int) -> dict[str, list[int]]:
    """Mapeia unit -> lista final de nucleos (ja' ajustada a ``ncpu``)."""
    cpu = profile.get("cpu") or {}
    if not isinstance(cpu, dict):
        cpu = {}

    plan: dict[str, list[int]] = {}
    for unit, key in UNIT_CORE_KEYS.items():
        raw = cpu.get(key)
        if not isinstance(raw, list) or not raw:
            continue
        try:
            cores = [int(c) for c in raw]
        except (TypeError, ValueError):
            logger.warning("%s: %s nao e' lista de inteiros (%r); ignorando",
                           unit, key, raw)
            continue
        plan[unit] = _fit(cores, ncpu)
    return plan


def _render(unit: str, cores: list[int], ncpu: int, profile_name: str,
            original: list[int]) -> str:
    """Conteudo do drop-in, com o motivo registrado em comentario."""
    if cores == original:
        return (
            f"# Gerado por scripts/apply_affinity.py (perfil {profile_name}).\n"
            f"# {ncpu} CPU(s) detectada(s); nucleos do perfil existem.\n"
            "[Service]\n"
            f"CPUAffinity={' '.join(str(c) for c in cores)}\n"
        )
    return (
        f"# Gerado por scripts/apply_affinity.py (perfil {profile_name}).\n"
        f"# O perfil pede {original}, mas esta maquina tem {ncpu} CPU(s).\n"
        f"# Redistribuido por modulo para {cores}: um valor inexistente faria\n"
        f"# o systemd recusar o start com status=215/CPUAFFINITY.\n"
        "[Service]\n"
        f"CPUAffinity={' '.join(str(c) for c in cores)}\n"
    )


def _write_dropin(units_dir: Path, unit: str, body: str, dry_run: bool) -> bool:
    """Escreve o drop-in; devolve ``True`` quando o conteudo mudou."""
    path = units_dir / f"{unit}{DROPIN_DIR_SUFFIX}" / DROPIN_NAME
    try:
        current = path.read_text(encoding="utf-8")
    except OSError:
        current = ""
    if current == body:
        logger.info("%s: ja' atualizado", path)
        return False
    if dry_run:
        logger.info("[dry-run] escreveria %s", path)
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    os.chmod(path, 0o644)
    logger.info("%s: escrito", path)
    return True


def _daemon_reload(units_dir: Path) -> None:
    """Recarrega o systemd, se ele estiver rodando nesta maquina."""
    if units_dir != Path(DEFAULT_UNITS_DIR):
        logger.info("--units-dir alternativo: nao recarrego o systemd")
        return
    try:
        result = subprocess.run(["systemctl", "daemon-reload"],
                                capture_output=True, text=True, check=False)
    except FileNotFoundError:
        logger.info("systemctl ausente; nada a recarregar")
        return
    if result.returncode != 0:
        logger.warning("daemon-reload falhou (rc=%d): %s",
                       result.returncode, result.stderr.strip())
        return
    logger.info("systemctl daemon-reload concluido")


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; devolve o exit code do contrato."""
    args = _parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format=LOG_FORMAT, force=True)

    config_dir = Path(args.config_dir)
    units_dir = Path(args.units_dir)
    profile_name = _read_profile_name(Path(args.profile_file), args.profile)

    try:
        profile = _load_profile(config_dir, profile_name)
    except ValueError as exc:
        # Sem perfil, o mais seguro e' LIMPAR qualquer afinidade que exista de
        # uma instalacao anterior: melhor sem pinning do que com um pinning
        # que impede o servico de subir.
        logger.error("%s", exc)
        logger.warning("limpando CPUAffinity de qualquer drop-in existente")
        for unit in UNIT_CORE_KEYS:
            _write_dropin(units_dir, unit,
                          "# Perfil ausente: sem pinning de CPU.\n[Service]\nCPUAffinity=\n",
                          args.dry_run)
        if args.reload and not args.dry_run:
            _daemon_reload(units_dir)
        return EXIT_CONFIG

    cpu = profile.get("cpu") or {}
    ncpu = os.cpu_count() or 1
    logger.info("perfil %s | %d CPU(s) nesta maquina", profile_name, ncpu)

    plan = _plan(profile, ncpu)
    if not plan:
        logger.warning("o perfil nao declara nucleos; nada a escrever")
        return EXIT_OK

    changed = False
    for unit, cores in plan.items():
        key = UNIT_CORE_KEYS[unit]
        original = [int(c) for c in cpu.get(key) or []]
        body = _render(unit, cores, ncpu, profile_name, original)
        if _write_dropin(units_dir, unit, body, args.dry_run):
            changed = True
        if cores != original:
            logger.warning("%s: perfil pede %s, usando %s (%d CPUs)",
                           unit, original, cores, ncpu)

    # Um drop-in antigo de uma unit que o perfil atual nao usa mais ficaria
    # valendo para sempre; remove para o estado refletir o perfil.
    for unit in UNIT_CORE_KEYS:
        if unit in plan:
            continue
        stale = units_dir / f"{unit}{DROPIN_DIR_SUFFIX}" / DROPIN_NAME
        if stale.exists():
            if args.dry_run:
                logger.info("[dry-run] removeria %s", stale)
            else:
                stale.unlink()
                logger.info("%s: removido (perfil nao usa esta unit)", stale)
            changed = True

    if args.reload and not args.dry_run and changed:
        _daemon_reload(units_dir)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
