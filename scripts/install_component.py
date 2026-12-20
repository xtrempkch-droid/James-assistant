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
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
import time
import urllib.error
import urllib.request
from pathlib import Path

# O `install.sh` **copia** este arquivo para /usr/local/bin, entao
# `Path(__file__).parent.parent` daria /usr/local e `import hub` falharia com
# "No module named 'hub'". Procura um diretorio que realmente contenha o Hub.
def _find_repo_root() -> Path:
    candidates = [
        Path(os.environ.get("JAMES_REPO", "") or "/nonexistent"),
        Path(__file__).resolve().parent.parent,
        Path("/opt/james-assistant"),
    ]
    for candidate in candidates:
        if (candidate / "hub" / "components.py").is_file():
            return candidate
    return Path(__file__).resolve().parent.parent


_REPO_ROOT = _find_repo_root()
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from hub.components import (COMPONENTS, DEFAULT_PACKAGES_DIR, DEFAULT_STATE_DIR,
                            REQUEST_TTL_S, STATE_FAILED, STATE_INSTALLED,
                            Component, ComponentManager, get_component,
                            libc_flavour, python_env_problem)

logger = logging.getLogger("scripts.install_component")

BIN_DIR = Path("/usr/local/bin")
MODELS_DIR = Path("/models")
CACHE_DIR = Path("/var/cache/kokoro")
KOKORO_MODELS_DIR = Path("/models/kokoro")
# Pacote Python que o servidor da voz importa. Instalado aqui porque o servico
# roda com o python do sistema; numa maquina offline use --wheelhouse.
KOKORO_PY_PACKAGE = "kokoro-onnx"
KOKORO_MIN_PYTHON = (3, 10)
SERVER_SOURCE = _REPO_ROOT / "scripts" / "kokoro_server.py"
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


def service_restart(unit: str, check: bool = True) -> None:
    """Reinicia para valer o que mudou no disco (modelo, configuracao)."""
    if _have("systemctl"):
        _run(["systemctl", "restart", unit], check=check)
        return
    if _have("rc-service"):
        _run(["rc-service", _service_base(unit), "restart"], check=check)
        return
    raise RuntimeError(f"nao encontrei systemctl nem rc-service para {unit}")


# --------------------------- instaladores ---------------------------------


def _python_ok() -> tuple[bool, str]:
    """Confere se o python do sistema roda o servidor da voz."""
    if sys.version_info < KOKORO_MIN_PYTHON:
        return False, ("python %d.%d e' antigo demais: kokoro-onnx exige numpy>=2, "
                       "que nao existe antes do %d.%d"
                       % (*sys.version_info[:2], *KOKORO_MIN_PYTHON))
    return True, ""


def _kokoro_importable() -> bool:
    """``True`` quando a biblioteca da voz ja' pode ser importada."""
    result = subprocess.run([sys.executable, "-c", "import kokoro_onnx"],
                            capture_output=True, text=True, check=False)
    return result.returncode == 0


def _install_kokoro_package(wheelhouse: Path | None) -> None:
    """Instala ``kokoro-onnx`` (online) ou a partir de uma pasta de wheels."""
    ok, reason = _python_ok()
    if not ok:
        raise RuntimeError(reason)
    # Sem wheelhouse o unico caminho e' pip pela rede. Em musl nem existe wheel,
    # entao avisar antes evita 44 s de tentativas e um erro confuso.
    blocked = python_env_problem() if wheelhouse is None else None
    if blocked:
        raise RuntimeError(blocked)
    if _kokoro_importable():
        _log(f"  {KOKORO_PY_PACKAGE} ja' instalado")
        return

    command = [sys.executable, "-m", "pip", "install", "--no-input",
               KOKORO_PY_PACKAGE]
    if wheelhouse is not None:
        if not wheelhouse.is_dir():
            raise RuntimeError(f"{wheelhouse}: pasta de wheels nao existe")
        command += ["--no-index", "--find-links", str(wheelhouse)]
        _log(f"  instalando {KOKORO_PY_PACKAGE} de {wheelhouse} (offline)")
    else:
        _log(f"  instalando {KOKORO_PY_PACKAGE} do indice Python (precisa de internet)")

    # PEP 668 (Debian/Ubuntu recentes) recusa pip no python do sistema sem
    # esta flag; sem ela a instalacao falha com "externally-managed-environment".
    result = subprocess.run(command + ["--break-system-packages"],
                            capture_output=True, text=True, check=False)
    if result.returncode != 0 and "unrecognized arguments" in result.stderr:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(
            f"nao consegui instalar {KOKORO_PY_PACKAGE}: {result.stderr.strip()[:400]}\n"
            "Numa maquina sem internet, baixe os wheels em outra maquina e rode:\n"
            f"  install_component.py --component kokoro --wheelhouse /caminho/dos/wheels")
    if not _kokoro_importable():
        raise RuntimeError(f"{KOKORO_PY_PACKAGE} instalado mas nao importa")
    _log(f"  {KOKORO_PY_PACKAGE} instalado")


