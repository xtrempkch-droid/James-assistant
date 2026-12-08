#!/usr/bin/env python3
"""Instala componentes externos pedidos pelo painel. **Roda como root.**

O painel (``admin.service``, usuario ``hub``) nao tem privilegio para instalar
nada. Ele grava um pedido em ``/var/lib/hub/components/requests/<id>.request`` e
``james-installer.path`` dispara ``james-installer.service``, que executa este
script. A separacao e' proposital: o processo que fala com a rede nunca ganha
root.

Instalacao 100% offline: o pacote vem de ``packages/<id>/`` no repositorio
instalado (``/opt/james-assistant/packages``), de um pendrive ou de uma copia por
``scp``. Nada e' baixado.

Uso::

    install_component.py --all-pending          # chamado pela unit do systemd
    install_component.py --component kokoro     # instalacao manual de um so'
    install_component.py --status               # o que esta' instalado
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from hub.components import (COMPONENTS, DEFAULT_PACKAGES_DIR, DEFAULT_STATE_DIR,
                            REQUEST_TTL_S, STATE_FAILED, STATE_INSTALLED,
                            Component, ComponentManager, get_component)

logger = logging.getLogger("scripts.install_component")

BIN_DIR = Path("/usr/local/bin")
MODELS_DIR = Path("/models")
CACHE_DIR = Path("/var/cache/kokoro")
OWNER = "hub:hub"
# Depois de instalar o Kokoro, os audios das saudacoes precisam ser gerados. A
# unit faz isso e e' idempotente (so' sintetiza o que falta).

LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"


def _log(message: str) -> None:
    """Loga em stdout; a unit redireciona para o arquivo de log."""
    logger.info(message)


def _run(command: list[str], check: bool = True) -> subprocess.CompletedProcess:
    """Executa um comando sem shell e devolve o resultado."""
    _log("+ " + " ".join(command))
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.stdout.strip():
        _log(result.stdout.strip())
    if result.stderr.strip():
        _log(result.stderr.strip())
    if check and result.returncode != 0:
        raise RuntimeError(f"comando falhou ({result.returncode}): {' '.join(command)}")
    return result


def _copy(src: Path, dst: Path, mode: int = 0o644) -> None:
    """Copia ``src`` para ``dst`` aplicando dono e modo.

    Copia para um temporario e renomeia: uma interrupcao no meio nao deixa um
    binario truncado em ``/usr/local/bin``.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".installing")
    shutil.copyfile(src, tmp)
    os.chmod(tmp, mode)
    os.replace(tmp, dst)
    _log(f"  {src} -> {dst} ({mode:o})")


def _chown(path: Path) -> None:
    """Aplica ``hub:hub`` quando o usuario existe (tolera ausencia)."""
    result = subprocess.run(["chown", "-R", OWNER, str(path)],
                            capture_output=True, text=True, check=False)
    if result.returncode != 0:
        _log(f"  aviso: nao consegui aplicar {OWNER} em {path}: "
             f"{result.stderr.strip()}")


