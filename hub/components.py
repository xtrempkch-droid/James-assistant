"""Componentes externos instalaveis pelo painel (Kokoro, llama-server, wake word).

O Hub em si e' Python puro da biblioteca padrao, mas os tres processos que fazem
o trabalho pesado sao binarios de fora: ``kokoro-server`` (voz), ``llama-server``
(modelo de linguagem) e ``sherpa-onnx-wake`` (palavra-gatilho). Sem eles o
assistente responde 503 e nao fala.

**Por que o painel nao instala direto.** ``admin.service`` roda como ``hub`` com
``NoNewPrivileges=yes`` e ``ProtectSystem=strict``: ele nao pode, e nao deve,
escrever em ``/usr/local/bin`` nem chamar ``systemctl``. Entao o painel apenas
**pede** a instalacao -- grava um arquivo em ``requests/`` -- e uma unit de
sistema privilegiada (``james-installer.service``, disparada por
``james-installer.path``) executa ``scripts/install_component.py``. O painel
continua sem privilegio nenhum; quem instala e' o systemd.

**Por que nao baixa da internet.** O sistema e' 100% offline. A instalacao usa um
pacote local (``packages/<id>/``), que o instalador da imagem deixa pronto ou que
o usuario copia por pendrive/``scp``. Quando o pacote nao esta' la', o status
diz exatamente o que falta e onde colocar -- nunca fica "carregando" para sempre.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_STATE_DIR = Path("/var/lib/hub/components")
DEFAULT_PACKAGES_DIR = Path("/opt/james-assistant/packages")
# Onde o usuario pode deixar o pacote sem root: pendrives e a home do hub.
EXTRA_PACKAGES_DIRS = (
    Path("/run/media"),
    Path("/media"),
    Path("/home/hub/packages"),
    Path("/home/hub"),
)

# Estados possiveis de um componente.
STATE_INSTALLED = "installed"
STATE_STOPPED = "stopped"
STATE_ABSENT = "absent"
STATE_PARTIAL = "partial"
STATE_QUEUED = "queued"
STATE_INSTALLING = "installing"
STATE_FAILED = "failed"

REQUEST_TTL_S = 900.0
HEALTH_TIMEOUT_S = 1.5


@dataclass(frozen=True)
class Component:
    """Descricao de um binario externo que o sistema precisa."""

    component_id: str
    name: str
    purpose: str
    binary: str
    unit: str
    # Outros binarios aceitos como equivalentes (ex.: o arecord do
    # alsa-utils do sistema, em /usr/bin/arecord).
    alternate_binaries: tuple[str, ...] = ()
    required_paths: tuple[str, ...] = ()
    health_url: str | None = None
    # O que vai dentro de ``packages/<id>/``. Mostrado ao usuario quando falta.
    bundle_hint: str = ""
    bundle_files: tuple[str, ...] = field(default_factory=tuple)
    default: bool = False


COMPONENTS: tuple[Component, ...] = (
    Component(
        component_id="kokoro",
        name="Voz (Kokoro-82M)",
        purpose="Transforma o texto da resposta em audio. Roda na CPU, "
                "fora dos nucleos das GPUs.",
        binary="/usr/local/bin/kokoro-server",
        unit="kokoro.service",
        required_paths=("/models/kokoro",),
        health_url="http://127.0.0.1:8880/health",
        bundle_hint="Copie a pasta do Kokoro para /opt/james-assistant/packages/kokoro/",
        bundle_files=("kokoro-server", "models/"),
        default=True,
    ),
    Component(
        component_id="llama",
        name="Modelo de linguagem (llama-server)",
        purpose="Responde as perguntas. Cada GPU carrega uma instancia.",
        binary="/usr/local/bin/llama-server",
        unit="llama-server@.service",
        bundle_hint="Copie o binario para /opt/james-assistant/packages/llama/",
        bundle_files=("llama-server",),
    ),
    Component(
        component_id="wakeword",
        name="Palavra-gatilho (sherpa-onnx)",
        purpose="Escuta a palavra de ativacao na CPU, sem acordar as GPUs.",
        binary="/usr/local/bin/sherpa-onnx-wake",
        unit="wake-word.service",
        # O modelo do sherpa e' um diretorio (encoder/decoder/joiner + tokens),
        # nao um .onnx solto. Checar o diretorio evita o painel dizer "parcial"
        # com o componente funcionando.
        required_paths=("/models/wakeword",),
        bundle_hint="Copie o binario e o modelo .onnx para "
                    "/opt/james-assistant/packages/wakeword/",
        bundle_files=("sherpa-onnx-wake", "wakeword_pt.onnx"),
    ),
    Component(
        component_id="audio",
        name="Audio do microfone (arecord)",
        purpose="Grava o microfone para o detector de palavra-gatilho. Vem no "
                "pacote porque a maquina pode nao ter como instalar alsa-utils.",
        # O shim que o instalador escreve; o binario real fica em lib/james-audio.
        binary="/usr/local/bin/arecord",
        # No Ubuntu o alsa-utils do sistema ja' fornece o arecord (glibc); o
        # pacote offline de packages/audio e' musl e nao roda ali.
        alternate_binaries=("/usr/bin/arecord", "/bin/arecord"),
        # Sem unit: nao e' um servico, e' uma dependencia da palavra-gatilho.
        unit="",
        bundle_hint="Copie o pacote de audio para "
                    "/opt/james-assistant/packages/audio/",
        bundle_files=("arecord", "libasound.so.2.0.0"),
    ),
)

_BY_ID = {component.component_id: component for component in COMPONENTS}


def libc_flavour() -> str:
    """``"glibc"``, ``"musl"`` ou ``"desconhecido"``.

    Importa porque o ``onnxruntime`` (motor da voz) **so' publica wheels para
    glibc**. Em Alpine (musl) nao ha' como instalar por pip: verificado com
    ``pip download --platform musllinux_1_2_x86_64``, que responde "No matching
    distribution found".
    """
    try:
        import platform as _platform
        name = (_platform.libc_ver()[0] or "").lower()
    except (ImportError, OSError):
        name = ""
    if name:
        return "glibc" if "glibc" in name else ("musl" if "musl" in name else name)
    # libc_ver() devolve ("", "") no musl; o loader denuncia.
    import glob
    if glob.glob("/lib/ld-musl-*.so.1"):
        return "musl"
    if glob.glob("/lib*/ld-linux*.so*") or glob.glob("/lib/*/ld-linux*.so*"):
        return "glibc"
    return "desconhecido"


def python_env_problem(need_gpu_runtime: bool = False) -> str | None:
    """Motivo pelo qual a voz nao pode rodar aqui, ou ``None`` quando pode.

    Checado **antes** de baixar ou aceitar um envio de 356 MB: descobrir o
    problema depois de transferir tudo seria desrespeito com quem esta'
    esperando.
    """
    import sys
    if sys.version_info[:2] < (3, 10):
        return ("a voz precisa de Python 3.10 ou mais novo (kokoro-onnx exige "
                "numpy>=2) e esta maquina tem %d.%d"
                % tuple(sys.version_info[:2]))
    flavour = libc_flavour()
    if flavour == "musl":
        return ("esta instalacao usa Alpine (musl) e o motor da voz "
                "(onnxruntime) so' e' publicado compilado para glibc -- nao ha' "
                "wheel para musl e as de glibc nao carregam no Alpine "
                "(verificado). Para ter voz, use a imagem Ubuntu "
                "(james-assistant-ubuntu-*.iso). "
                "O resto do sistema -- Hub, painel, memoria -- funciona igual "
                "no Alpine; so' a fala depende disso.")
    return None


def get_component(component_id: str) -> Component:
    """Componente pelo id; ``KeyError`` quando desconhecido."""
    try:
        return _BY_ID[component_id]
    except KeyError:
        raise KeyError(f"componente desconhecido: {component_id!r}") from None


# --------------------------- deteccao de estado ---------------------------


@dataclass
class ComponentStatus:
    """Retrato de um componente num instante."""

    component_id: str
    name: str
    purpose: str
    state: str
    detail: str = ""
    can_install: bool = False
    bundle_found: str | None = None
    required_missing: list[str] = field(default_factory=list)
    log_tail: list[str] = field(default_factory=list)


def _is_dir(path: Path) -> bool:
    """``Path.is_dir()`` que trata falta de permissao como "nao e' diretorio".

    ``is_dir()`` levanta ``PermissionError`` quando um diretorio do caminho nao
    e' atravessavel. Para sondar pastas candidatas -- varias delas em lugares
    arbitrarios como ``/home/<outro usuario>`` -- "nao consigo olhar" e' a
    mesma resposta pratica que "nao existe": siga para a proxima.
    """
    try:
        return path.is_dir()
    except OSError:
        return False


def _is_file(path: Path) -> bool:
    """``Path.is_file()`` que trata falta de permissao como "nao e' arquivo"."""
    try:
        return path.is_file()
    except OSError:
        return False


def _path_present(path: Path) -> bool:
    """``True`` para arquivo ou diretorio; ``False`` em erro de permissao.

    ``required_paths`` aceita diretorios (``/models/kokoro``, ``/models/wakeword``,
    ``/usr/local/lib/james-audio``): usar ``is_file()`` fazia o componente
    aparecer como "parcial" para sempre mesmo com tudo instalado.
    """
    try:
        return path.is_file() or path.is_dir()
    except OSError:
        return False


class ComponentManager:
    """Consulta estado, pede instalacao e le o log de cada componente.

    ``state_dir`` e ``packages_dir`` sao injetaveis para teste; em producao sao
    ``/var/lib/hub/components`` e ``/opt/james-assistant/packages``.
    """

    def __init__(self, state_dir: str | Path | None = None,
                 packages_dir: str | Path | None = None,
                 extra_packages_dirs: tuple[Path, ...] = EXTRA_PACKAGES_DIRS,
                 health_timeout: float = HEALTH_TIMEOUT_S) -> None:
        """Guarda os caminhos; nao cria nada no disco.

        ``None`` usa o default de producao. Aceitar ``None`` e' necessario
        porque ``AdminState`` repassa o argumento injetavel direto, e
        ``Path(None)`` estoura com TypeError no construtor -- o painel nao
        subia.
        """
        self._state_dir = Path(state_dir) if state_dir is not None else DEFAULT_STATE_DIR
        self._packages_dir = (Path(packages_dir) if packages_dir is not None
                              else DEFAULT_PACKAGES_DIR)
        self._extra_packages = tuple(extra_packages_dirs)
        self._health_timeout = health_timeout

    # -- caminhos ----------------------------------------------------------

    @property
    def requests_dir(self) -> Path:
        """Diretorio observado por ``james-installer.path``."""
        return self._state_dir / "requests"

    def _status_path(self, component_id: str) -> Path:
        """JSON onde o instalador grava o resultado."""
        return self._state_dir / f"{component_id}.json"

    def _log_path(self, component_id: str) -> Path:
        """Log legivel da instalacao."""
        return self._state_dir / f"{component_id}.log"

    def _request_path(self, component_id: str) -> Path:
        """Pedido pendente do painel."""
        # O nome vem do codigo (nunca do usuario), mas sanitizamos de qualquer
        # forma: um request com ".." escreveria fora de requests/.
        safe = re.sub(r"[^a-z0-9_-]", "", component_id.lower()) or "job"
        return self.requests_dir / f"{safe}.request"

    def ensure_dirs(self) -> None:
        """Cria os diretorios de trabalho (idempotente)."""
        self.requests_dir.mkdir(parents=True, exist_ok=True)

    # -- estado ------------------------------------------------------------

    def find_bundle(self, component: Component) -> Path | None:
        """Primeira pasta de pacote que contem o binario esperado.

        Nunca levanta por causa de permissao. ``EXTRA_PACKAGES_DIRS`` inclui
        ``/home/hub`` (a pasta onde o operador largaria um pendrive/pacote a
        mao), e ``Path.is_dir()`` levanta ``PermissionError`` quando um
        diretorio do caminho nao e' atravessavel -- nao devolve ``False``. Era
        o que derrubava o painel inteiro com 500 na imagem: o servico roda como
        ``hub``, cuja home e' ``/var/lib/hub``, e ``/home/hub`` existia sem
        permissao para ele.
        """
        candidates = [self._packages_dir / component.component_id]
        for base in self._extra_packages:
            if not _is_dir(base):
                continue
            try:
                entries = sorted(base.iterdir())
            except OSError:
                continue
            for entry in entries:
                candidates.append(entry / "james-packages" / component.component_id)
                candidates.append(entry / "packages" / component.component_id)
                candidates.append(entry / component.component_id)
        # O pacote pode trazer o binario com o nome do James
        # (sherpa-onnx-wake) ou o oficial da release
        # (sherpa-onnx-keyword-spotter). A pasta e' a mesma; o instalador
        # renomeia.
        binary_name = Path(component.binary).name
        also = {"sherpa-onnx-wake": ("sherpa-onnx-keyword-spotter",),
                "llama-server": ("llama-server-musl",),
                "kokoro-server": ("kokoro_server.py",)}.get(binary_name, ())
        for candidate in candidates:
            if _is_file(candidate / binary_name):
                return candidate
            if any(_is_file(candidate / name) for name in also):
                return candidate
            if _is_dir(candidate / "models"):
                return candidate
        return None

    def _health_ok(self, component: Component) -> bool:
        """``True`` quando o servico responde 2xx no ``/health``."""
        if not component.health_url:
            return True
        try:
            with urllib.request.urlopen(component.health_url,
                                        timeout=self._health_timeout) as response:
                return 200 <= int(response.status) < 300
        except (urllib.error.URLError, OSError, ValueError):
            return False

    def _read_status(self, component_id: str) -> dict:
        """Ultimo resultado gravado pelo instalador (``{}`` se ausente)."""
        try:
            payload = json.loads(self._status_path(component_id).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _pending_request(self, component: Component) -> dict | None:
        """Pedido ainda nao processado, ou ``None``.

        Um pedido muito antigo e' ignorado: se a unit nao estiver instalada, o
        arquivo ficaria para sempre e o painel mostraria "instalando" sem fim.
        """
        path = self._request_path(component.component_id)
        try:
            stat = path.stat()
        except OSError:
            return None
        if time.time() - stat.st_mtime > REQUEST_TTL_S:
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"by": "?", "ts": stat.st_mtime}
        return payload if isinstance(payload, dict) else {"by": "?", "ts": stat.st_mtime}

    def status(self, component: Component, check_health: bool = True) -> ComponentStatus:
        """Estado atual de um componente."""
        primary_ok = _is_file(Path(component.binary))
        binary_ok = primary_ok or any(_is_file(Path(path)) for path in
                                      component.alternate_binaries)
        # Quando o binario vem de um caminho alternativo do sistema (ex.:
        # /usr/bin/arecord do alsa-utils), os arquivos do pacote offline nao
        # sao necessarios.
        missing = ([] if binary_ok and not primary_ok else
                   [path for path in component.required_paths
                    if not _path_present(Path(path))])
        bundle = self.find_bundle(component)
        result = ComponentStatus(component_id=component.component_id,
                                 name=component.name, purpose=component.purpose,
                                 state=STATE_ABSENT,
                                 required_missing=missing,
                                 bundle_found=str(bundle) if bundle else None,
                                 can_install=bundle is not None)

        request = self._pending_request(component)
        if request is not None:
            result.state = STATE_QUEUED
            result.detail = ("pedido por %s; aguardando o instalador do sistema"
                             % (request.get("requested_by") or "?"))
            return result

        recorded = self._read_status(component.component_id)
        recorded_state = str(recorded.get("state") or "")
        recorded_ts = float(recorded.get("finished_ts") or 0)

        if not binary_ok:
            # Nada instalado = ABSENT. PARTIAL e' ter o programa mas nao os
            # modelos (ou o contrario): a instalacao comecou e nao terminou.
            if not missing:
                result.state = STATE_ABSENT
                result.detail = f"falta o programa {component.binary}"
            else:
                result.state = STATE_ABSENT
                result.detail = (f"nao instalado (falta {component.binary} "
                                 f"e {', '.join(missing)})")
            if recorded_state == STATE_FAILED and recorded_ts >= self._binary_mtime(component):
                result.state = STATE_FAILED
                result.detail = str(recorded.get("message") or "a instalacao falhou")
            return result

        if missing:
            result.state = STATE_PARTIAL
            result.detail = "faltam arquivos: " + ", ".join(missing)
            return result

        if check_health and not self._health_ok(component):
            result.state = STATE_STOPPED
            result.detail = ("programa instalado, mas o servico nao responde"
                             + (f" em {component.health_url}" if component.health_url else ""))
            return result

        result.state = STATE_INSTALLED
        result.detail = "instalado e respondendo" if component.health_url else "instalado"
        result.can_install = False
        return result

    @staticmethod
    def _binary_mtime(component: Component) -> float:
        """mtime do binario, ou 0 quando ele nao existe."""
        try:
            return Path(component.binary).stat().st_mtime
        except OSError:
            return 0.0

    def all_status(self, check_health: bool = True) -> list[ComponentStatus]:
        """Estado de todos os componentes."""
        return [self.status(component, check_health=check_health)
                for component in COMPONENTS]

    # -- acoes -------------------------------------------------------------

    def request_install(self, component_id: str, username: str) -> dict:
        """Grava o pedido de instalacao; a unit de sistema faz o resto.

        Devolve o conteudo do pedido. ``ValueError`` quando nao ha' pacote local
        (pedir assim mesmo deixaria o painel "instalando" para sempre).
        """
        component = get_component(component_id)
        status = self.status(component)
        if status.state in (STATE_QUEUED,):
            raise ValueError("ja' existe um pedido de instalacao em andamento")
        if status.state == STATE_INSTALLED:
            raise ValueError(f"{component.name} ja' esta' instalado")
        bundle = self.find_bundle(component)
        if bundle is None:
            raise ValueError(
                f"pacote do {component.name} nao encontrado. {component.bundle_hint} "
                "Depois use 'Verificar de novo'.")

        self.ensure_dirs()
        payload = {"component_id": component.component_id,
                   "requested_by": username,
                   "requested_ts": int(time.time()),
                   "bundle": str(bundle)}
        self._write_request(component_id, payload)
        return {"component_id": component_id, "state": STATE_QUEUED,
                "bundle": str(bundle)}

    def request_install_files(self, component_id: str, username: str,
                              files: list[Path],
                              wheelhouse: Path | None = None) -> dict:
        """Pede instalacao a partir de arquivos ja' baixados pelo painel.

        Diferente de ``request_install``: aqui nao precisa de "pacote" no disco,
        porque os modelos vieram da rede (ou de uma copia local) e estao em
        ``<state>/downloads/<id>/``. O instalador recebe a lista exata -- nao
        adivinha o que pegar no diretorio.
        """
        component = get_component(component_id)
        self.ensure_dirs()
        payload = {"component_id": component.component_id,
                   "requested_by": username,
                   "requested_ts": int(time.time()),
                   "downloaded": [str(path) for path in files],
                   "wheelhouse": str(wheelhouse) if wheelhouse else ""}
        return self._write_request(component_id, payload)

    def request_model_promotion(self, username: str, files: list[Path],
                                save_as: str) -> dict:
        """Pede a instalacao de um ``.gguf`` baixado em ``/models``."""
        if not files:
            raise ValueError("nenhum arquivo baixado para instalar")
        self.ensure_dirs()
        payload = {"component_id": "model", "requested_by": username,
                   "requested_ts": int(time.time()),
                   "downloaded": [str(path) for path in files],
                   "save_as": save_as}
        return self._write_request("model", payload)

    def _write_request(self, job_id: str, payload: dict) -> dict:
        """Grava o pedido de forma atomica e devolve o conteudo."""
        path = self._request_path(job_id)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        logger.info("pedido de instalacao de %s gravado em %s", job_id, path)
        return payload

    def log(self, component_id: str) -> dict:
        """Status gravado + ultimas linhas do log de instalacao."""
        component = get_component(component_id)
        lines: list[str] = []
        try:
            text = self._log_path(component_id).read_text(encoding="utf-8",
                                                          errors="replace")
            lines = text.splitlines()[-80:]
        except OSError:
            pass
        return {"component_id": component_id,
                "status": self._read_status(component_id),
                "log": lines}


def describe_state(state: str) -> str:
    """Rotulo curto em portugues para o estado."""
    return {
        STATE_INSTALLED: "instalado",
        STATE_STOPPED: "parado",
        STATE_ABSENT: "nao instalado",
        STATE_PARTIAL: "incompleto",
        STATE_QUEUED: "instalando",
        STATE_INSTALLING: "instalando",
        STATE_FAILED: "falhou",
    }.get(state, state)