def _collect_kokoro_models(bundle: Path | None, downloaded: list[Path]) -> list[Path]:
    """Descobre os arquivos de modelo, da pasta do pacote ou dos downloads."""
    found: list[Path] = []
    if bundle is not None:
        for sub in ("models", "voices", ""):
            directory = bundle / sub if sub else bundle
            if not directory.is_dir():
                continue
            found.extend(sorted(path for path in directory.iterdir()
                                if path.is_file()
                                and path.suffix in (".onnx", ".bin")))
    # Modelos copiados a mao para /models/kokoro (scp/pendrive) tambem contam:
    # a mensagem de erro do proprio instalador manda copiar para ca'.
    if KOKORO_MODELS_DIR.is_dir():
        found.extend(sorted(path for path in KOKORO_MODELS_DIR.iterdir()
                            if path.is_file()
                            and path.suffix in (".onnx", ".bin")))
    found.extend(path for path in downloaded if path.is_file())
    # Um .onnx (modelo) e um .bin (vozes) sao o minimo para falar.
    unique: dict[str, Path] = {}
    for path in found:
        unique.setdefault(path.name, path)
    return list(unique.values())


def install_kokoro(bundle: Path | None, downloaded: list[Path] | None = None,
                   wheelhouse: Path | None = None) -> None:
    """Instala a voz: servidor (do repositorio), modelos e dependencia Python.

    O servidor **nao** e' baixado: e' o ``scripts/kokoro_server.py`` deste
    repositorio, porque o projeto de referencia distribui so' os modelos ONNX e
    uma biblioteca, nunca um executavel pronto.
    """
    if not SERVER_SOURCE.is_file():
        raise RuntimeError(f"{SERVER_SOURCE}: servidor da voz ausente no repositorio")
    _copy(SERVER_SOURCE, BIN_DIR / "kokoro-server", mode=0o755)

    models = _collect_kokoro_models(bundle, downloaded or [])
    has_model = any(path.suffix == ".onnx" for path in models)
    has_voices = any(path.suffix == ".bin" for path in models)
    if not (has_model and has_voices):
        raise RuntimeError(
            "faltam os modelos da voz (precisa de um .onnx e um .bin). "
            "Use o botao 'Instalar' do painel ou copie para "
            f"{KOKORO_MODELS_DIR}/")

    KOKORO_MODELS_DIR.mkdir(parents=True, exist_ok=True)
    for source in models:
        target = KOKORO_MODELS_DIR / source.name
        try:
            same = source.resolve() == target.resolve()
        except OSError:
            same = False
        if not same:
            _copy(source, target)
    _log(f"  modelos em {KOKORO_MODELS_DIR}: "
         f"{len(list(KOKORO_MODELS_DIR.iterdir()))} arquivo(s)")

    _install_kokoro_package(wheelhouse)

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _chown(CACHE_DIR)
    Path("/var/cache/chime").mkdir(parents=True, exist_ok=True)
    _chown(Path("/var/cache/chime"))

    service_reload()
    service_enable_start("kokoro.service")
    if not _wait_health("http://127.0.0.1:8880/health", 90.0):
        raise RuntimeError("o Kokoro subiu mas nao respondeu em "
                           "http://127.0.0.1:8880/health em 90 s; veja o log do "
                           "servico (journalctl -u kokoro.service ou "
                           "/var/log/kokoro.log no Alpine)")

    # Sem os audios prontos o assistente fica mudo mesmo com o TTS de pe'.
    _log("gerando os audios das saudacoes (pode levar alguns minutos)")
    _run([sys.executable, str(_REPO_ROOT / "scripts" / "prerender_greetings.py"),
          "--config", str(Path("/config/greetings.yaml"))], check=False)


# Diretorio das bibliotecas que acompanham os binarios do llama.cpp. Fica
# separado de /usr/local/bin para nao misturar executavel com .so.
LLAMA_LIB_DIR = Path("/usr/local/lib/james-llama")
# Bibliotecas do sherpa-onnx (libonnxruntime.so e as libsherpa-*).
WAKE_LIB_DIR = Path("/usr/local/lib/james-wakeword")
# Modelo acustico do sherpa (diretorio com encoder/decoder/joiner).
WAKE_MODEL_DIR = Path("/models/wakeword")


def _is_static_binary(path: Path) -> bool:
    """``True`` quando o ELF nao depende de bibliotecas alem da libc.

    Um binario estatico ou ligado so' em musl pode ser copiado sozinho. O build
    modular do llama.cpp precisa das ``.so`` ao lado.
    """
    # objdump nao existe no Alpine (binutils nao vem por padrao). A presenca de
    # .so na pasta ja' distingue os dois formatos -- e' o proprio criterio que
    # o processo de copia usa.
    if not list(path.parent.glob("*.so*")):
        return True
    try:
        result = subprocess.run(["objdump", "-p", str(path)],
                                capture_output=True, text=True, check=False)
    except (FileNotFoundError, OSError):
        return False
    if result.returncode != 0:
        return False
    needed = [line.split()[-1] for line in result.stdout.splitlines()
              if "NEEDED" in line]
    return all(name.startswith(("libc.so", "libm.so", "libdl.so", "librt.so",
                                "libpthread.so", "ld-musl", "libgcc_s", "libstdc++"))
               for name in needed)