def _wait_health(url: str, timeout_s: float) -> bool:
    """Espera o servico responder 2xx em ``url``."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2.0) as response:
                if 200 <= int(response.status) < 300:
                    return True
        except (urllib.error.URLError, OSError, ValueError):
            pass
        time.sleep(1.0)
    return False


# ---------------------- controle de servico (2 bases) ---------------------
# A mesma instalacao roda em Debian/Ubuntu (systemd) e Alpine (openrc). Ate'
# aqui o script chamava `systemctl` direto: no Alpine isso estoura
# FileNotFoundError e a instalacao "falha" sem que nada esteja errado com o
# pacote. As funcoes abaixo escondem a diferenca.


def _have(command: str) -> bool:
    """``True`` quando o executavel existe no PATH."""
    return shutil.which(command) is not None


def _service_base(unit: str) -> str:
    """Nome sem o sufixo ``.service`` (openrc nao usa sufixo)."""
    return unit[:-len(".service")] if unit.endswith(".service") else unit


def service_reload() -> None:
    """Recarrega as definicoes de servico, quando a base souber fazer isso."""
    if _have("systemctl"):
        _run(["systemctl", "daemon-reload"], check=False)


def service_enable_start(unit: str, check: bool = True) -> None:
    """Habilita no boot e inicia agora, na base que estiver presente."""
    if _have("systemctl"):
        _run(["systemctl", "enable", "--now", unit], check=check)
        return
    if _have("rc-update") and _have("rc-service"):
        name = _service_base(unit)
        _run(["rc-update", "add", name, "default"], check=False)
        _run(["rc-service", name, "restart"], check=check)
        return
    raise RuntimeError(
        f"nao encontrei systemctl nem rc-service para controlar {unit}; "
        "inicie o servico a mao depois da instalacao")


def service_start(unit: str, check: bool = True) -> None:
    """Inicia agora, sem mexer no boot."""
    if _have("systemctl"):
        _run(["systemctl", "start", unit], check=check)
        return
    if _have("rc-service"):
        _run(["rc-service", _service_base(unit), "restart"], check=check)
        return
    raise RuntimeError(f"nao encontrei systemctl nem rc-service para {unit}")


# --------------------------- instaladores ---------------------------------


def install_kokoro(bundle: Path) -> None:
    """Instala o Kokoro-82M a partir de ``bundle``."""
    binary = bundle / "kokoro-server"
    if not binary.is_file():
        # Aceita o nome com sufixo de arquitetura, comum em releases.
        alternatives = list(bundle.glob("kokoro-server*"))
        if not alternatives:
            raise RuntimeError(f"{bundle}: kokoro-server nao encontrado")
        binary = alternatives[0]
    _copy(binary, BIN_DIR / "kokoro-server", mode=0o755)

    models_src = bundle / "models"
    if not models_src.is_dir():
        models_src = bundle / "voices"
    if not models_src.is_dir():
        raise RuntimeError(f"{bundle}: pasta de modelos (models/ ou voices/) "
                           "nao encontrada")
    destination = MODELS_DIR / "kokoro"
    destination.mkdir(parents=True, exist_ok=True)
    for source in sorted(models_src.iterdir()):
        if source.is_file():
            _copy(source, destination / source.name)
    _log(f"  modelos em {destination}: "
         f"{len(list(destination.iterdir()))} arquivo(s)")

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _chown(CACHE_DIR)

    service_reload()
    service_enable_start("kokoro.service")
    if not _wait_health("http://127.0.0.1:8880/health", 60.0):
        raise RuntimeError("o Kokoro subiu mas nao respondeu em "
                           "http://127.0.0.1:8880/health em 60 s; veja o log do "
                           "servico (journalctl -u kokoro.service ou "
                           "/var/log/kokoro.log no Alpine)")

    # Sem os audios prontos o assistente fica mudo mesmo com o TTS de pe'.
    # Chamamos o script direto em vez de uma unit: no Alpine nao existe
    # prerender-greetings.service, e o script funciona igual nas duas bases.
    _log("gerando os audios das saudacoes (pode levar alguns minutos)")
    _run([sys.executable, str(_REPO_ROOT / "scripts" / "prerender_greetings.py"),
          "--config", str(Path("/config/greetings.yaml"))], check=False)


def install_llama(bundle: Path) -> None:
    """Instala o ``llama-server`` a partir de ``bundle``."""
    binary = bundle / "llama-server"
    if not binary.is_file():
        alternatives = list(bundle.glob("llama-server*"))
        if not alternatives:
            raise RuntimeError(f"{bundle}: llama-server nao encontrado")
        binary = alternatives[0]
    _copy(binary, BIN_DIR / "llama-server", mode=0o755)
    service_reload()
    _log("llama-server instalado. O modelo .gguf vai em /models; veja o README.")


def install_wakeword(bundle: Path) -> None:
    """Instala o ``sherpa-onnx-wake`` e o modelo acustico."""
    binary = bundle / "sherpa-onnx-wake"
    if not binary.is_file():
        alternatives = list(bundle.glob("sherpa-onnx-wake*"))
        if not alternatives:
            raise RuntimeError(f"{bundle}: sherpa-onnx-wake nao encontrado")
        binary = alternatives[0]
    _copy(binary, BIN_DIR / "sherpa-onnx-wake", mode=0o755)

    model = bundle / "wakeword_pt.onnx"
    if not model.is_file():
        alternatives = list(bundle.glob("*.onnx"))
        if not alternatives:
            raise RuntimeError(f"{bundle}: modelo .onnx nao encontrado")
        model = alternatives[0]
    _copy(model, MODELS_DIR / "wakeword_pt.onnx")

    service_reload()
    service_enable_start("wake-word.service", check=False)


INSTALLERS = {"kokoro": install_kokoro,
              "llama": install_llama,
              "wakeword": install_wakeword}


# ----------------------------- orquestracao -------------------------------


def _write_status(state_dir: Path, component_id: str, state: str,
                  message: str, by: str) -> None:
    """Grava o resultado para o painel ler."""
    state_dir.mkdir(parents=True, exist_ok=True)
    payload = {"component_id": component_id, "state": state, "message": message,
               "requested_by": by, "finished_ts": time.time()}
    path = state_dir / f"{component_id}.json"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def install_one(component: Component, bundle: Path, by: str,
                state_dir: Path) -> bool:
    """Executa o instalador de ``component``; devolve ``True`` no sucesso.

    Enquanto roda, um handler extra grava o log daquele componente em
    ``<state_dir>/<id>.log``. O systemd ja' captura tudo em ``installer.log``,
    mas o painel mostra o log de um componente especifico -- e ler 3000 linhas
    de Kokoro+llama+wake word misturadas nao ajudaria quem esta' depurando.
    """
    _log(f"=== instalando {component.name} a partir de {bundle} ===")
    state_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(state_dir / f"{component.component_id}.log",
                                  encoding="utf-8")
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    installer = INSTALLERS.get(component.component_id)
    try:
        if installer is None:
            raise RuntimeError(f"sem instalador para {component.component_id}")
        installer(bundle)
    except Exception as exc:
        _log(f"FALHOU: {exc}")
        _write_status(state_dir, component.component_id, STATE_FAILED, str(exc), by)
        return False
    else:
        _log(f"=== {component.name} instalado ===")
        _write_status(state_dir, component.component_id, STATE_INSTALLED,
                      "instalado com sucesso", by)
        return True
    finally:
        logger.setLevel(previous_level)
        logger.removeHandler(handler)
        handler.close()


def process_requests(state_dir: Path) -> int:
    """Processa todos os pedidos pendentes; devolve quantos falharam."""
    requests_dir = state_dir / "requests"
    if not requests_dir.is_dir():
        _log(f"{requests_dir} nao existe; nada a fazer")
        return 0

    failures = 0
    for request_path in sorted(requests_dir.glob("*.request")):
        component_id = request_path.stem
        try:
            request = json.loads(request_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            _log(f"{request_path}: ilegivel ({exc}); descartado")
            request_path.unlink(missing_ok=True)
            continue

        # Pedido velho (a unit ficou parada) e' descartado: instalar agora
        # surpreenderia quem pediu ha horas.
        try:
            age = time.time() - request_path.stat().st_mtime
        except OSError:
            age = 0.0
        if age > REQUEST_TTL_S:
            _log(f"{component_id}: pedido de {age:.0f}s atras expirou")
            request_path.unlink(missing_ok=True)
            continue

        try:
            component = get_component(component_id)
        except KeyError as exc:
            _log(str(exc.args[0]))
            request_path.unlink(missing_ok=True)
            continue

        # O pacote registrado no pedido pode ter sido desmontado (pendrive
        # removido) entre o pedido e a execucao; nesse caso procuramos de novo.
        bundle = Path(str(request.get("bundle") or ""))
        if not bundle.is_dir():
            found = ComponentManager(state_dir).find_bundle(component)
            if found is None:
                _log(f"{component_id}: pacote desapareceu; pedido cancelado")
                _write_status(state_dir, component_id, STATE_FAILED,
                              "pacote local nao encontrado",
                              str(request.get("requested_by")))
                request_path.unlink(missing_ok=True)
                failures += 1
                continue
            bundle = found

        if not install_one(component, bundle, str(request.get("requested_by") or "?"),
                           state_dir):
            failures += 1
        request_path.unlink(missing_ok=True)
    return failures


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = argparse.ArgumentParser(prog="install_component",
                                     description="Instala componentes externos.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--all-pending", action="store_true",
                       help="processa todos os pedidos do painel (usado pela unit)")
    group.add_argument("--component", choices=sorted(INSTALLERS),
                       help="instala um componente agora, sem esperar pedido")
    group.add_argument("--status", action="store_true",
                       help="mostra o estado dos componentes")
    parser.add_argument("--bundle", default=None,
                        help="pasta do pacote (default: procura em "
                             f"{DEFAULT_PACKAGES_DIR})")
    parser.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; 0 tudo certo, 1 alguma instalacao falhou, 2 erro de uso."""
    args = _parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format=LOG_FORMAT, force=True)
    state_dir = Path(args.state_dir)
    manager = ComponentManager(state_dir=state_dir)

    if args.status:
        for status in manager.all_status():
            print(f"{status.component_id:10s} {status.state:10s} {status.detail}")
        return 0

    if os.geteuid() != 0:
        logger.error("este script precisa de root (roda como james-installer.service)")
        return 2

    if args.all_pending:
        failures = process_requests(state_dir)
        return 0 if failures == 0 else 1

    component = get_component(args.component)
    bundle = Path(args.bundle) if args.bundle else manager.find_bundle(component)
    if bundle is None or not bundle.is_dir():
        logger.error("pacote do %s nao encontrado. %s", component.name,
                     component.bundle_hint)
        return 2
    return 0 if install_one(component, bundle, "manual", state_dir) else 1


if __name__ == "__main__":
    sys.exit(main())