def install_llama(bundle: Path, downloaded: list[Path] | None = None,
                  wheelhouse: Path | None = None) -> None:
    """Instala o ``llama-server`` a partir de ``bundle``.

    Dois formatos possiveis e o pacote decide sozinho qual e':

    **estatico** (o que vem em ``packages/llama/``): um arquivo so',
    compilado para musl. Copia para ``/usr/local/bin`` e pronto -- e' o que
    funciona no Alpine, onde os binarios glibc oficiais nao carregam.

    **modular** (release oficial do llama.cpp): ``llama-server`` e' um wrapper de
    30 KB que precisa de ``libllama-server-impl.so``, ``libggml*.so`` e os
    backends de CPU ao lado. Copiar so' o executavel produz um comando que falha
    com "error while loading shared libraries".
    """
    if bundle is None:
        raise RuntimeError("pacote do llama-server nao informado")

    candidates = [bundle / "llama-server", *sorted(bundle.glob("llama-server*"))]
    binary = next((path for path in candidates if path.is_file()
                   and not path.name.endswith((".so", ".txt", ".md"))), None)
    if binary is None:
        raise RuntimeError(f"{bundle}: llama-server nao encontrado")

    shared = sorted(path for path in bundle.glob("*.so*") if path.is_file() or
                    path.is_symlink())
    static = _is_static_binary(binary) and not shared

    if static:
        _copy(binary, BIN_DIR / "llama-server", mode=0o755)
        _log("  llama-server estatico instalado (1 arquivo, sem dependencias)")
    else:
        LLAMA_LIB_DIR.mkdir(parents=True, exist_ok=True)
        for lib in shared:
            target = LLAMA_LIB_DIR / lib.name
            target.unlink(missing_ok=True)
            if lib.is_symlink():
                target.symlink_to(os.readlink(lib))
            else:
                _copy(lib, target, mode=0o755)
        _copy(binary, LLAMA_LIB_DIR / "llama-server", mode=0o755)
        _log(f"  {len(shared)} biblioteca(s) em {LLAMA_LIB_DIR}")

        # Sem RPATH o binario so' acha as .so se o LD_LIBRARY_PATH existir; a
        # unit do systemd nao exporta nada. `patchelf` nao esta' no Alpine, e um
        # wrapper de shell resolve sem dependencia externa.
        wrapper = BIN_DIR / "llama-server"
        wrapper.write_text(
            "#!/bin/sh\n"
            "# Gerado por james-install-component. O llama.cpp oficial e' modular:\n"
            "# o executavel real vive junto das bibliotecas em {lib}.\n"
            "export LD_LIBRARY_PATH=\"{lib}${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}}\"\n"
            "exec {real} \"$@\"\n".format(lib=LLAMA_LIB_DIR,
                                           real=LLAMA_LIB_DIR / "llama-server"),
            encoding="utf-8")
        os.chmod(wrapper, 0o755)
        _log(f"  wrapper em {wrapper} (aponta para {LLAMA_LIB_DIR})")

    # Prova que o binario carrega de verdade. Sem esta checagem, uma biblioteca
    # faltando so' apareceria quando o Hub tentasse falar com ele.
    check = subprocess.run([str(BIN_DIR / "llama-server"), "--version"],
                           capture_output=True, text=True, check=False)
    if check.returncode != 0:
        raise RuntimeError(
            "o llama-server foi copiado mas nao executa: "
            + (check.stderr.strip() or check.stdout.strip())[:300])
    version = (check.stdout or check.stderr).strip().splitlines()[0] if (
        check.stdout or check.stderr) else "?"
    _log(f"  verificado: {version}")

    service_reload()
    restart_llama_services()
    _log("llama-server instalado. O .gguf vai em /models; veja o README.")


def llama_gpus() -> list[int]:
    """Indices de GPU que tem modelo llm com porta em ``models.json``."""
    try:
        payload = json.loads(Path("/config/models.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    gpus: set[int] = set()
    for model in payload.get("models") or []:
        if not isinstance(model, dict):
            continue
        raw = model.get("gpu")
        if isinstance(raw, int) and model.get("port") and model.get("model_file"):
            if str(model.get("role") or "llm") == "llm":
                gpus.add(raw)
    return sorted(gpus)


def restart_llama_services() -> None:
    """(Re)inicia o llama-server de cada GPU depois de instalar binario/modelo.

    Sem isto o modelo entra em /models e nada acontece: o Hub continua
    respondendo 503 "modelo indisponivel" e o operador nao tem como saber que
    faltou reiniciar. Foi o que aconteceu no servidor real -- o .gguf estava em
    /models e o painel dizia que o componente estava instalado.
    """
    gpus = llama_gpus()
    if not gpus:
        _log("  nenhum modelo llm em /config/models.json; llama-server nao iniciado")
        return
    if not (BIN_DIR / "llama-server").is_file():
        _log("  aviso: llama-server ainda nao instalado; rode "
             "'james-install-component --component llama' e reinicie")
        return
    for gpu in gpus:
        if _have("systemctl"):
            _run(["systemctl", "enable", "--now", f"llama-server@{gpu}.service"],
                 check=False)
            _run(["systemctl", "restart", f"llama-server@{gpu}.service"], check=False)
        elif _have("rc-service"):
            script = Path(f"/etc/init.d/llama-server-{gpu}")
            if not script.is_file():
                _log(f"  {script} ausente; rode 'install.sh --services-only' para "
                     f"criar o servico da gpu {gpu}")
                continue
            _run(["rc-update", "add", f"llama-server-{gpu}", "default"], check=False)
            _run(["rc-service", f"llama-server-{gpu}", "restart"], check=False)
        _log(f"  llama-server da gpu {gpu} (re)iniciado")


def _collect_wakeword_uploads(downloaded: list[Path] | None) -> dict[str, Path]:
    """Devolve {nome: caminho} do modelo da palavra-gatilho enviado pelo painel.

    O envio pode ser um ``.zip`` (o pacote inteiro do modelo, do jeito que veio
    do treino) ou os arquivos avulsos (``encoder*.onnx``, ``decoder*.onnx``,
    ``joiner*.onnx``, ``tokens.txt``, ``bpe.model``). Zips sao extraidos num
    diretorio temporario em RAM (``tmpfs``), nunca no disco fisico.
    """
    parts: dict[str, Path] = {}
    for path in downloaded or []:
        path = Path(path)
        if not path.is_file():
            continue
        if path.suffix.lower() == ".zip":
            target = Path(tempfile.mkdtemp(prefix="james-wakeword-"))
            try:
                with zipfile.ZipFile(path) as bundle_zip:
                    for member in bundle_zip.infolist():
                        if member.is_dir():
                            continue
                        name = Path(member.filename).name
                        if not name or name.startswith("."):
                            continue
                        # Extrai so' o nome base: zips de treino costumam ter
                        # uma pasta no topo e nao queremos caminho relativo
                        # vindo de fora decidindo onde o arquivo cai.
                        destination = target / name
                        with bundle_zip.open(member) as source, \
                                open(destination, "wb") as handle:
                            shutil.copyfileobj(source, handle)
                        parts.setdefault(name, destination)
            except zipfile.BadZipFile:
                _log(f"  aviso: {path.name} nao e' um zip valido; ignorado")
            continue
        if path.suffix.lower() in (".onnx", ".txt", ".model"):
            parts[path.name] = path
    return parts


WAKE_CONFIG = Path("/config/wake_word.yaml")


def _set_yaml_scalar(text: str, key: str, value: str) -> str:
    """Troca ``key: ...`` no yaml guardando comentarios e o resto do arquivo."""
    pattern = re.compile(rf"(?m)^({re.escape(key)}:)[^\n]*$")
    if pattern.search(text):
        return pattern.sub(lambda match: f"{match.group(1)} {value}", text,
                           count=1)
    return text.rstrip("\n") + f"\n{key}: {value}\n"


def _apply_wakeword_keyword_config(uploaded: dict[str, Path]) -> None:
    """Casa a palavra-gatilho do yaml com o modelo que acabou de ser instalado.

    O ``keywords.txt`` que vem no modelo traz a palavra e o limiar recomendado
    (``▁assistente :2.0 #0.25 @assistente``). Quando ha' uma so' palavra -- o
    caso de um modelo treinado para uma palavra -- aplicar isso evita o usuario
    de ter que editar o yaml a mao depois de enviar o arquivo. Com mais de uma
    palavra quem escolhe continua sendo o operador.
    """
    keywords = uploaded.get("keywords.txt")
    if keywords is None or not WAKE_CONFIG.is_file():
        return
    try:
        lines = [line.strip() for line in
                 keywords.read_text(encoding="utf-8", errors="replace").splitlines()
                 if line.strip() and not line.lstrip().startswith("#")]
    except OSError:
        return
    if len(lines) != 1:
        return
    word, threshold, boost = "", None, None
    for field in lines[0].split():
        if field.startswith("@") and field[1:].strip():
            word = field[1:].strip()
        elif field.startswith("#"):
            try:
                threshold = float(field[1:])
            except ValueError:
                threshold = None
        elif field.startswith(":"):
            try:
                boost = float(field[1:])
            except ValueError:
                boost = None
    if not word:
        return
    try:
        text = WAKE_CONFIG.read_text(encoding="utf-8")
        text = _set_yaml_scalar(text, "word", json.dumps(word))
        if threshold is not None:
            text = _set_yaml_scalar(text, "sensitivity", f"{threshold:g}")
        if boost is not None:
            # O `:2.0` do keywords.txt e' o keywords_score. Sem ele o wrapper
            # usa 1.5 e o limiar do modelo deixa de significar o que foi
            # medido no treino (o mesmo 0.25 passa a disparar com qualquer
            # fala, ou a nao disparar nunca).
            text = _set_yaml_scalar(text, "score", f"{boost:g}")
        WAKE_CONFIG.write_text(text, encoding="utf-8")
    except OSError as exc:
        _log(f"  aviso: nao consegui ajustar {WAKE_CONFIG}: {exc}")
        return
    guard = f"{threshold:g}" if threshold is not None else "atual"
    _log(f"  palavra-gatilho do yaml ajustada para {word!r} (limiar {guard})")


def install_wakeword(bundle: Path, downloaded: list[Path] | None = None,
                     wheelhouse: Path | None = None) -> None:
    """Instala o ``sherpa-onnx-wake`` e o modelo acustico."""
    if bundle is None:
        raise RuntimeError("pacote do wake word nao informado")
    # Aceita os dois nomes: o do James (sherpa-onnx-wake) e o oficial da release
    # (sherpa-onnx-keyword-spotter). O pacote em packages/wakeword/ traz o
    # oficial, com as .so do onnxruntime ao lado.
    candidates = [bundle / "sherpa-onnx-wake",
                  bundle / "sherpa-onnx-keyword-spotter",
                  *sorted(bundle.glob("sherpa-onnx-*"))]
    binary = next((path for path in candidates if path.is_file()
                   and not path.name.endswith((".so", ".txt", ".md"))), None)
    if binary is None:
        raise RuntimeError(f"{bundle}: sherpa-onnx-keyword-spotter nao encontrado")

    shared = sorted(path for path in bundle.glob("*.so*") if path.is_file())
    if shared:
        WAKE_LIB_DIR.mkdir(parents=True, exist_ok=True)
        for lib in shared:
            _copy(lib, WAKE_LIB_DIR / lib.name, mode=0o755)
        _log(f"  {len(shared)} biblioteca(s) em {WAKE_LIB_DIR}")
        _copy(binary, WAKE_LIB_DIR / "sherpa-onnx-wake", mode=0o755)
        wrapper = BIN_DIR / "sherpa-onnx-wake"
        wrapper.write_text(
            "#!/bin/sh\n"
            "# Gerado por james-install-component: carrega o onnxruntime que vem\n"
            "# junto do sherpa-onnx (ver {lib}).\n"
            "export LD_LIBRARY_PATH=\"{lib}${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}}\"\n"
            "exec {real} \"$@\"\n".format(lib=WAKE_LIB_DIR,
                                           real=WAKE_LIB_DIR / "sherpa-onnx-wake"),
            encoding="utf-8")
        os.chmod(wrapper, 0o755)
    else:
        _copy(binary, BIN_DIR / "sherpa-onnx-wake", mode=0o755)

    # O binario do sherpa nao aceita as opcoes que as units passam (--model,
    # --sensitivity, --output-pipe) nem le a palavra-gatilho do yaml. Quem faz
    # essa traducao e' o wrapper do repositorio.
    wrapper_source = _REPO_ROOT / "scripts" / "sherpa_wake.py"
    if wrapper_source.is_file():
        _copy(wrapper_source, BIN_DIR / "james-wake-word", mode=0o755)
        _log(f"  wrapper instalado em {BIN_DIR / 'james-wake-word'}")

    # O modelo pode vir como diretorio completo (encoder/decoder/joiner/tokens)
    # ou como um .onnx solto. Os dois formatos sao aceitos.
    model_dir = bundle / "model" if (bundle / "model").is_dir() else bundle
    parts = [path for path in model_dir.glob("*.onnx")]
    uploaded = _collect_wakeword_uploads(downloaded)
    uploaded_parts = [path for name, path in uploaded.items()
                      if name.endswith(".onnx")]
    if uploaded_parts and "tokens.txt" in uploaded:
        # Trocar de modelo e' trocar o conjunto inteiro: os .onnx do modelo
        # anterior tem outro prefixo e o detector escolheria o primeiro em
        # ordem alfabetica se ficassem no mesmo diretorio.
        WAKE_MODEL_DIR.mkdir(parents=True, exist_ok=True)
        for stale in WAKE_MODEL_DIR.glob("*.onnx"):
            try:
                stale.unlink()
            except OSError:
                pass
        for stale in list(WAKE_MODEL_DIR.iterdir()):
            if stale.name not in uploaded and stale.suffix in (".txt", ".model"):
                try:
                    stale.unlink()
                except OSError:
                    pass
        for name, path in sorted(uploaded.items()):
            if name.endswith((".onnx", ".txt", ".model")):
                _copy(path, WAKE_MODEL_DIR / name)
        _log(f"  modelo enviado em {WAKE_MODEL_DIR}: "
             f"{len(uploaded_parts)} arquivo(s) .onnx")
        _apply_wakeword_keyword_config(uploaded)
    elif parts and (model_dir / "tokens.txt").is_file():
        WAKE_MODEL_DIR.mkdir(parents=True, exist_ok=True)
        for part in parts:
            _copy(part, WAKE_MODEL_DIR / part.name)
        _copy(model_dir / "tokens.txt", WAKE_MODEL_DIR / "tokens.txt")
        if (model_dir / "bpe.model").is_file():
            _copy(model_dir / "bpe.model", WAKE_MODEL_DIR / "bpe.model")
        _log(f"  modelo em {WAKE_MODEL_DIR}: {len(parts)} arquivo(s) .onnx")
    model = bundle / "wakeword_pt.onnx"
    if not model.is_file():
        alternatives = list(bundle.glob("*.onnx"))
        if alternatives:
            model = alternatives[0]
    if model.is_file():
        _copy(model, MODELS_DIR / "wakeword_pt.onnx")
    elif not parts and not uploaded_parts:
        # O binario funciona sem o modelo, mas nao detecta nada. Avisar e' melhor
        # que falhar: o usuario pode copiar o .onnx depois.
        _log(f"  aviso: nenhum .onnx em {bundle}; copie o modelo para "
             f"{MODELS_DIR}/wakeword_pt.onnx")

    # Sem um jeito de gravar o microfone o detector sobe e nao ouve nada. Numa
    # maquina sem internet o `apk add alsa-utils` nao e' opcao, entao o pacote
    # de audio vai junto: instalado aqui, um `--component wakeword` ja' deixa a
    # escuta funcionando.
    audio_bundle = _sibling_bundle(bundle, "audio")
    if audio_bundle is not None:
        _log("  instalando tambem o pacote de audio (arecord + libasound)")
        install_audio(audio_bundle)
    else:
        _log("  aviso: pacote de audio ausente; se a maquina nao tiver arecord "
             "nem pw-cat, o detector nao vai ouvir (rode --component audio)")

    service_reload()
    service_enable_start("wake-word.service", check=False)
    # `enable --now` nao mexe em quem ja' esta rodando: sem o restart o
    # detector continuaria com o modelo antigo carregado na memoria.
    service_restart("wake-word.service", check=False)


def _sibling_bundle(bundle: Path, component_id: str) -> Path | None:
    """Pacote irmao (``packages/audio``) a partir de ``packages/wakeword``."""
    candidate = bundle.parent / component_id
    return candidate if candidate.is_dir() else None


# Onde vao a libasound e os binarios de audio. Fica fora de /usr/local/bin para
# o shim do arecord nao se confundir com o binario de verdade.
AUDIO_LIB_DIR = Path("/usr/local/lib/james-audio")
# /usr/share/alsa e' o "datadir" que a libasound tem compilado: o alsa.conf usa
# @func datadir para achar pcm/, cards/ e ctl/. Instalar em outro lugar faz
# `arecord -l` responder "no soundcards found" e `-L` listar so' o "null".
AUDIO_SHARE_DIR = Path("/usr/share/alsa")


def _system_arecord() -> str | None:
    """``/usr/bin/arecord`` do alsa-utils, quando o sistema tem um."""
    for candidate in ("/usr/bin/arecord", "/bin/arecord"):
        if Path(candidate).is_file():
            return candidate
    return None


def _looks_musl_binary(path: Path) -> bool:
    """``True`` quando o ELF pede o loader musl (``/lib/ld-musl-*``)."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(4096)
    except OSError:
        return False
    return head.startswith(b"\x7fELF") and b"ld-musl" in head


def _is_our_arecord_shim(path: Path) -> bool:
    """``True`` quando ``path`` e' o shim gerado por :func:`install_audio`."""
    try:
        return "james-audio" in path.read_text(encoding="utf-8", errors="ignore")[:512]
    except OSError:
        return False


def install_audio(bundle: Path, downloaded: list[Path] | None = None,
                  wheelhouse: Path | None = None) -> None:
    """Instala o ``arecord`` e a ``libasound`` empacotados.

    Existe porque a maquina alvo pode nao ter como instalar ``alsa-utils``: no
    servidor real o ``apk add`` falha (sem internet) e nao havia nem
    ``arecord``, nem ``pw-cat``, nem ``libasound``. Sem um deles a
    palavra-gatilho nao tem como ouvir. Os binarios vem dos pacotes oficiais do
    Alpine (musl), entao batem com o alvo.
    """
    if bundle is None:
        raise RuntimeError("pacote de audio nao informado")
    recorder = bundle / "arecord"
    library = bundle / "libasound.so.2.0.0"
    if not recorder.is_file():
        raise RuntimeError(f"{bundle}: arecord nao encontrado")
    if not library.is_file():
        raise RuntimeError(f"{bundle}: libasound.so.2.0.0 nao encontrado")

    # O pacote de packages/audio e' musl (Alpine). No Ubuntu (glibc) ele nao
    # carrega ("not found" no exec); la' o arecord certo e' o do alsa-utils.
    if _looks_musl_binary(recorder) and libc_flavour() != "musl":
        system = _system_arecord()
        shim = BIN_DIR / "arecord"
        if system is not None:
            if shim.is_file() and _is_our_arecord_shim(shim):
                shim.unlink()
                _log(f"  shim antigo removido: {shim}")
            _log(f"  {system} (alsa-utils do sistema) ja' fornece o arecord; "
                 "pacote musl de packages/audio ignorado")
            return
        raise RuntimeError(
            "o pacote de audio de packages/audio e' musl (Alpine) e esta "
            "maquina e' glibc (Ubuntu); ele nao carrega aqui. Instale o "
            "alsa-utils do sistema ('sudo apt-get install -y alsa-utils') ou "
            "use uma imagem Ubuntu atualizada, que ja' traz /usr/bin/arecord.")

    system = _system_arecord()
    if system is not None and not (BIN_DIR / "arecord").is_file():
        _log(f"  {system} (alsa-utils do sistema) ja' fornece o arecord; "
             "nada a instalar")
        return

    AUDIO_LIB_DIR.mkdir(parents=True, exist_ok=True)
    # Copiado com o nome 'arecord' de proposito: o binario do alsa-utils e' o
    # mesmo do aplay e escolhe o modo pelo argv[0].
    _copy(recorder, AUDIO_LIB_DIR / "arecord", mode=0o755)
    _copy(library, AUDIO_LIB_DIR / "libasound.so.2.0.0", mode=0o755)
    link = AUDIO_LIB_DIR / "libasound.so.2"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to("libasound.so.2.0.0")

    alsa_share = bundle / "alsa"
    if alsa_share.is_dir():
        if AUDIO_SHARE_DIR.exists():
            shutil.rmtree(AUDIO_SHARE_DIR)
        shutil.copytree(alsa_share, AUDIO_SHARE_DIR)
        _log(f"  configuracao do alsa em {AUDIO_SHARE_DIR}")

    for tool in ("aplay", "amixer"):
        source = bundle / tool
        if source.is_file():
            _copy(source, AUDIO_LIB_DIR / tool, mode=0o755)

    # Shim: sem LD_LIBRARY_PATH o loader procura libasound no sistema e nao
    # acha (ela nao esta em /usr/lib); sem ALSA_CONFIG_PATH o alsa procura
    # /usr/share/alsa/alsa.conf, que tambem nao existe.
    shim = BIN_DIR / "arecord"
    shim.write_text(
        "#!/bin/sh\n"
        "# Gerado por james-install-component: usa o arecord e a libasound do\n"
        "# pacote offline em {lib}.\n"
        "export LD_LIBRARY_PATH=\"{lib}${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}}\"\n"
        "# Respect a config the caller set on purpose (diagnosing, another card)\n"
        "# instead of always overwriting it.\n"
        "export ALSA_CONFIG_PATH=\"${{ALSA_CONFIG_PATH:-{share}/alsa.conf}}\"\n"
        "exec {real} \"$@\"\n".format(lib=AUDIO_LIB_DIR, share=AUDIO_SHARE_DIR,
                                       real=AUDIO_LIB_DIR / "arecord"),
        encoding="utf-8")
    os.chmod(shim, 0o755)
    _log(f"  arecord instalado em {shim} (binario em {AUDIO_LIB_DIR / 'arecord'})")
    _chown(AUDIO_LIB_DIR)

    # /dev/snd/* e' root:audio 0660. Sem o grupo, o servico roda, "abre" o
    # dispositivo e leva "Permission denied" na hora de gravar.
    # No Ubuntu 24.04 o `addgroup usuario grupo` foi removido ("unspecified
    # operation"); usermod -aG e' a forma portavel quando ele existe.
    if _have("usermod"):
        command = ["usermod", "-aG", "audio", "hub"]
    else:
        command = ["addgroup", "hub", "audio"]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode == 0:
        _log("  usuario hub adicionado ao grupo audio")
    else:
        _log(f"  aviso: nao consegui adicionar hub ao grupo audio: "
             f"{(result.stderr or result.stdout).strip()}")


def promote_model(downloaded: list[Path], save_as: str) -> str:
    """Move um `.gguf` baixado para ``/models`` e confere o registry.

    O download acontece sem privilegio (o painel roda como ``hub``), mas
    ``/models`` e' ``root:hub``: por isso a copia para ca' e' feita aqui. Devolve
    uma mensagem com o resultado da conferencia contra ``models.json``.
    """
    if not downloaded:
        raise RuntimeError("nenhum arquivo para promover")
    source = downloaded[0]
    if not source.is_file():
        raise RuntimeError(f"{source}: arquivo baixado sumiu")
    if source.suffix != ".gguf":
        raise RuntimeError(f"{source.name}: nao parece um .gguf")

    target = Path("/models") / (save_as or source.name)
    if target.name != (save_as or source.name):
        raise RuntimeError(f"nome invalido para /models: {target.name!r}")
    target.parent.mkdir(parents=True, exist_ok=True)

    # Se ja' existe com o mesmo tamanho, nao recopia 5 GB.
    if target.is_file() and target.stat().st_size == source.stat().st_size:
        _log(f"  {target} ja' existe com o mesmo tamanho; nada a copiar")
    else:
        tmp = target.with_name(target.name + ".installing")
        _log(f"  {source} -> {target}")
        shutil.copyfile(source, tmp)
        os.replace(tmp, target)
    os.chmod(target, 0o644)
    _chown(target)

    message = f"{target.name} em /models"
    registry = _registry_reference(target.name)
    if registry is None:
        message += ("; nenhum modelo em models.json usa este arquivo -- "
                    "ajuste o campo model_file na aba Sistema do painel")
        _log(f"  aviso: {target.name} nao e' referenciado por models.json")
    else:
        message += f"; models.json espera exatamente este arquivo ({registry})"
        _log(f"  models.json referencia {registry}")
    # O modelo so' entra em memoria quando o llama-server reinicia.
    restart_llama_services()
    return message


def _registry_reference(filename: str) -> str | None:
    """Nome do modelo em ``models.json`` cujo ``model_file`` e' ``filename``."""
    try:
        payload = json.loads((Path("/config/models.json")).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    for model in payload.get("models") or []:
        if not isinstance(model, dict):
            continue
        declared = str(model.get("model_file") or "")
        if declared and Path(declared).name == filename:
            return str(model.get("name") or "?")
    return None


INSTALLERS = {"kokoro": install_kokoro,
              "llama": install_llama,
              "wakeword": install_wakeword,
              "audio": install_audio}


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


def install_one(component: Component, bundle: Path | None, by: str,
                state_dir: Path, downloaded: list[Path] | None = None,
                wheelhouse: Path | None = None) -> bool:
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
        installer(bundle, downloaded or [], wheelhouse)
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

        by = str(request.get("requested_by") or "?")
        downloaded = [Path(str(item)) for item in request.get("downloaded") or []]
        downloaded = [path for path in downloaded if path.is_file()]
        wheelhouse = request.get("wheelhouse")
        wheelhouse = Path(str(wheelhouse)) if wheelhouse else None

        # O modelo de linguagem nao e' um "componente" com binario: e' um
        # arquivo grande que precisa ir para /models.
        if component_id == "model":
            try:
                message = promote_model(downloaded, str(request.get("save_as") or ""))
            except Exception as exc:
                _log(f"FALHOU ao promover o modelo: {exc}")
                _write_status(state_dir, "model", STATE_FAILED, str(exc), by)
                request_path.unlink(missing_ok=True)
                failures += 1
                continue
            _write_status(state_dir, "model", STATE_INSTALLED, message, by)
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
        # Pedido de upload nao traz "bundle": o `or ""` virava Path('.') e o
        # `.is_dir()` era verdadeiro, entao a busca nunca acontecia e o
        # instalador procurava o binario no diretorio de trabalho (falhava
        # sempre com "sherpa-onnx-keyword-spotter nao encontrado").
        raw_bundle = str(request.get("bundle") or "")
        bundle = Path(raw_bundle) if raw_bundle else None
        if bundle is None or not bundle.is_dir():
            found = ComponentManager(state_dir).find_bundle(component)
            if found is None and not downloaded:
                _log(f"{component_id}: nem pacote nem download; pedido cancelado")
                _write_status(state_dir, component_id, STATE_FAILED,
                              "pacote local nao encontrado e nada foi baixado", by)
                request_path.unlink(missing_ok=True)
                failures += 1
                continue
            bundle = found

        if not install_one(component, bundle, by, state_dir, downloaded,
                           wheelhouse):
            failures += 1
        request_path.unlink(missing_ok=True)
    return failures


def _local_model_path(explicit: str | None) -> Path:
    """Caminho do ``.gguf`` para ``--component model``.

    ``--bundle`` pode apontar para o arquivo (ex.: ``/tmp/modelo.gguf``). Sem
    ele, procura em ``/models`` o arquivo que ``/config/models.json`` espera --
    e' o caso do tutorial, que copia o ``.gguf`` para ``/models`` e chama
    ``james-install-component --component model``.
    """
    if explicit:
        return Path(explicit)
    try:
        payload = json.loads(Path("/config/models.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"/config/models.json ilegivel ({exc})") from None
    wanted: list[str] = []
    for model in payload.get("models") or []:
        if not isinstance(model, dict):
            continue
        declared = str(model.get("model_file") or "")
        name = Path(declared).name if declared else ""
        if name and name not in wanted:
            wanted.append(name)
    for name in wanted:
        candidate = MODELS_DIR / name
        if candidate.is_file():
            return candidate
    if wanted:
        raise RuntimeError(
            "nenhum .gguf de /config/models.json encontrado em /models "
            f"(esperado: {', '.join(wanted)}). Copie o arquivo para /models/ "
            "e rode de novo.")
    raise RuntimeError("nenhum modelo com model_file em /config/models.json")


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = argparse.ArgumentParser(prog="install_component",
                                     description="Instala componentes externos.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--all-pending", action="store_true",
                       help="processa todos os pedidos do painel (usado pela unit)")
    group.add_argument("--component", choices=sorted(INSTALLERS) + ["model"],
                       help="instala um componente agora, sem esperar pedido")
    group.add_argument("--status", action="store_true",
                       help="mostra o estado dos componentes")
    parser.add_argument("--bundle", default=None,
                        help="pasta do pacote (default: procura em "
                             f"{DEFAULT_PACKAGES_DIR})")
    parser.add_argument("--wheelhouse", default=None,
                        help="pasta com wheels do kokoro-onnx (instalacao offline)")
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

    wheelhouse = Path(args.wheelhouse) if args.wheelhouse else None
    if args.component == "model":
        try:
            source = _local_model_path(args.bundle)
            if not source.is_file():
                raise RuntimeError(f"{source}: arquivo .gguf nao encontrado")
            message = promote_model([source], source.name)
        except Exception as exc:
            logger.error("%s", exc)
            return 1
        _write_status(state_dir, "model", STATE_INSTALLED, message, "manual")
        logger.info("%s", message)
        return 0

    if args.component == "audio":
        system = _system_arecord()
        if system is not None:
            logger.info("arecord do sistema encontrado em %s; nada a instalar",
                        system)
            return 0

    component = get_component(args.component)
    bundle = Path(args.bundle) if args.bundle else manager.find_bundle(component)
    # O Kokoro pode ser instalado so' com os modelos vindos do painel; os outros
    # componentes precisam do pacote com o binario.
    if (bundle is None or not bundle.is_dir()) and component.component_id != "kokoro":
        logger.error("pacote do %s nao encontrado. %s", component.name,
                     component.bundle_hint)
        return 2
    return 0 if install_one(component, bundle if bundle and bundle.is_dir() else None,
                            "manual", state_dir, [], wheelhouse) else 1


if __name__ == "__main__":
    sys.exit(main())
