"""Interface web administrativa do Hub (GDS secao 13 e 15).

Serve em porta separada do ``hub/api.py`` e trata o que muda sem reboot:
aparelhos, saudacoes, ``models.json``, ``priorities.json`` e o rebuild do
``sessions.db``. Troca de perfil de hardware continua sendo boot-time.

**Dois papeis.** O painel e' usado por duas pessoas diferentes:

``user``   o morador. Aparelhos (nome, ligar/desligar, saudacao, saida de
           audio), textos das saudacoes, a propria senha, o status e o rebuild.
           Nunca ve' chave de API, modelo, prioridade, rede ou outras contas.

``admin``  quem administra. Tudo do morador, mais ``models.json``,
           ``priorities.json``, criar/remover contas e trocar senhas alheias,
           rotacionar ``api_key`` de aparelho e mudar onde o painel escuta.

A separacao e' aplicada **no servidor**, em ``_require_auth(minimum_role=...)``:
o HTML das secoes proibidas nem e' enviado ao navegador. Esconder por CSS nao
seria seguranca.

Onde ficam as contas: ``admin.json`` continua guardando a conta **raiz** (a que
existe desde a instalacao) junto com ``listen_host``/``listen_port``. As demais
contas, criadas pelo painel, ficam em ``users.json`` (``hub.users``). Essa conta
raiz nunca pode ser removida nem rebaixada pelo painel -- e' ela que garante que
haja sempre um jeito de entrar.

Seguranca: senha em PBKDF2-HMAC-SHA256 (600k iteracoes) comparada em tempo
constante, sessao em cookie HMAC-assinado (``HttpOnly``, ``SameSite=Strict``,
``Path=/admin``), token CSRF em toda escrita, rate limit de login por IP e
recusa de ``listen_host`` fora da rede local.
"""

from __future__ import annotations

import hashlib
import hmac
import http.cookies
import http.server
import json
import logging
import os
import secrets
import sys
import threading
import time
import urllib.parse
from pathlib import Path, PurePosixPath

from hub import __version__
from hub import hubclient, rawlog
from hub.admin_ui import (ALLOWED_NEXT as UI_ALLOWED_NEXT, NEXT_CHAT,
                           html_dashboard, html_login)
from hub.chat_ui import html_chat
from hub.catalog import Catalog, DownloadItem
from hub.components import (STATE_ABSENT, STATE_INSTALLED, STATE_QUEUED,
                            ComponentManager, describe_state,
                            libc_flavour, python_env_problem)
from hub.downloader import DownloadManager, DownloadError
from hub.device_editor import OUTPUT_TYPES, DeviceEditor
from hub.greeting_editor import GreetingEditor
from hub.greetings import GreetingSelector
from hub.internet_editor import InternetEditor
from hub.schema import validate_json_schema
from hub.users import (ROLE_ADMIN, ROLE_USER, UserStore, parse_password_hash,
                       role_at_least, validate_password, validate_username,
                       verify_password)

logger = logging.getLogger(__name__)

SECRET_PATH = Path("/etc/hub/secret")
SESSION_COOKIE = "hub_admin_session"
COOKIE_PATH = "/admin"
PBKDF2_PREFIX = "pbkdf2_sha256"
DEFAULT_SESSION_TTL_S = 3600
DEFAULT_LISTEN_HOST = "127.0.0.1"
# 8080 e do hub.api e 8081-8083 sao as portas dos modelos em models.json;
# o painel fica acima da faixa reservada para nao colidir com um llama-server.
DEFAULT_LISTEN_PORT = 8090
MAX_LOGIN_FAILURES = 5
LOGIN_WINDOW_S = 60.0
MAX_BODY_BYTES = 1024 * 1024
# Teto de uma mensagem na pagina de conversa. Acima disso e' colagem de arquivo,
# nao pergunta -- e o contexto do modelo nao comporta de qualquer forma.
MAX_CHAT_CHARS = 4000
PRIORITY_LEVELS = frozenset({"low", "normal", "high"})
PRIORITIES_SECTIONS = ("by_model", "by_device", "aging", "retention")
# Para onde o painel manda a pergunta da pagina de conversa. Loopback: o Hub
# esta' na mesma maquina. A variavel de ambiente existe para quem roda o painel
# em outra porta (teste, ou Hub com --port).
HUB_URL_ENV = "JAMES_HUB_URL"
# Aparelho dedicado ao chat por texto. Ter um id proprio e' o que separa a
# conversa do navegador das conversas faladas dos comodos: a janela e o
# historico sao por aparelho, entao sem isto o texto cairia dentro da conversa
# da sala (e a tela mostraria o que foi falado la').
CHAT_DEVICE_ID = "chat"
# Estado da anti-repeticao das saudacoes do chat. Arquivo PROPRIO: o Hub e o
# painel sao processos separados, e o `_PERSIST_LOCK` do hub.greetings so'
# serializa dentro de um processo. Dois processos gravando o mesmo JSON
# perderiam atualizacoes um do outro. Este arquivo e' so' do painel, dentro de
# /var/lib/hub (o unico diretorio de estado que o admin.service pode escrever
# alem de /config e /memoria).
CHAT_GREETING_STATE = "/var/lib/hub/chat_greeting.json"

# Identificacao da imagem, escrita pelo build (scripts/build-image.sh).
# Serve para responder "que imagem e' esta?" SEM console e SEM senha: o numero
# aparece na propria tela de login e pode ser comparado com o "Build:" do
# credentials.txt que veio junto.
IMAGE_BUILD_FILE = "/etc/james-build"
# Nome do cookie/parametro que leva o destino depois do login.
NEXT_FIELD = "next"
# Paginas do proprio painel que podem ser destino de um login. A lista mora em
# `hub.admin_ui` porque o formulario tambem precisa dela (para escrever o campo
# escondido com o destino certo); duplicar aqui faria as duas divergirem.
ALLOWED_NEXT = UI_ALLOWED_NEXT
BANNER = ("Alteracoes em models.json/priorities.json exigem restart do Hub "
          "(systemctl restart hub) para ter efeito.")
# Rota de escrita -> onde guardar o resultado, para o log nao precisar de
# if/elif por handler.
SESSION_COOKIE_NAME = SESSION_COOKIE

def _ready_to_install(component_id: str, files: list[Path]) -> bool:
    """``True`` quando os arquivos bastam para aquele destino.

    O Kokoro precisa de um modelo (``.onnx``) e do pacote de vozes (``.bin``).
    Sem essa checagem o painel pediria a instalacao logo apos o primeiro envio e
    o instalador falharia dizendo que falta o outro arquivo -- um erro que
    parece defeito do sistema, mas e' so' ordem de chegada.
    """
    if component_id == "model":
        return any(path.suffix == ".gguf" for path in files)
    if component_id == "kokoro":
        suffixes = {path.suffix for path in files}
        return ".onnx" in suffixes and ".bin" in suffixes
    if component_id == "wakeword":
        # Um .zip traz o modelo inteiro; o envio avulso so' fecha quando as
        # quatro partes (encoder, decoder, joiner, tokens) estao no disco.
        names = {path.name.lower() for path in files}
        if any(name.endswith(".zip") for name in names):
            return True
        def _has(prefix: str) -> bool:
            return any(name.startswith(prefix) for name in names)
        return (_has("encoder") and _has("decoder") and _has("joiner")
                and "tokens.txt" in names)
    return bool(files)


def _component(component_id: str):
    """Componente do catalogo pelo id (atalho para leitura)."""
    from hub.components import get_component
    return get_component(component_id)


def _is_local_host(host: str) -> bool:
    """``True`` para loopback, wildcard de LAN ou endereco RFC1918.

    O painel existe para o morador ajustar o sistema sem terminal, entao ele
    precisa ser acessivel dos computadores da casa - mas NUNCA da internet.
    Aceitos:

      ``127.0.0.1`` / ``localhost`` / ``::1``  so' a propria maquina
      ``0.0.0.0``                              todas as interfaces locais
      ``10/8``, ``172.16/12``, ``192.168/16``    a rede da casa
      ``169.254/16``                            link-local (sem DHCP)

    Qualquer outro endereco (inclusive um IP publico) e' recusado: o painel
    nao tem TLS e trafega senha e chave de sessao em texto claro.
    """
    name = (host or "").strip()
    if name in ("localhost", "::1", "127.0.0.1", "0.0.0.0"):
        return True
    try:
        numbers = [int(part) for part in name.split(".")]
    except ValueError:
        return False
    if len(numbers) != 4 or any(n < 0 or n > 255 for n in numbers):
        return False
    first, second = numbers[0], numbers[1]
    return (first == 10 or (first == 172 and 16 <= second <= 31)
            or (first == 192 and second == 168)
            or (first == 169 and second == 254))


def _parse_priority_hash(password_hash: str) -> tuple[str, int, bytes, bytes] | None:
    """Decompoe ``pbkdf2_sha256$iter$salt$hash``; ``None`` se malformado.

    Mantido como fachada de ``hub.users.parse_password_hash``: o formato de hash
    e' o mesmo nos dois arquivos (``admin.json`` e ``users.json``) e nao deve
    existir uma segunda implementacao para divergir.
    """
    parsed = parse_password_hash(password_hash)
    if parsed is None:
        return None
    iterations, salt, digest = parsed
    return PBKDF2_PREFIX, iterations, salt, digest


def safe_next(target: str) -> str:
    """Destino pos-login, se estiver na lista fechada; senao ``""``.

    ``next`` chega da URL **e** do formulario, os dois controlados pelo
    navegador. Aceitar qualquer valor seria um redirecionamento aberto: um link
    ``/admin/login?next=https://outro.site`` faria a pessoa digitar a senha
    aqui e cair num site parecido, ja' autenticada. A lista e' fechada
    (``ALLOWED_NEXT``) justamente para nao depender de analisar a string.
    """
    return target if target in ALLOWED_NEXT else ""


class AdminState:
    """Configuracao, sessoes e acesso aos arquivos editaveis da interface web.

    ``hub_state`` e opcional: sem ele a interface continua servindo os editores
    e apenas o painel de metricas/rebuild fica em modo degradado.
    """

    def __init__(self, config_dir: str, memoria_dir: str, schema_dir: str,
                 hub_state=None, secret_path: str | None = None,
                 components_dir: str | None = None,
                 hub_url: str | None = None,
                 chat_timeout: float | None = None,
                 chat_greeting_state: str | None = None,
                 image_build_path: str | None = None) -> None:
        """Carrega ``admin.json`` e a chave HMAC; ``ValueError``/``RuntimeError``.

        ``secret_path``, ``components_dir``, ``hub_url`` e ``chat_timeout`` sao
        injetaveis para testes, como ``cache_dir`` em
        ``greetings.GreetingSelector``: ``None`` usa os defaults de producao
        (``/etc/hub/secret``, ``/var/lib/hub/components``,
        ``http://127.0.0.1:8080``).
        """
        self._config_dir = Path(config_dir)
        self._memoria_dir = Path(memoria_dir)
        self._schema_dir = Path(schema_dir)
        self._secret_path = SECRET_PATH if secret_path is None else Path(secret_path)
        self._hub_url = (hub_url or os.environ.get(HUB_URL_ENV)
                         or hubclient.DEFAULT_HUB_URL)
        self._chat_timeout = (hubclient.DEFAULT_TIMEOUT_S if chat_timeout is None
                              else float(chat_timeout))
        self._chat_greeting_state = Path(chat_greeting_state
                                         or CHAT_GREETING_STATE)
        self._image_build_path = Path(image_build_path or IMAGE_BUILD_FILE)
        self._image_build_cache: tuple[float, str] | None = None
        self.hub_state = hub_state
        self._config, self._raw_config = self._load_config()
        self._config_stamp = self._config_file_stamp()
        self._secret = self._load_secret()
        self._sessions: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._csrf_secret = os.urandom(32)
        self._login_attempts: dict[str, list[float]] = {}
        self._models_path = self._config_dir / "models.json"
        self._priorities_path = self._config_dir / "priorities.json"
        self._models_schema = self._load_models_schema()
        # Contas que nao sao a raiz e os dois arquivos que o morador edita.
        self.users = UserStore(self._config_dir)
        self.devices = DeviceEditor(self._config_dir / "devices.json")
        self.greetings = GreetingEditor(self._config_dir / "greetings.yaml")
        # O botao "busca pela internet" do painel so' troca o `enabled` de
        # /config/internet.yaml; o Hub le' o arquivo a cada consulta.
        self.internet = InternetEditor(self._config_dir / "internet.yaml")
        self.components = ComponentManager(state_dir=components_dir)  # None = padrao
        state_root = (Path(components_dir) if components_dir is not None
                      else Path("/var/lib/hub/components"))
        # O cache do catalogo e' escrito pelo painel (usuario hub). O diretorio
        # de estado em si e' root:hub de proposito -- para o painel nao poder
        # trocar os arquivos que o instalador grava -- entao o cache mora num
        # subdiretorio proprio, que e' hub:hub.
        self.catalog = Catalog(self._config_dir, state_root / "cache")
        self.downloads = DownloadManager(state_root / "downloads")
        # Intencao "instalar quando o download terminar", por componente.
        self._pending_install: dict[str, str] = {}
        self._watcher = threading.Thread(target=self._watch_downloads,
                                         name="admin-downloads", daemon=True)
        self._watcher.start()

    # -- configuracao ------------------------------------------------------

    def _config_file_stamp(self) -> tuple[int, int] | None:
        """``(mtime_ns, tamanho)`` do ``admin.json``, ou ``None`` se ilegivel.

        Serve para detectar que o arquivo mudou por fora -- o caso real e'
        ``james-reset-admin-password``, que reescreve o hash enquanto o painel
        esta' rodando. Sem esta checagem a senha nova so' valia depois de
        reiniciar o servico, e o operador que esquecia (ou cujo restart
        travava) concluia que o reset nao funcionou.
        """
        try:
            stat = (self._config_dir / "admin.json").stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def _refresh_config_if_changed(self) -> None:
        """Recarrega ``admin.json`` quando ele muda no disco.

        Deliberadamente tolerante: se o arquivo estiver sendo reescrito no
        momento da leitura, ou se ficar invalido, mantem a configuracao em
        memoria e apenas registra o aviso. Derrubar o painel por causa de uma
        edicao manual ruim seria pior do que continuar com a senha antiga.
        """
        stamp = self._config_file_stamp()
        if stamp is None or stamp == self._config_stamp:
            return
        try:
            config, raw = self._load_config()
        except ValueError as exc:
            logger.warning("admin.json mudou mas nao pode ser lido (%s); "
                           "mantendo a configuracao anterior", exc)
            # Marca como visto para nao repetir o aviso a cada login.
            self._config_stamp = stamp
            return
        # listen_host/listen_port NAO passam a valer aqui: o socket ja' esta'
        # ligado. Só o que muda em memoria (senha, usuario, ttl) e' util sem
        # reiniciar -- e' exatamente o que o reset de senha precisa.
        with self._lock:
            self._config, self._raw_config = config, raw
            self._config_stamp = stamp
        logger.info("admin.json recarregado (senha/usuario/ttl em vigor)")

    def _load_config(self) -> tuple[dict, dict]:
        """Le e valida ``admin.json``.

        Devolve ``(config_normalizada, payload_cru)``. O payload cru e' guardado
        para que trocar a senha da conta raiz ou o endereco de escuta regrave o
        arquivo **preservando** qualquer chave que nao conhecemos -- um admin.json
        editado a mao nao pode perder campos a cada gravacao.
        """
        path = self._config_dir / "admin.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ValueError(f"{path}: nao foi possivel ler ({exc})") from None
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}: JSON invalido ({exc})") from None

        if not isinstance(payload, dict):
            raise ValueError(f"{path}: esperado um objeto JSON")
        for key in ("username", "password_hash"):
            if not isinstance(payload.get(key), str) or not payload[key]:
                raise ValueError(f"{path}: campo {key!r} obrigatorio")
        if _parse_priority_hash(payload["password_hash"]) is None:
            raise ValueError(f"{path}: password_hash em formato invalido")
        ttl = payload.get("session_ttl_s", DEFAULT_SESSION_TTL_S)
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl <= 0:
            raise ValueError(f"{path}: session_ttl_s deve ser numero positivo")
        host = payload.get("listen_host", DEFAULT_LISTEN_HOST)
        if not isinstance(host, str) or not _is_local_host(host):
            raise ValueError(
                f"{path}: listen_host {host!r} nao e loopback nem RFC1918")
        port = payload.get("listen_port", DEFAULT_LISTEN_PORT)
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError(f"{path}: listen_port invalido")
        return ({"username": payload["username"],
                 "password_hash": payload["password_hash"],
                 "session_ttl_s": float(ttl), "listen_host": host,
                 "listen_port": port},
                payload)

    def _load_secret(self) -> bytes:
        """Le (ou gera) a chave HMAC do cookie em ``self._secret_path``."""
        path = self._secret_path
        if path.is_file():
            try:
                secret = bytes.fromhex(path.read_text(encoding="utf-8").strip())
            except (OSError, ValueError) as exc:
                raise RuntimeError(f"{path}: segredo ilegivel ({exc})") from None
            if not secret:
                raise RuntimeError(f"{path}: segredo vazio")
            return secret

        parent = path.parent
        if not parent.is_dir():
            raise RuntimeError(
                f"{parent} nao existe; crie o diretorio e o segredo antes de subir o admin")
        if not os.access(str(parent), os.W_OK):
            raise RuntimeError(f"{parent} sem permissao de escrita para gerar o segredo")
        secret = secrets.token_bytes(64)
        try:
            with os.fdopen(os.open(str(path),
                                   os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
                           "w", encoding="utf-8") as handle:
                handle.write(secret.hex() + "\n")
        except OSError as exc:
            raise RuntimeError(f"nao foi possivel gravar {path}: {exc}") from None
        logger.warning("segredo novo gerado em %s", path)
        return secret

    def _load_models_schema(self) -> dict:
        """Carrega o schema do registry uma unica vez."""
        path = self._schema_dir / "models.schema.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ValueError(f"{path}: schema ausente ({exc})") from None
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}: schema invalido ({exc})") from None

    @property
    def config_username(self) -> str:
        """Usuario canonico de ``admin.json`` (usado ao abrir a sessao)."""
        return str(self._config["username"])

    @property
    def listen_host(self) -> str:
        """Host de escuta configurado."""
        return str(self._config["listen_host"])

    @property
    def listen_port(self) -> int:
        """Porta de escuta configurada."""
        return int(self._config["listen_port"])

    # -- autenticacao ------------------------------------------------------

    def role_of(self, username: str) -> str | None:
        """Papel atual de ``username``, ou ``None`` se a conta nao existe.

        A conta de ``admin.json`` e' sempre ``admin`` -- e' a raiz, criada na
        instalacao. Ela nao aparece em ``users.json`` e nao pode ser rebaixada
        nem removida pelo painel, para que nunca falte um jeito de entrar.
        """
        name = (username or "").strip()
        if not name:
            return None
        if name == self.config_username:
            return ROLE_ADMIN
        account = self.users.get(name)
        return None if account is None else str(account["role"])

    def authenticate(self, username: str, password: str) -> str | None:
        """Devolve o papel quando as credenciais conferem, senao ``None``.

        Verifica a conta raiz primeiro e depois ``users.json``. As duas
        comparacoes usam ``hmac.compare_digest``.
        """
        name = (username or "").strip()
        password = password or ""
        if not name:
            return None

        # Antes de comparar: o hash pode ter sido trocado por
        # james-reset-admin-password com o painel ainda rodando.
        self._refresh_config_if_changed()

        if name == self.config_username:
            root_ok = verify_password(password, str(self._config["password_hash"]))
            return ROLE_ADMIN if root_ok else None

        role = self.users.authenticate(name, password)
        if role is not None:
            return role
        # Comparacao extra para nao revelar, pelo tempo, se o nome existe.
        verify_password(password, str(self._config["password_hash"]))
        return None

    def check_password(self, username: str, password: str) -> bool:
        """Compatibilidade: ``True`` quando a conta e a senha conferem."""
        return self.authenticate(username, password) is not None

    def create_session(self, username: str, role: str | None = None) -> tuple[str, float]:
        """Cria a sessao e devolve ``(token, expires_ts)``."""
        token = secrets.token_urlsafe(32)
        expires = time.time() + float(self._config["session_ttl_s"])
        resolved = role or self.role_of(username) or ROLE_USER
        with self._lock:
            self._sessions[token] = {"user": username, "role": resolved,
                                     "expires_ts": expires}
        logger.info("sessao criada para %s (%s)", username, resolved)
        return token, expires

    def validate_session(self, token: str) -> dict | None:
        """Sessao valida como ``{"user", "role", "expires_ts"}``, ou ``None``."""
        if not token:
            return None
        now = time.time()
        with self._lock:
            for key in [k for k, v in self._sessions.items() if v["expires_ts"] <= now]:
                self._sessions.pop(key, None)
            session = self._sessions.get(token)
            if session is None or session["expires_ts"] <= now:
                return None
            return dict(session)

    def invalidate_user(self, username: str, keep_token: str | None = None) -> int:
        """Derruba as sessoes de uma conta; devolve quantas caiu.

        Chamado quando a senha muda, o papel muda ou a conta e' removida. Sem
        isso, um ``user`` promovido continuaria com sessao de ``user`` ate'
        expirar -- e uma conta removida continuaria navegando.

        ``keep_token`` preserva uma sessao: quando a propria pessoa troca a
        senha, seria hostil derrubar a aba em que ela acabou de digitar.
        """
        name = (username or "").strip()
        with self._lock:
            doomed = [k for k, v in self._sessions.items()
                      if v["user"] == name and k != keep_token]
            for key in doomed:
                self._sessions.pop(key, None)
        if doomed:
            logger.info("%d sessao(oes) de %s encerrada(s)", len(doomed), name)
        return len(doomed)

    def invalidate_all(self) -> int:
        """Derruba todas as sessoes; devolve quantas caiu."""
        with self._lock:
            count = len(self._sessions)
            self._sessions.clear()
        logger.info("%d sessao(oes) encerrada(s) em massa", count)
        return count

    def delete_session(self, token: str) -> None:
        """Remove a sessao, se existir."""
        with self._lock:
            self._sessions.pop(token, None)

    def sign_cookie(self, token: str, expires_ts: float) -> str:
        """Assina ``token:expires`` com HMAC-SHA256."""
        payload = f"{token}:{int(expires_ts)}"
        signature = hmac.new(self._secret, payload.encode("utf-8"),
                             hashlib.sha256).hexdigest()
        return f"{payload}:{signature}"

    def resolve_cookie(self, cookie_value: str) -> tuple[str, str, str] | None:
        """Valida o cookie e devolve ``(username, role, token)`` ou ``None``.

        O papel e' relido da conta **a cada requisicao**, nao vem do cookie: um
        administrador rebaixado a morador perde o poder na hora, sem esperar a
        sessao expirar. Se a conta sumiu, a sessao e' descartada.
        """
        if not isinstance(cookie_value, str) or not cookie_value:
            return None
        parts = cookie_value.split(":")
        if len(parts) != 3:
            return None
        token, raw_expires, signature = parts
        try:
            expires_ts = int(raw_expires)
        except ValueError:
            return None

        expected = hmac.new(self._secret, f"{token}:{expires_ts}".encode("utf-8"),
                            hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            return None
        if expires_ts <= time.time():
            return None

        session = self.validate_session(token)
        if session is None:
            return None
        current_role = self.role_of(session["user"])
        if current_role is None:
            self.delete_session(token)
            return None
        if current_role != session["role"]:
            # Papel mudou depois do login: a sessao antiga nao vale mais.
            self.delete_session(token)
            logger.info("sessao de %s invalidada: papel mudou de %s para %s",
                        session["user"], session["role"], current_role)
            return None
        return str(session["user"]), current_role, token

    def make_csrf_token(self, session_token: str) -> str:
        """Token CSRF ligado a sessao (muda se a sessao for recriada)."""
        with self._lock:
            session = self._sessions.get(session_token)
            if session is None:
                return ""
            payload = f"{session_token}:{int(session['expires_ts'])}".encode("utf-8")
            return hmac.new(self._csrf_secret, payload, hashlib.sha256).hexdigest()

    def verify_csrf_token(self, session_token: str, csrf_token: str) -> bool:
        """Confere o token CSRF em tempo constante."""
        if not isinstance(csrf_token, str) or not csrf_token:
            return False
        with self._lock:
            session = self._sessions.get(session_token)
            if session is None:
                return False
            payload = f"{session_token}:{int(session['expires_ts'])}".encode("utf-8")
            expected = hmac.new(self._csrf_secret, payload, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, csrf_token)

    # -- rate limit --------------------------------------------------------

    def login_retry_after(self, ip: str) -> int:
        """Segundos de bloqueio restantes para ``ip`` (0 quando liberado)."""
        now = time.time()
        with self._lock:
            attempts = [stamp for stamp in self._login_attempts.get(ip, [])
                        if now - stamp < LOGIN_WINDOW_S]
            if attempts:
                self._login_attempts[ip] = attempts
            else:
                self._login_attempts.pop(ip, None)
            if len(attempts) < MAX_LOGIN_FAILURES:
                return 0
            return max(int(LOGIN_WINDOW_S - (now - attempts[0])) + 1, 1)

    def login_attempts_left(self, ip: str) -> int:
        """Quantas tentativas ainda cabem na janela antes do bloqueio.

        Serve para avisar depois de um erro: "restam 3 tentativas" e' o que faz
        a pessoa parar e conferir a senha, em vez de esgotar as cinco e cair num
        bloqueio de 60 s que tambem recusa a senha correta.
        """
        now = time.time()
        with self._lock:
            attempts = [stamp for stamp in self._login_attempts.get(ip, [])
                        if now - stamp < LOGIN_WINDOW_S]
            return max(MAX_LOGIN_FAILURES - len(attempts), 0)

    def note_login_failure(self, ip: str) -> None:
        """Registra a falha de login do IP."""
        now = time.time()
        with self._lock:
            attempts = [stamp for stamp in self._login_attempts.get(ip, [])
                        if now - stamp < LOGIN_WINDOW_S]
            attempts.append(now)
            self._login_attempts[ip] = attempts

    def clear_login_failures(self, ip: str) -> None:
        """Zera o contador do IP apos um login bem-sucedido."""
        with self._lock:
            self._login_attempts.pop(ip, None)

    # -- arquivos editaveis ------------------------------------------------

    def read_models(self) -> dict:
        """Conteudo atual de ``models.json`` (``{}`` se ilegivel)."""
        return self._read_json(self._models_path)

    def read_priorities(self) -> dict:
        """Conteudo atual de ``priorities.json`` (``{}`` se ilegivel)."""
        return self._read_json(self._priorities_path)

    @staticmethod
    def _read_json(path: Path) -> dict:
        """Le um JSON, devolvendo ``{}`` quando ausente ou invalido."""
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("%s ilegivel (%s); devolvendo vazio", path, exc)
            return {}
        return payload if isinstance(payload, dict) else {}

    def validate_models(self, payload: dict) -> list[str]:
        """Valida ``models.json`` contra o schema do registry."""
        return validate_json_schema(payload, self._models_schema)

    def validate_priorities(self, payload: dict) -> list[str]:
        """Validacao estrutural de ``priorities.json``."""
        if not isinstance(payload, dict):
            return ["$: esperado um objeto JSON"]
        errors = [f"$: campo obrigatorio faltando: {section!r}"
                  for section in PRIORITIES_SECTIONS if section not in payload]
        for section in ("by_model", "by_device"):
            values = payload.get(section)
            if values is None:
                continue
            if not isinstance(values, dict):
                errors.append(f"$.{section}: esperado objeto")
                continue
            errors.extend(
                f"$.{section}.{name}: {level!r} nao esta em {sorted(PRIORITY_LEVELS)}"
                for name, level in values.items() if level not in PRIORITY_LEVELS)
        for section in ("aging", "retention"):
            if payload.get(section) is not None and not isinstance(payload[section], dict):
                errors.append(f"$.{section}: esperado objeto")
        return errors

    def write_models(self, payload: dict) -> None:
        """Grava ``models.json`` de forma atomica."""
        self._write_json(self._models_path, payload)

    def write_priorities(self, payload: dict) -> None:
        """Grava ``priorities.json`` de forma atomica."""
        self._write_json(self._priorities_path, payload)

    @staticmethod
    def _write_json(path: Path, payload: dict) -> None:
        """Grava ``payload`` via ``tmp`` + ``os.replace``."""
        tmp_path = path.with_name(path.name + ".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
        os.replace(tmp_path, path)

    # -- metricas ----------------------------------------------------------

    def metrics(self) -> dict:
        """Painel read-only; modo degradado quando ``hub_state`` nao foi injetado."""
        state = self.hub_state
        if state is None:
            return {"degraded": True, "reason": "hub_state nao injetado"}
        models = {}
        for model in state.registry.all():
            name = str(model.get("name"))
            queue = state.queues.get(name)
            models[name] = {"available": True,
                            "queue_size": queue.size() if queue is not None else 0,
                            "queue_capacity": int(model.get("max_queue", 0) or 0)}
        try:
            stats = state.memory.stats()
        except Exception:
            stats = {}
            logger.debug("stats da memoria indisponiveis", exc_info=True)
        try:
            windows_open = int(state.windows.count())
        except Exception:
            windows_open = 0
            logger.debug("contagem de janelas indisponivel", exc_info=True)
        keys = ("raw_files", "windows", "daily", "weekly", "facts_current",
                "db_size_bytes")
        return {"uptime_s": int(state.uptime_s), "version": __version__,
                "models": models, "windows_open": windows_open,
                "memory": {key: int(stats.get(key, 0)) for key in keys}}

    def rebuild(self) -> dict:
        """Dispara ``rebuild_from_jsons``; exige ``hub_state``."""
        if self.hub_state is None:
            raise RuntimeError("hub_state nao injetado; rebuild indisponivel")
        return self.hub_state.memory.rebuild_from_jsons()

    # -- contas ------------------------------------------------------------

    def accounts(self) -> list[dict]:
        """Todas as contas, com a raiz primeiro.

        A raiz vem de ``admin.json`` e as demais de ``users.json``. O painel
        mostra as duas origens numa tabela so'; ``root: True`` marca a que nao
        pode ser editada por ali.
        """
        result = [{"username": self.config_username, "role": ROLE_ADMIN,
                   "root": True, "created_ts": 0}]
        for account in self.users.all():
            if account["username"] == self.config_username:
                # Colisao impossivel pela validacao de criacao, mas se um
                # admin.json editado a mao criar uma, a raiz ganha.
                logger.warning("users.json tem conta %r igual a' raiz; ignorada",
                               account["username"])
                continue
            result.append({"username": account["username"], "role": account["role"],
                           "root": False, "created_ts": account["created_ts"]})
        return result

    def create_account(self, username: str, password: str, role: str) -> dict:
        """Cria uma conta em ``users.json``; ``ValueError`` quando invalida."""
        name = (username or "").strip()
        if name == self.config_username:
            raise ValueError(
                f"{name!r} e' a conta principal (admin.json); escolha outro nome")
        error = validate_username(name) or validate_password(password or "")
        if error:
            raise ValueError(error)
        if not role_at_least(role, ROLE_USER) or role not in (ROLE_USER, ROLE_ADMIN):
            raise ValueError("papel invalido; use 'user' ou 'admin'")
        self.users.add(name, password, role)
        return {"username": name, "role": role, "root": False}

    def update_account(self, username: str, password: str | None = None,
                       role: str | None = None) -> dict:
        """Troca a senha e/ou o papel de uma conta de ``users.json``.

        A conta raiz e' recusada aqui: a senha dela so' muda por
        ``set_root_password`` (que conhece o formato do ``admin.json``) e o
        papel dela e' sempre ``admin``.
        """
        name = (username or "").strip()
        if name == self.config_username:
            raise ValueError("a conta principal nao pode ser alterada por aqui; "
                             "ela e' gerenciada pelo proprio admin.json")
        if self.users.get(name) is None:
            raise ValueError(f"conta {name!r} nao existe")
        if password is None and role is None:
            raise ValueError("nada para alterar: envie password ou role")

        if password is not None:
            self.users.set_password(name, password)
            self.invalidate_user(name)
        if role is not None:
            self.users.set_role(name, role)
            self.invalidate_user(name)
        account = self.users.get(name)
        return {"username": name, "role": account["role"], "root": False}

    def remove_account(self, username: str) -> None:
        """Remove uma conta de ``users.json`` e derruba as sessoes dela."""
        name = (username or "").strip()
        if name == self.config_username:
            raise ValueError("a conta principal nao pode ser removida")
        self.users.remove(name)
        self.invalidate_user(name)

    def change_own_password(self, username: str, current: str, new: str,
                            keep_token: str | None = None) -> None:
        """Troca a senha de quem esta' logado, exigindo a senha atual.

        ``keep_token`` e' a sessao que fez o pedido: ela sobrevive, as outras
        (outro navegador, celular) caem. Trocar a senha justamente porque
        alguem entrou na conta nao deve expulsar quem esta' corrigindo.
        """
        error = validate_password(new or "")
        if error:
            raise ValueError(error)
        if not self.authenticate(username, current or ""):
            raise ValueError("a senha atual nao confere")
        if username == self.config_username:
            self.set_root_password(new, require_current=False,
                                   keep_token=keep_token)
        else:
            self.users.set_password(username, new)
            self.invalidate_user(username, keep_token=keep_token)
        logger.info("senha de %s trocada pelo proprio painel", username)

    def set_root_password(self, new_password: str,
                          require_current: bool = False,
                          current: str | None = None,
                          keep_token: str | None = None) -> None:
        """Grava a senha da conta raiz em ``admin.json``.

        Reescreve o arquivo preservando todas as outras chaves (inclusive as que
        este modulo desconhece), porque ``admin.json`` tambem guarda
        ``listen_host``/``listen_port`` e pode ter anotacoes do instalador.
        """
        error = validate_password(new_password or "")
        if error:
            raise ValueError(error)
        if require_current and not verify_password(current or "",
                                                   str(self._config["password_hash"])):
            raise ValueError("a senha atual nao confere")
        from hub.users import make_password_hash
        payload = dict(self._raw_config)
        payload["username"] = self.config_username
        payload["password_hash"] = make_password_hash(new_password)
        self._write_json(self._config_dir / "admin.json", payload)
        self._raw_config = payload
        self._config["password_hash"] = payload["password_hash"]
        self.invalidate_user(self.config_username, keep_token=keep_token)

    # -- ajustes de rede ---------------------------------------------------

    def settings(self) -> dict:
        """Endereco de escuta atual (so' o que o painel edita)."""
        return {"listen_host": self.listen_host, "listen_port": self.listen_port}

    def write_settings(self, listen_host: str, listen_port: int) -> dict:
        """Grava ``listen_host``/``listen_port`` em ``admin.json``."""
        host = (listen_host or "").strip()
        if not _is_local_host(host):
            raise ValueError(
                f"endereco {host!r} recusado: use loopback (127.0.0.1), "
                "todas as interfaces (0.0.0.0) ou um endereco da rede da casa")
        if isinstance(listen_port, bool) or not isinstance(listen_port, int) \
                or not 1 <= listen_port <= 65535:
            raise ValueError("porta invalida: use um numero de 1 a 65535")
        payload = dict(self._raw_config)
        payload["listen_host"] = host
        payload["listen_port"] = listen_port
        self._write_json(self._config_dir / "admin.json", payload)
        self._raw_config = payload
        self._config["listen_host"] = host
        self._config["listen_port"] = listen_port
        logger.info("painel configurado para escutar em %s:%d", host, listen_port)
        return {"listen_host": host, "listen_port": listen_port}

    # -- busca externa (internet) -------------------------------------------

    def internet_status(self) -> dict:
        """Estado da busca externa (``/config/internet.yaml``) para o painel."""
        return self.internet.read()

    def write_internet_enabled(self, enabled: bool) -> dict:
        """Liga/desliga a busca externa; vale na hora, sem reiniciar o Hub.

        O ``WebLookup`` do Hub le' ``internet.yaml`` a cada pedido, entao a
        mudanca feita pelo painel (outro processo, com escrita em ``/config``)
        e' vista na proxima pergunta.
        """
        if not isinstance(enabled, bool):
            raise ValueError("enabled deve ser booleano (true ou false)")
        return self.internet.set_enabled(enabled)

    # -- conversa por texto ------------------------------------------------

    @property
    def hub_url(self) -> str:
        """Endereco do Hub para a pagina de conversa."""
        return self._hub_url

    def chat_devices(self) -> list[dict]:
        """Aparelhos que podem conversar: habilitados e **sem** a chave.

        A chave nao entra no JSON da pagina de proposito. Ela fica no servidor e
        e' usada so' aqui, na chamada ao Hub -- o navegador nunca a ve'.
        """
        try:
            devices = self.devices.read(include_keys=False)["devices"]
        except ValueError as exc:
            logger.warning("devices.json ilegivel para a conversa: %s", exc)
            return []
        return [device for device in devices if device.get("enabled")]

    def chat_device_ids(self) -> list[str]:
        """Ids dos aparelhos habilitados, na ordem do arquivo."""
        return [str(device["device_id"]) for device in self.chat_devices()
                if device.get("device_id")]

    def image_build(self) -> dict:
        """Identificacao desta imagem: ``{"build": ..., "commit": ...}``.

        Le' ``/etc/james-build``, escrito pelo build. Existe para responder
        "que imagem e' esta?" SEM console e SEM senha -- o numero aparece na
        tela de login, e o operador compara com o "Build:" do credentials.txt.

        Motivo real: "gravei a imagem e a senha nao funciona". A senha estava
        certa; a maquina e' que rodava outra imagem, e nao havia como perceber
        sem adivinhar. Nunca levanta: sem o arquivo devolve ``{}``.
        """
        try:
            stamp = self._image_build_path.stat().st_mtime
        except OSError:
            return {}
        if self._image_build_cache and self._image_build_cache[0] == stamp:
            return json.loads(self._image_build_cache[1])
        dados: dict = {}
        try:
            for linha in self._image_build_path.read_text(
                    encoding="utf-8", errors="replace").splitlines():
                chave, sep, valor = linha.partition(":")
                if not sep:
                    continue
                chave = chave.strip().lower()
                if chave in ("build", "commit", "base", "perfil"):
                    dados[chave] = valor.strip()
        except OSError:
            return {}
        self._image_build_cache = (stamp, json.dumps(dados))
        return dados

    def chat_greeting(self) -> str | None:
        """Frase de saudacao para abrir o chat, ou ``None``.

        Usa o MESMO ``greetings.yaml`` do Hub, entao mudar o texto la' muda a
        saudacao do chat tambem -- nada fica escrito no codigo. Le' a categoria
        adequada (bom dia/boa tarde/boa noite, "mais alguma coisa" se a pessoa
        voltou ha' pouco) e evita repetir as ultimas.

        Nunca levanta: sem ``greetings.yaml`` ou com o arquivo invalido a pagina
        cai na saudacao fixa dela. Uma saudacao ausente nao pode impedir de
        abrir a conversa.
        """
        try:
            selector = GreetingSelector(
                config_path=str(self._config_dir / "greetings.yaml"),
                # `pick_text` nao toca no cache de WAV: o diretorio e' so' para
                # satisfazer o construtor.
                cache_dir=str(self._chat_greeting_state.parent),
                state_path=str(self._chat_greeting_state))
            playful = False
            if self.chat_device_id() == CHAT_DEVICE_ID:
                playful = bool(self.chat_device(CHAT_DEVICE_ID).get("playful_enabled"))
            return selector.pick_text(CHAT_DEVICE_ID, playful_enabled=playful)
        except ValueError as exc:
            logger.warning("saudacao do chat indisponivel: %s", exc)
            return None
        except Exception:
            logger.exception("falha ao escolher a saudacao do chat")
            return None

    def chat_device_id(self) -> str:
        """Aparelho que o chat por texto usa.

        Prefere o dedicado (``chat``), que tem janela e historico proprios.
        Sem ele -- configuracao antiga -- cai no primeiro habilitado, para a
        pagina nao ficar inutil depois de uma atualizacao.
        """
        ids = self.chat_device_ids()
        if CHAT_DEVICE_ID in ids:
            return CHAT_DEVICE_ID
        return ids[0] if ids else ""

    def chat_conversations(self, device_id: str) -> list[dict]:
        """Conversas do aparelho, da mais recente para a mais antiga.

        Lido do raw em ``/memoria`` -- a mesma fonte que o Hub usa. A barra
        lateral mostra conversa de verdade, nao um historico paralelo que
        poderia divergir do que o assistente lembra.
        """
        try:
            return rawlog.conversations(self._memoria_dir, device_id)
        except rawlog.RawLogError as exc:
            logger.warning("historico ilegivel para %s: %s", device_id, exc)
            return []

    def chat_transcript(self, device_id: str, window_id: str) -> list[dict]:
        """Mensagens de uma conversa, prontas para a tela."""
        try:
            turns = rawlog.window_turns(self._memoria_dir, device_id, window_id)
        except rawlog.RawLogError as exc:
            raise ValueError(str(exc)) from None
        return rawlog.messages_for_display(turns)

    def chat_resume(self, device_id: str, window_id: str) -> dict:
        """Pede ao Hub que reabra a conversa, para continuar com contexto."""
        device = self.chat_device(device_id)
        return hubclient.resume(self._hub_url, str(device.get("api_key") or ""),
                                window_id=window_id, timeout=self._chat_timeout)

    def chat_device(self, device_id: str) -> dict:
        """Aparelho habilitado com chave, ou ``ValueError``.

        Centralizado porque as tres operacoes de conversa (responder, retomar)
        precisam exatamente da mesma validacao -- e tres copias divergiriam.
        """
        if not isinstance(device_id, str) or not device_id:
            raise ValueError("aparelho nao informado")
        device = self.devices.get(device_id)
        if device is None:
            raise ValueError(f"aparelho {device_id!r} nao existe em devices.json")
        if not device.get("enabled"):
            raise ValueError(f"o aparelho {device_id!r} esta' desabilitado")
        if not device.get("api_key"):
            raise ValueError(f"o aparelho {device_id!r} nao tem api_key")
        return device

    def chat_reply(self, device_id: str, message: str,
                   new_window: bool = False) -> dict:
        """Envia ``message`` ao Hub em nome de ``device_id`` e devolve a resposta.

        Levanta ``ValueError`` quando o aparelho nao existe/esta' desabilitado
        (erro do pedido, vira 400) e ``HubError`` quando o Hub falha (vira 502
        ou o status que ele mesmo devolveu).
        """
        device = self.chat_device(device_id)
        # Prioridade baixa de proposito: o chat por texto nunca pode competir
        # com a voz do comodo. O Hub recusa o pedido enquanto houver um pedido
        # de prioridade maior em curso, e limita os tokens da resposta.
        return hubclient.ask(self._hub_url, str(device.get("api_key") or ""),
                             message=message, new_window=new_window,
                             priority="low", timeout=self._chat_timeout)

    # -- componentes externos ----------------------------------------------

    def components_status(self) -> list[dict]:
        """Estado de Kokoro, llama-server e wake word, para o painel."""
        result = []
        for status in self.components.all_status():
            result.append({"id": status.component_id, "name": status.name,
                           "purpose": status.purpose, "state": status.state,
                           "state_label": describe_state(status.state),
                           "detail": status.detail,
                           "can_install": status.can_install,
                           "bundle_found": status.bundle_found,
                           "required_missing": status.required_missing})
        return result

    def request_component_install(self, component_id: str, username: str) -> dict:
        """Pede instalacao de um componente; ``KeyError``/``ValueError``."""
        return self.components.request_install(component_id, username)

    def component_log(self, component_id: str) -> dict:
        """Log da ultima instalacao de um componente."""
        return self.components.log(component_id)

    # -- Kokoro: baixar e instalar ----------------------------------------

    def kokoro_offer(self, refresh: bool = False) -> dict:
        """O que o painel oferece para instalar a voz.

        A resolucao da versao e' feita aqui (com cache) para a aba abrir rapido;
        uma falha de rede nunca derruba a tela -- vira ``notes`` e a versao fixa.

        O ``server_source`` tem um papel importante: quando ``None`` significaria
        "nao ha' de onde instalar", o campo diz que o servidor vem do proprio
        repositorio, entao o botao aparece mesmo sem pacote e sem internet.
        """
        resolution = self.catalog.resolve_component("kokoro", refresh=refresh)
        block = self.catalog.component_sources().get("components", {}).get("kokoro", {})
        return {
            "component_id": "kokoro",
            "tag": resolution.tag,
            "source": resolution.source,
            "notes": resolution.notes,
            "total_bytes": resolution.total_bytes,
            "items": [item.as_dict() for item in resolution.items],
            "defaults": block.get("defaults") or {},
            "server_from_repo": True,
            # Checado aqui para o painel desabilitar o botao ANTES de o usuario
            # enviar 356 MB que nao teriam como rodar.
            "blocked_reason": python_env_problem(),
            "libc": libc_flavour(),
            "python_ok": sys.version_info[:2] >= (3, 10),
            "python_version": "%d.%d" % sys.version_info[:2],
        }

    def download_state(self, job_id: str) -> dict:
        """Estado de um download, com o arquivo e as acoes possiveis."""
        job = self.downloads.status(job_id)
        if job is None:
            raise LookupError(f"download {job_id!r} nao existe")
        return dict(job)

    def downloads_overview(self) -> list[dict]:
        """Todos os downloads conhecidos, o mais novo primeiro."""
        jobs = self.downloads.all()
        jobs.sort(key=lambda job: float(job.get("started_ts") or 0), reverse=True)
        return jobs

    def start_kokoro_download(self, username: str) -> dict:
        """Baixa os modelos da voz (versao mais atual) e pede a instalacao.

        Dois estagios de proposito: baixar precisa de rede e nenhum privilegio;
        instalar precisa de root e e' feito pela unit de sistema. O vinculo entre
        eles fica em ``_pending_install`` -- quando o ultimo arquivo termina, o
        pedido e' gravado e o instalador assume.
        """
        if self.components.status(_component("kokoro")).state in (STATE_INSTALLED,
                                                                 STATE_QUEUED):
            raise ValueError("a voz ja' esta' instalada ou sendo instalada")
        if self.downloads.status("kokoro") and \
                self.downloads.status("kokoro").get("state") in ("queued", "running"):
            raise ValueError("ja' existe um download da voz em andamento")

        offer = self.kokoro_offer()
        items = [item for item in offer["items"] if item["url"]]
        if not items:
            raise ValueError("nao consegui descobrir de onde baixar os modelos da voz; "
                             "use o caminho local do pacote")
        blocked = python_env_problem()
        if blocked:
            raise ValueError(blocked)

        # Todos os arquivos num trabalho so': a voz precisa do .onnx E do .bin,
        # e a instalacao so' pode comecar quando os dois estiverem no disco.
        job = self.downloads.start(
            "kokoro",
            [{"url": item["url"],
              "filename": PurePosixPath(item["save_as"] or item["name"]).name,
              "sha256": item["sha256"], "size_bytes": item["size_bytes"]}
             for item in items],
            label="modelos da voz")
        with self._lock:
            self._pending_install["kokoro"] = username
        logger.info("download da voz iniciado por %s (%s, %d arquivo(s))",
                    username, offer["tag"], len(items))
        return {"download": job, "tag": offer["tag"], "files": len(items)}

    def _watch_downloads(self) -> None:
        """Vigia downloads concluidos e dispara a instalacao pedida.

        Fica numa thread porque o download roda no servidor HTTP do painel, que
        nao tem laco de eventos; e porque a transicao "baixou -> instala" precisa
        acontecer sem o usuario manter a pagina aberta.
        """
        while True:
            time.sleep(2.0)
            try:
                self._advance_downloads()
            except Exception:  # pragma: no cover - defensivo
                logger.exception("falha ao avancar downloads")

    def _advance_downloads(self) -> None:
        """Para cada intencao pendente, enfileira o proximo passo.

        Quando o trabalho termina, os arquivos do diretorio sao passados para o
        instalador privilegiado -- mas so' quando o conjunto esta' completo. O
        Kokoro precisa do ``.onnx`` e do ``.bin``; pedir a instalacao com apenas
        um deles faria o instalador falhar por um motivo que nao e' defeito.
        """
        with self._lock:
            pending = dict(self._pending_install)
        for component_id, entry in pending.items():
            username = entry[0] if isinstance(entry, tuple) else entry
            job = self.downloads.status(component_id)
            if job is None:
                with self._lock:
                    self._pending_install.pop(component_id, None)
                continue
            if job.get("state") in ("failed", "cancelled"):
                with self._lock:
                    self._pending_install.pop(component_id, None)
                logger.warning("download de %s terminou em %s; instalacao cancelada",
                               component_id, job.get("state"))
                continue
            if job.get("install_queued"):
                continue
            if job.get("state") != "done":
                continue

            # O disco e' a verdade, nao o estado: envios de arquivos diferentes
            # chegam em momentos diferentes e o estado de cada um e' reescrito.
            files = self.downloads.files_on_disk(component_id)
            if not files:
                with self._lock:
                    self._pending_install.pop(component_id, None)
                logger.warning("download de %s concluiu sem arquivo; nada a instalar",
                               component_id)
                continue
            if not _ready_to_install(component_id, files):
                # Falta uma parte (ex.: o .bin da voz). Espera o proximo envio em
                # vez de pedir uma instalacao que vai falhar por arquivo ausente.
                logger.info("%s: aguardando os arquivos restantes para instalar "
                            "(tem %s)", component_id,
                            ", ".join(path.name for path in files))
                continue
            try:
                if component_id == "model":
                    request = self.components.request_model_promotion(
                        username, files, str(job.get("filename") or ""))
                else:
                    request = self.components.request_install_files(
                        component_id, username, files)
            except ValueError as exc:
                logger.warning("nao consegui pedir a instalacao de %s: %s",
                               component_id, exc)
                with self._lock:
                    self._pending_install.pop(component_id, None)
                continue
            self.downloads.mark_install_queued(component_id)
            with self._lock:
                self._pending_install.pop(component_id, None)
            logger.info("instalacao de %s pedida apos o download: %s",
                        component_id, request)

    def start_model_download(self, username: str, url: str | None = None,
                             save_as: str | None = None) -> dict:
        """Baixa um `.gguf` pelo link colado ou pelo botao "recomendado"."""
        if url:
            item = DownloadItem(name=url.rsplit("/", 1)[-1], url=url, save_as="")
        else:
            item = self.catalog.recommended_model()
            if item is None:
                raise ValueError("nao ha' modelo recomendado no manifesto; "
                                 "cole o link do arquivo .gguf")
        target_name = save_as or item.save_as or item.name
        if not target_name.endswith(".gguf"):
            target_name = target_name + ".gguf"
        job = self.downloads.start(
            "model",
            [{"url": item.url, "filename": target_name,
              "sha256": item.sha256, "size_bytes": item.size_bytes}],
            label="modelo de linguagem")
        with self._lock:
            self._pending_install["model"] = username
        logger.info("download do modelo iniciado por %s (%s)", username, item.url)
        return {"download": job, "save_as": target_name}

    def receive_upload(self, username: str, job_id: str, filename: str,
                       reader, length: int) -> dict:
        """Recebe um arquivo enviado pelo navegador e pede a instalacao.

        O ``job_id`` decide o destino: ``model`` vai para ``/models``; ``kokoro``
        vai para ``/models/kokoro``; ``wakeword`` vai para ``/models/wakeword``.
        """
        if job_id not in ("model", "kokoro", "wakeword"):
            raise ValueError("destino invalido para o envio")
        if job_id == "model" and Path(filename).suffix != ".gguf":
            raise ValueError("o modelo de linguagem precisa ser um arquivo .gguf")
        if job_id == "kokoro" and Path(filename).suffix not in (".onnx", ".bin"):
            raise ValueError("os modelos da voz sao .onnx e .bin")
        if job_id == "wakeword" and Path(filename).suffix not in (
                ".zip", ".onnx", ".txt", ".model"):
            raise ValueError(
                "para a palavra-gatilho envie o .zip do modelo ou os arquivos "
                ".onnx/.txt/.model")
        if job_id == "kokoro":
            blocked = python_env_problem()
            if blocked:
                raise ValueError(blocked)
        job = self.downloads.receive_upload(job_id, filename, reader, length,
                                           label=Path(filename).name)
        with self._lock:
            self._pending_install[job_id] = username
        logger.info("envio de %s (%d bytes) concluido por %s", filename, length,
                    username)
        return job

    def cancel_download(self, job_id: str) -> None:
        """Cancela um download e desfaz a intencao de instalar."""
        with self._lock:
            self._pending_install.pop(job_id, None)
        self.downloads.cancel(job_id)

    def remove_download(self, job_id: str) -> None:
        """Apaga os arquivos de um download (libera espaco)."""
        with self._lock:
            self._pending_install.pop(job_id, None)
        self.downloads.remove(job_id)

    # -- dados do painel ---------------------------------------------------

    def dashboard_data(self, username: str, role: str, csrf: str) -> dict:
        """Tudo o que a pagina precisa, filtrado pelo papel.

        O que o papel nao pode ver **nao entra no JSON**. Nao e' so' uma questao
        de nao renderizar: o navegador recebe o JSON inteiro, entao um
        ``api_key`` incluido "para depois esconder" estaria vazado.
        """
        data: dict = {"username": username, "role": role, "csrf": csrf,
                      "output_types": list(OUTPUT_TYPES)}
        try:
            data["devices"] = self.devices.read(
                include_keys=role_at_least(role, ROLE_ADMIN))["devices"]
        except ValueError as exc:
            logger.warning("devices.json ilegivel: %s", exc)
            data["devices"] = []
            data["devices_error"] = str(exc)
        try:
            data["greetings"] = self.greetings.read()
        except ValueError as exc:
            logger.warning("greetings.yaml ilegivel: %s", exc)
            data["greetings"] = {"categories": [], "preserved": []}
            data["greetings_error"] = str(exc)

        # Degrada em vez de derrubar: uma pasta ilegivel nao pode custar o
        # painel inteiro (foi o que aconteceu quando /home/hub existia sem
        # permissao para o usuario do servico -- GET /admin/ respondia 500 e a
        # pessoa concluia que o painel "nao entra", quando na verdade o login
        # ja' tinha funcionado).
        try:
            data["components"] = self.components_status()
        except Exception:
            logger.exception("falha ao ler o estado dos componentes")
            data["components"] = []
            data["components_error"] = ("nao foi possivel ler o estado dos "
                                        "componentes; veja o log do admin")
        # Downloads e oferta da voz: qualquer conta pode ver o estado (e' o que
        # explica por que o assistente esta' mudo); so' o admin dispara.
        try:
            data["downloads"] = self.downloads_overview()
        except OSError as exc:
            logger.warning("nao consegui listar downloads: %s", exc)
            data["downloads"] = []
        try:
            data["kokoro"] = self.kokoro_offer()
        except (OSError, ValueError) as exc:
            logger.warning("nao consegui resolver a versao da voz: %s", exc)
            data["kokoro"] = {"component_id": "kokoro", "items": [],
                              "notes": ["nao consegui consultar a versao; "
                                        "use o pacote local"], "total_bytes": 0}

        if role_at_least(role, ROLE_ADMIN):
            data["model_catalog"] = self.catalog.model_catalog()
            recommended = self.catalog.recommended_model()
            data["recommended_model"] = (recommended.as_dict()
                                         if recommended is not None else None)
            data["accounts"] = self.accounts()
            data["models"] = self.read_models()
            data["priorities"] = self.read_priorities()
            data["settings"] = self.settings()
            data["internet"] = self.internet_status()
        return data


# ----------------------------- handler ------------------------------------


class AdminRequestHandler(http.server.BaseHTTPRequestHandler):
    """Handler HTTP da interface administrativa."""

    admin_state: AdminState
    server_version = "JamesAdmin/1.0"
    sys_version = ""

    def log_message(self, fmt: str, *args: object) -> None:
        """Desvia o log padrao para o logger do modulo."""
        logger.debug("%s", fmt % args)

    # -- respostas ---------------------------------------------------------

    def _send_bytes(self, code: int, payload: bytes, content_type: str,
                    extra_headers: dict | None = None) -> None:
        """Envia ``payload`` com ``Content-Type`` e headers extras."""
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        try:
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_html(self, code: int, body: str) -> None:
        """Envia HTML UTF-8."""
        self._send_bytes(code, body.encode("utf-8"), "text/html; charset=utf-8")

    def _send_json(self, code: int, data: dict,
                   extra_headers: dict | None = None) -> None:
        """Envia JSON UTF-8."""
        self._send_bytes(code, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                         "application/json; charset=utf-8", extra_headers)

    def _send_redirect(self, location: str, headers: dict | None = None) -> None:
        """Envia 302 com ``Location``."""
        merged = {"Location": location}
        merged.update(headers or {})
        self._send_bytes(302, b"", "text/plain; charset=utf-8", merged)

    # -- corpo e sessao ----------------------------------------------------

    def _read_body(self) -> bytes | None:
        """Le o corpo cru; responde 413/400 e devolve ``None`` em erro."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            self._send_json(400, {"ok": False, "error": "Content-Length invalido"})
            return None
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            self._send_json(413, {"ok": False, "error": "corpo grande demais"})
            return None
        try:
            return self.rfile.read(length) if length else b""
        except OSError as exc:
            self._send_json(400, {"ok": False, "error": "falha ao ler o corpo",
                                  "detail": str(exc)})
            return None

    def _read_json_body(self) -> dict | None:
        """Le e decodifica JSON; responde 400 e devolve ``None`` em erro."""
        raw = self._read_body()
        if raw is None:
            return None
        try:
            parsed = json.loads(raw.decode("utf-8") or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_json(400, {"ok": False, "error": "corpo JSON invalido"})
            return None
        if not isinstance(parsed, dict):
            self._send_json(400, {"ok": False, "error": "corpo JSON deve ser um objeto"})
            return None
        return parsed

    def _cookie_value(self) -> str | None:
        """Valor bruto do cookie de sessao, se presente."""
        header = self.headers.get("Cookie")
        if not header:
            return None
        cookies = http.cookies.SimpleCookie()
        try:
            cookies.load(header)
        except http.cookies.CookieError:
            return None
        morsel = cookies.get(SESSION_COOKIE)
        return None if morsel is None else str(morsel.value)

    def _get_session(self) -> tuple[str, str, str] | None:
        """Sessao atual como ``(username, role, token)`` ou ``None``."""
        value = self._cookie_value()
        return None if value is None else self.admin_state.resolve_cookie(value)

    def _require_auth(self, need_csrf: bool = False,
                      minimum_role: str | None = None) -> tuple[str, str, str] | None:
        """Exige sessao valida (CSRF e papel); responde 401/403.

        ``minimum_role`` e' a unica barreira de autorizacao do painel: o HTML ja'
        omite o que o papel nao pode usar, mas o navegador nao e' confiavel, entao
        cada rota confere de novo. Sem isso, um ``user`` que descobrisse a rota
        escreveria ``models.json`` com um ``fetch`` a mao.
        """
        session = self._get_session()
        if session is None:
            self._send_json(401, {"ok": False, "error": "nao autenticado"})
            return None
        if minimum_role is not None and not role_at_least(session[1], minimum_role):
            logger.warning("%s (%s) tentou acessar %s que exige %s",
                           session[0], session[1], self._route(), minimum_role)
            self._send_json(403, {"ok": False, "error": "sem permissao",
                                  "detail": "esta acao exige o perfil administrador"})
            return None
        if need_csrf:
            header = str(self.headers.get("X-CSRF-Token") or "")
            if not self.admin_state.verify_csrf_token(session[2], header):
                self._send_json(403, {"ok": False, "error": "CSRF invalido",
                                      "detail": "recarregue a pagina e tente de novo"})
                return None
        return session

    def _session_cookie(self, value: str, max_age: int) -> str:
        """Monta o ``Set-Cookie`` da sessao."""
        return (f"{SESSION_COOKIE}={value}; HttpOnly; SameSite=Strict; "
                f"Path={COOKIE_PATH}; Max-Age={max_age}")

    # -- roteamento --------------------------------------------------------

    def _route(self) -> str:
        """Caminho normalizado da requisicao."""
        path = urllib.parse.urlsplit(self.path).path
        return path.rstrip("/") or "/"

    def _dispatch(self, method: str, routes: dict) -> None:
        """Roteia ``method`` e garante log/500 uniformes."""
        route = self._route()
        started = time.monotonic()
        handler = routes.get(route)
        params: dict[str, str] = {}
        try:
            if handler is None:
                dynamic = self._match_dynamic(method, route)
                if dynamic is None:
                    self._send_json(404, {"ok": False, "error": "rota inexistente",
                                          "detail": route})
                    return
                name, params = dynamic
                handler = getattr(self, name)
            handler(**params)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            logger.exception("erro nao tratado em %s %s", method, route)
            self._send_json(500, {"ok": False, "error": "erro interno"})
        finally:
            logger.info("%s %s %.0f ms", method, route,
                        (time.monotonic() - started) * 1000)

    # Rotas com segmento variavel. ":" marca o trecho que casa com qualquer
    # valor; o valor e' passado como keyword para o handler.
    _DYNAMIC_ROUTES = (
        ("PUT", ("admin", "api", "devices", ":device_id"), "_put_device"),
        ("DELETE", ("admin", "api", "devices", ":device_id"), "_delete_device"),
        ("POST", ("admin", "api", "devices", ":device_id", "rotate"),
         "_post_rotate_key"),
        ("PUT", ("admin", "api", "accounts", ":username"), "_put_account"),
        ("DELETE", ("admin", "api", "accounts", ":username"), "_delete_account"),
        ("GET", ("admin", "api", "components", ":component_id", "log"),
         "_get_component_log"),
        ("POST", ("admin", "api", "components", ":component_id", "install"),
         "_post_component_install"),
        ("GET", ("admin", "api", "downloads", ":job_id"), "_get_download"),
        ("DELETE", ("admin", "api", "downloads", ":job_id"), "_delete_download"),
        ("POST", ("admin", "api", "downloads", ":job_id", "cancel"),
         "_post_download_cancel"),
        ("PUT", ("admin", "api", "uploads", ":job_id"), "_put_upload"),
    )

    def _match_dynamic(self, method: str, route: str
                       ) -> tuple[str, dict[str, str]] | None:
        """Casa ``method``+``route`` contra ``_DYNAMIC_ROUTES``."""
        parts = [urllib.parse.unquote(part) for part in route.strip("/").split("/")]
        for route_method, pattern, handler in self._DYNAMIC_ROUTES:
            if route_method != method or len(pattern) != len(parts):
                continue
            params: dict[str, str] = {}
            for expected, actual in zip(pattern, parts):
                if expected.startswith(":"):
                    if not actual or "/" in actual:
                        break
                    params[expected[1:]] = actual
                elif expected != actual:
                    break
            else:
                return handler, params
        return None

    def do_GET(self) -> None:
        """Paginas e APIs de leitura."""
        self._dispatch("GET", {
            "/admin/login": self._get_login,
            "/admin/logout": self._do_logout,
            "/admin": self._get_dashboard,
            "/admin/chat": self._get_chat,
            "/admin/api/models": self._get_models,
            "/admin/api/priorities": self._get_priorities,
            "/admin/api/metrics": self._get_metrics,
            "/admin/api/devices": self._get_devices,
            "/admin/api/greetings": self._get_greetings,
            "/admin/api/accounts": self._get_accounts,
            "/admin/api/internet": self._get_internet,
            "/admin/api/components": self._get_components,
            "/admin/api/components/kokoro/offer": self._get_kokoro_offer,
            "/admin/api/components/kokoro/refresh": self._post_kokoro_refresh,
            "/admin/api/downloads": self._get_downloads,
            "/admin/api/models/catalog": self._get_model_catalog,
            "/admin/api/chat/conversations": self._get_chat_conversations,
            "/admin/api/chat/history": self._get_chat_history,
        })

    def do_POST(self) -> None:
        """Login, logout, rebuild e criacoes."""
        self._dispatch("POST", {
            "/admin/login": self._post_login,
            "/admin/logout": self._do_logout,
            "/admin/api/rebuild": self._post_rebuild,
            "/admin/api/devices": self._post_device,
            "/admin/api/accounts": self._post_account,
            "/admin/api/password": self._post_own_password,
            "/admin/api/sessions/revoke": self._post_revoke_sessions,
            "/admin/api/components/kokoro/download": self._post_kokoro_download,
            "/admin/api/models/download": self._post_model_download,
            "/admin/api/chat": self._post_chat,
        })

    def do_PUT(self) -> None:
        """Edicao de arquivos e de registros."""
        self._dispatch("PUT", {
            "/admin/api/models": self._put_models,
            "/admin/api/priorities": self._put_priorities,
            "/admin/api/greetings": self._put_greetings,
            "/admin/api/settings": self._put_settings,
            "/admin/api/internet": self._put_internet,
        })

    def do_DELETE(self) -> None:
        """Remocao de aparelhos e contas."""
        self._dispatch("DELETE", {})

    # -- login/logout ------------------------------------------------------

    def _next_target(self) -> str:
        """Destino pos-login pedido na URL, ja' validado (ou vazio)."""
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        return safe_next((query.get(NEXT_FIELD) or [""])[0])

    def _get_login(self) -> None:
        """Mostra o formulario, ou redireciona quando ja autenticado."""
        target = self._next_target()
        if self._get_session() is not None:
            self._send_redirect(target or "/admin/")
            return
        self._send_html(200, html_login(next_path=target,
                                       image_build=self.admin_state.image_build()))

    def _post_login(self) -> None:
        """Valida credenciais, aplica rate limit e abre a sessao."""
        ip = self.client_address[0]
        retry_after = self.admin_state.login_retry_after(ip)
        if retry_after:
            # Pagina HTML, nao JSON: quem chega aqui e' um navegador enviando
            # um formulario. Um `{"ok": false, ...}` cru na tela parece falha do
            # programa, e a pessoa continua tentando -- o que renova o bloqueio
            # e transforma 60 s numa espera sem fim. O texto diz que a senha
            # pode estar certa e que e' so' esperar.
            logger.warning("login bloqueado para %s (%ds restantes)", ip, retry_after)
            self._send_html(429, html_login(notice=(
                f"Muitas tentativas seguidas. Aguarde {retry_after} segundos e "
                "tente de novo -- a senha pode estar correta."),
                image_build=self.admin_state.image_build()))
            return

        raw = self._read_body()
        if raw is None:
            return
        form = urllib.parse.parse_qs(raw.decode("utf-8", errors="replace"))
        username = (form.get("username") or [""])[0].strip()
        password = (form.get("password") or [""])[0]

        role = self.admin_state.authenticate(username, password)
        if role is None:
            self.admin_state.note_login_failure(ip)
            logger.warning("login falhou para %r de %s", username, ip)
            left = self.admin_state.login_attempts_left(ip)
            if left == 0:
                # Esta foi a 5a: a proxima ja' e' recusada sem nem conferir a
                # senha. Dizer o tempo evita a tentativa que renova o bloqueio.
                wait = self.admin_state.login_retry_after(ip)
                notice = (f"Tentativas esgotadas. O painel recusa novos logins "
                          f"por {wait} segundos, mesmo com a senha certa.")
            elif left == 1:
                notice = ("Resta 1 tentativa antes de um bloqueio temporario "
                          "de 60 segundos. Confira a senha antes de tentar.")
            else:
                notice = (f"Restam {left} tentativas antes de um bloqueio "
                          "temporario. Confira a senha antes de tentar de novo.")

            self._send_html(401, html_login(
                "usuario ou senha nao conferem", notice=notice,
                image_build=self.admin_state.image_build()))
            return

        self.admin_state.clear_login_failures(ip)
        token, expires = self.admin_state.create_session(username, role)
        cookie = self.admin_state.sign_cookie(token, expires)
        ttl = max(int(expires - time.time()), 1)
        # `next` volta do formulario (campo hidden), nao da URL. Validar de novo
        # aqui e' o que fecha o buraco: o campo hidden pode ser reescrito pelo
        # navegador antes do POST.
        destination = safe_next((form.get(NEXT_FIELD) or [""])[0]) or "/admin/"
        self._send_redirect(destination,
                            {"Set-Cookie": self._session_cookie(cookie, ttl)})

    def _do_logout(self) -> None:
        """Encerra a sessao e limpa o cookie (idempotente, sem auth)."""
        session = self._get_session()
        if session is not None:
            self.admin_state.delete_session(session[2])
        self._send_redirect("/admin/login",
                            {"Set-Cookie": self._session_cookie("", 0)})

    # -- paginas -----------------------------------------------------------

    def _get_dashboard(self) -> None:
        """Painel autenticado, ou redirect para o login."""
        session = self._get_session()
        if session is None:
            self._send_redirect("/admin/login")
            return
        username, role, token = session
        csrf = self.admin_state.make_csrf_token(token)
        try:
            data = self.admin_state.dashboard_data(username, role, csrf)
        except Exception:
            logger.exception("falha ao montar o painel de %s", username)
            self._send_html(500, html_login(
                "nao foi possivel carregar o painel; veja o log do admin",
                image_build=self.admin_state.image_build()))
            return
        self._send_html(200, html_dashboard(data))

    # -- conversa por texto ------------------------------------------------

    def _get_chat(self) -> None:
        """Pagina de conversa; manda ao login quem nao tem sessao."""
        session = self._get_session()
        if session is None:
            self._send_redirect(f"/admin/login?{NEXT_FIELD}={NEXT_CHAT}")
            return
        username, role, token = session
        devices = self.admin_state.chat_devices()
        selected = self.admin_state.chat_device_id()
        self._send_html(200, html_chat({
            "username": username, "role": role,
            "csrf": self.admin_state.make_csrf_token(token),
            "devices": devices,
            "selected_device": selected,
            # O historico entra ja' renderizado: sem isto a pagina apareceria
            # vazia por um instante em toda abertura.
            "conversations": (self.admin_state.chat_conversations(selected)
                              if selected else []),
            # Saudacao de texto, escolhida no greetings.yaml (bom dia / boa
            # tarde / "mais alguma coisa"), sem repetir as ultimas.
            "greeting": self.admin_state.chat_greeting(),
        }))

    def _post_chat(self) -> None:
        """Uma pergunta para o assistente, respondida pelo Hub.

        Quem fala com o Hub e' este processo, com a chave do aparelho lida do
        disco: o navegador so' ve' a resposta.
        """
        if self._require_auth(need_csrf=True) is None:
            return
        raw = self._read_body()
        if raw is None:
            return
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "corpo nao e' JSON valido"})
            return
        if not isinstance(body, dict):
            self._send_json(400, {"ok": False, "error": "esperado um objeto JSON"})
            return

        message = body.get("message")
        device_id = body.get("device_id")
        new_window = body.get("new_window", False)
        # Retomar antes de perguntar, quando a pagina esta' continuando uma
        # conversa antiga. Sem isto o Hub abriria uma janela nova e o modelo
        # nao lembraria do contexto que a tela esta' mostrando.
        resume_window = body.get("resume_window")
        if not isinstance(message, str) or not message.strip():
            self._send_json(400, {"ok": False, "error": "mensagem vazia"})
            return
        if len(message) > MAX_CHAT_CHARS:
            self._send_json(400, {"ok": False,
                                  "error": f"mensagem acima de {MAX_CHAT_CHARS} "
                                           "caracteres"})
            return
        if not isinstance(device_id, str) or not device_id:
            self._send_json(400, {"ok": False, "error": "aparelho nao informado"})
            return
        if not isinstance(new_window, bool):
            self._send_json(400, {"ok": False,
                                  "error": "new_window deve ser booleano"})
            return
        if resume_window is not None and (not isinstance(resume_window, str)
                                          or not resume_window):
            self._send_json(400, {"ok": False,
                                  "error": "resume_window deve ser string"})
            return

        if isinstance(resume_window, str) and resume_window and not new_window:
            try:
                self.admin_state.chat_resume(device_id, resume_window)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            except hubclient.HubError as exc:
                # Conversa apagada pela retencao ou Hub fora do ar: seguir sem
                # contexto seria pior que avisar, porque a tela mostraria o
                # historico e o modelo responderia como se fosse a primeira
                # mensagem.
                #
                # 400 do Hub aqui significa "essa conversa nao existe no raw",
                # que e' um 404 do ponto de vista da pagina -- nao uma falha do
                # Hub. Culpar o Hub mandaria o operador reiniciar o que esta'
                # funcionando.
                if exc.status == 400:
                    self._send_json(404, {"ok": False, "error": "conversa nao encontrada",
                                          "detail": exc.detail})
                    return
                status = exc.status if exc.status in (429, 503) else 502
                self._send_json(status, {
                    "ok": False, "error": "nao consegui retomar a conversa",
                    "detail": exc.detail})
                return

        try:
            result = self.admin_state.chat_reply(device_id, message.strip(),
                                                 new_window=new_window)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except hubclient.HubError as exc:
            # 429 e 503 sao do Hub e significam coisas que o operador resolve
            # (fila cheia, modelo ausente).
            #
            # 400 do Hub em /v1/ask e' configuracao do servidor (o caso comum
            # e' "nenhum modelo 'llm' no registry"), nao pedido invalido da
            # pagina -- o corpo quem monta e' este processo. Vira 503 para a
            # tela dizer "o assistente ainda nao tem modelo carregado", que e'
            # a acao certa.
            #
            # 401 e' chave errada: 502, nunca 401, senao o navegador acharia
            # que a sessao do painel caiu e mandaria a pessoa logar de novo.
            if exc.status == 400:
                status = 503
            else:
                status = exc.status if exc.status in (429, 503) else 502
            if status == 429:
                # O 429 aqui e' a prioridade funcionando: o Hub esta' ocupado
                # com um pedido mais importante. Repassar o tempo sugerido
                # permite a pagina dizer "tente em N s" com o numero certo.
                self._send_json(429, {
                    "ok": False, "error": "assistente ocupado",
                    "detail": exc.detail,
                    "retry_after_s": exc.retry_after_s or 15})
                return
            logger.warning("conversa com %s falhou (%s): %s", device_id,
                           exc.status, exc.detail)
            self._send_json(status, {"ok": False, "error": "falha no Hub",
                                     "detail": exc.detail})
            return

        self._send_json(200, {
            "ok": True,
            "response_text": result.get("response_text", ""),
            "turn_num": result.get("turn_num"),
            "window_id": result.get("window_id"),
        })

    def _chat_query(self) -> tuple[str, str]:
        """``(device_id, window_id)`` da query string."""
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        return ((query.get("device") or [""])[0],
                (query.get("window") or [""])[0])

    def _get_chat_conversations(self) -> None:
        """Lista de conversas do aparelho para a barra lateral."""
        if self._require_auth() is None:
            return
        device_id, _ = self._chat_query()
        if not device_id:
            self._send_json(400, {"ok": False, "error": "aparelho nao informado"})
            return
        try:
            self.admin_state.chat_device(device_id)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        self._send_json(200, {"ok": True,
                              "conversations": self.admin_state.chat_conversations(device_id)})

    def _get_chat_history(self) -> None:
        """Mensagens de uma conversa (somente leitura do historico)."""
        if self._require_auth() is None:
            return
        device_id, window_id = self._chat_query()
        if not device_id or not window_id:
            self._send_json(400, {"ok": False,
                                  "error": "aparelho e window sao obrigatorios"})
            return
        try:
            messages = self.admin_state.chat_transcript(device_id, window_id)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        self._send_json(200, {"ok": True, "window_id": window_id,
                              "messages": messages})

    # -- leitura -----------------------------------------------------------

    def _get_models(self) -> None:
        """Conteudo atual de ``models.json`` (so' admin)."""
        if self._require_auth(minimum_role=ROLE_ADMIN) is None:
            return
        self._send_json(200, self.admin_state.read_models())

    def _get_priorities(self) -> None:
        """Conteudo atual de ``priorities.json`` (so' admin)."""
        if self._require_auth(minimum_role=ROLE_ADMIN) is None:
            return
        self._send_json(200, self.admin_state.read_priorities())

    def _get_metrics(self) -> None:
        """Metricas read-only do Hub (qualquer conta)."""
        if self._require_auth() is None:
            return
        self._send_json(200, self.admin_state.metrics())

    def _get_devices(self) -> None:
        """Aparelhos; a chave so' sai para o admin."""
        session = self._require_auth()
        if session is None:
            return
        include_keys = role_at_least(session[1], ROLE_ADMIN)
        try:
            self._send_json(200, self.admin_state.devices.read(include_keys=include_keys))
        except ValueError as exc:
            self._send_json(500, {"ok": False, "error": "devices.json ilegivel",
                                  "detail": str(exc)})

    def _get_greetings(self) -> None:
        """Saudacoes no formato editavel."""
        if self._require_auth() is None:
            return
        try:
            self._send_json(200, self.admin_state.greetings.read())
        except ValueError as exc:
            self._send_json(500, {"ok": False, "error": "greetings.yaml ilegivel",
                                  "detail": str(exc)})

    def _get_accounts(self) -> None:
        """Contas do painel (so' admin)."""
        if self._require_auth(minimum_role=ROLE_ADMIN) is None:
            return
        self._send_json(200, {"accounts": self.admin_state.accounts()})

    def _get_internet(self) -> None:
        """Estado da busca externa (so' admin: e' ajuste de rede)."""
        if self._require_auth(minimum_role=ROLE_ADMIN) is None:
            return
        self._send_json(200, self.admin_state.internet_status())

    def _get_components(self) -> None:
        """Estado dos componentes instalaveis (voz, modelos, wake word)."""
        if self._require_auth() is None:
            return
        self._send_json(200, {"components": self.admin_state.components_status()})

    def _get_component_log(self, component_id: str) -> None:
        """Log da ultima instalacao de um componente (so' admin)."""
        if self._require_auth(minimum_role=ROLE_ADMIN) is None:
            return
        try:
            self._send_json(200, self.admin_state.component_log(component_id))
        except KeyError as exc:
            self._send_json(404, {"ok": False, "error": str(exc.args[0])})

    # -- escrita de arquivos ----------------------------------------------

    def _put_models(self) -> None:
        """Valida e grava ``models.json`` (so' admin)."""
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        errors = self.admin_state.validate_models(payload)
        if errors:
            self._send_json(400, {"ok": False, "error": "models.json invalido",
                                  "errors": errors})
            return
        try:
            self.admin_state.write_models(payload)
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": "falha ao gravar models.json",
                                  "detail": str(exc)})
            return
        logger.info("models.json editado por %s", session[0])
        self._send_json(200, {"ok": True, "restart_required": True})

    def _put_priorities(self) -> None:
        """Valida e grava ``priorities.json`` (so' admin)."""
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        errors = self.admin_state.validate_priorities(payload)
        if errors:
            self._send_json(400, {"ok": False, "error": "priorities.json invalido",
                                  "errors": errors})
            return
        try:
            self.admin_state.write_priorities(payload)
        except OSError as exc:
            self._send_json(500, {"ok": False,
                                  "error": "falha ao gravar priorities.json",
                                  "detail": str(exc)})
            return
        logger.info("priorities.json editado por %s", session[0])
        self._send_json(200, {"ok": True, "restart_required": True})

    def _put_greetings(self) -> None:
        """Valida, confere o round-trip e grava ``greetings.yaml``."""
        session = self._require_auth(need_csrf=True)
        if session is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        try:
            summary = self.admin_state.greetings.write(payload)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": "saudacoes invalidas",
                                  "errors": [str(exc)]})
            return
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": "falha ao gravar saudacoes",
                                  "detail": str(exc)})
            return
        logger.info("greetings.yaml editado por %s (%d categorias)",
                    session[0], summary["categories"])
        self._send_json(200, {"ok": True, **summary, "restart_required": False})

    def _put_settings(self) -> None:
        """Grava ``listen_host``/``listen_port`` (so' admin)."""
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        try:
            result = self.admin_state.write_settings(
                payload.get("listen_host", ""), payload.get("listen_port"))
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": "falha ao gravar admin.json",
                                  "detail": str(exc)})
            return
        logger.info("endereco do painel alterado por %s: %s:%d", session[0],
                    result["listen_host"], result["listen_port"])
        self._send_json(200, {"ok": True, **result, "restart_required": True})

    def _put_internet(self) -> None:
        """Liga/desliga a busca externa em ``internet.yaml`` (so' admin)."""
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        enabled = payload.get("enabled")
        if not isinstance(enabled, bool):
            self._send_json(400, {"ok": False,
                                  "error": "enabled deve ser booleano (true ou false)"})
            return
        try:
            result = self.admin_state.write_internet_enabled(enabled)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            self._send_json(500, {"ok": False,
                                  "error": "falha ao gravar internet.yaml",
                                  "detail": str(exc)})
            return
        logger.info("busca externa %s por %s",
                    "ativada" if enabled else "desativada", session[0])
        self._send_json(200, {"ok": True, **result, "restart_required": False})

    # -- aparelhos ---------------------------------------------------------

    def _put_device(self, device_id: str) -> None:
        """Salva um aparelho; o morador edita, mas nao cria nem troca chave."""
        session = self._require_auth(need_csrf=True)
        if session is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        try:
            self.admin_state.devices.update(device_id, payload)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": "falha ao gravar devices.json",
                                  "detail": str(exc)})
            return
        logger.info("device %s editado por %s", device_id, session[0])
        self._send_json(200, {"ok": True, "restart_required": False})

    def _post_device(self) -> None:
        """Cria um aparelho (so' admin); devolve a ``api_key`` uma unica vez."""
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        try:
            api_key = self.admin_state.devices.add(
                str(payload.get("device_id") or ""),
                str(payload.get("display_name") or ""),
                str(payload.get("output_type") or ""),
                str(payload.get("output_target") or ""))
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": "falha ao gravar devices.json",
                                  "detail": str(exc)})
            return
        logger.info("device %s criado por %s", payload.get("device_id"), session[0])
        self._send_json(200, {"ok": True, "api_key": api_key})

    def _delete_device(self, device_id: str) -> None:
        """Remove um aparelho (so' admin)."""
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        try:
            self.admin_state.devices.remove(device_id)
        except ValueError as exc:
            self._send_json(404, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": "falha ao gravar devices.json",
                                  "detail": str(exc)})
            return
        logger.info("device %s removido por %s", device_id, session[0])
        self._send_json(200, {"ok": True})

    def _post_rotate_key(self, device_id: str) -> None:
        """Troca a ``api_key`` de um aparelho (so' admin)."""
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        try:
            api_key = self.admin_state.devices.rotate_key(device_id)
        except ValueError as exc:
            self._send_json(404, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": "falha ao gravar devices.json",
                                  "detail": str(exc)})
            return
        logger.info("api_key de %s trocada por %s", device_id, session[0])
        self._send_json(200, {"ok": True, "api_key": api_key})

    # -- contas ------------------------------------------------------------

    def _post_account(self) -> None:
        """Cria uma conta (so' admin)."""
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        try:
            created = self.admin_state.create_account(
                str(payload.get("username") or ""),
                str(payload.get("password") or ""),
                str(payload.get("role") or ROLE_USER))
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": "falha ao gravar users.json",
                                  "detail": str(exc)})
            return
        logger.info("conta %s criada por %s", created["username"], session[0])
        self._send_json(200, {"ok": True, **created})

    def _put_account(self, username: str) -> None:
        """Troca senha e/ou papel de uma conta (so' admin)."""
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        password = payload.get("password")
        role = payload.get("role")
        try:
            updated = self.admin_state.update_account(
                username,
                None if password is None else str(password),
                None if role is None else str(role))
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": "falha ao gravar users.json",
                                  "detail": str(exc)})
            return
        logger.info("conta %s alterada por %s", username, session[0])
        self._send_json(200, {"ok": True, **updated})

    def _delete_account(self, username: str) -> None:
        """Remove uma conta (so' admin)."""
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        try:
            self.admin_state.remove_account(username)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": "falha ao gravar users.json",
                                  "detail": str(exc)})
            return
        logger.info("conta %s removida por %s", username, session[0])
        self._send_json(200, {"ok": True})

    def _post_own_password(self) -> None:
        """Troca a propria senha, exigindo a atual."""
        session = self._require_auth(need_csrf=True)
        if session is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        try:
            self.admin_state.change_own_password(
                session[0], str(payload.get("current") or ""),
                str(payload.get("password") or ""), keep_token=session[2])
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": "falha ao gravar a senha",
                                  "detail": str(exc)})
            return
        self._send_json(200, {"ok": True})

    def _post_revoke_sessions(self) -> None:
        """Derruba todas as sessoes do painel (so' admin)."""
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        count = self.admin_state.invalidate_all()
        logger.warning("%s encerrou %d sessao(oes) do painel", session[0], count)
        self._send_json(200, {"ok": True, "revoked": count})

    def _post_component_install(self, component_id: str) -> None:
        """Pede a instalacao de um componente (so' admin)."""
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        try:
            request = self.admin_state.request_component_install(
                component_id, session[0])
        except KeyError as exc:
            self._send_json(404, {"ok": False, "error": str(exc.args[0])})
            return
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            self._send_json(500, {"ok": False,
                                  "error": "nao foi possivel pedir a instalacao",
                                  "detail": str(exc)})
            return
        logger.info("instalacao de %s pedida por %s", component_id, session[0])
        self._send_json(202, {"ok": True, **request})

    # -- downloads ---------------------------------------------------------

    def _get_kokoro_offer(self) -> None:
        """O que o painel oferece para instalar a voz (versao mais atual)."""
        if self._require_auth() is None:
            return
        refresh = urllib.parse.parse_qs(
            urllib.parse.urlsplit(self.path).query).get("refresh") == ["1"]
        try:
            self._send_json(200, self.admin_state.kokoro_offer(refresh=refresh))
        except (OSError, ValueError) as exc:
            self._send_json(503, {"ok": False,
                                  "error": "nao consegui consultar a versao da voz",
                                  "detail": str(exc)})

    def _get_downloads(self) -> None:
        """Lista de downloads (para a barra de progresso)."""
        if self._require_auth() is None:
            return
        self._send_json(200, {"downloads": self.admin_state.downloads_overview()})

    def _get_download(self, job_id: str) -> None:
        """Estado de um download."""
        if self._require_auth() is None:
            return
        try:
            self._send_json(200, self.admin_state.download_state(job_id))
        except LookupError as exc:
            self._send_json(404, {"ok": False, "error": str(exc.args[0])})

    def _delete_download(self, job_id: str) -> None:
        """Apaga os arquivos de um download (so' admin)."""
        if self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN) is None:
            return
        self.admin_state.remove_download(job_id)
        self._send_json(200, {"ok": True})

    def _put_upload(self, job_id: str) -> None:
        """Recebe um arquivo pelo corpo cru da requisicao (so' admin).

        Corpo cru em vez de ``multipart/form-data``: o navegador envia o proprio
        ``File`` como body, sem montar formulario, e do lado do servidor basta
        ler ``Content-Length`` bytes. Nada de parser de multipart, nada de
        carregar 5 GB em memoria.

        O nome vem do cabecalho ``X-Filename`` (a rota so' carrega o destino).
        """
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send_json(400, {"ok": False, "error": "Content-Length invalido"})
            return
        if length <= 0:
            self._send_json(400, {"ok": False, "error": "arquivo vazio"})
            return
        raw_name = urllib.parse.unquote(str(self.headers.get("X-Filename") or ""))
        if not raw_name:
            self._send_json(400, {"ok": False, "error": "cabecalho X-Filename ausente"})
            return
        try:
            job = self.admin_state.receive_upload(
                session[0], job_id, raw_name, self.rfile.read, length)
        except ValueError as exc:
            self.close_connection = True
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except DownloadError as exc:
            self.close_connection = True
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        logger.info("envio de %s concluido por %s (%d bytes)", raw_name,
                    session[0], length)
        self._send_json(200, {"ok": True, "job": job})

    def _post_download_cancel(self, job_id: str) -> None:
        """Cancela um download em andamento (so' admin).

        Um download e' um trabalho do servidor: cancelar apaga a intencao de
        instalar e interrompe a transferencia. O morador pode *ver* o progresso
        (e' o que explica por que o assistente esta' mudo), mas nao desfazer o
        que o administrador pediu.
        """
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        self.admin_state.cancel_download(job_id)
        logger.info("download %s cancelado por %s", job_id, session[0])
        self._send_json(200, {"ok": True})

    def _post_kokoro_refresh(self) -> None:
        """Reconsulta a API de releases (ignora o cache de 6 h)."""
        if self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN) is None:
            return
        try:
            self._send_json(200, self.admin_state.kokoro_offer(refresh=True))
        except (OSError, ValueError) as exc:
            self._send_json(503, {"ok": False,
                                  "error": "nao consegui consultar a versao da voz",
                                  "detail": str(exc)})

    def _post_kokoro_download(self) -> None:
        """Baixa os modelos da voz e pede a instalacao ao terminar."""
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        try:
            result = self.admin_state.start_kokoro_download(session[0])
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        logger.info("download da voz pedido por %s", session[0])
        self._send_json(202, {"ok": True, **result})

    def _get_model_catalog(self) -> None:
        """Modelos do manifesto (para o seletor)."""
        if self._require_auth() is None:
            return
        self._send_json(200, {"models": self.admin_state.catalog.model_catalog()})

    def _post_model_download(self) -> None:
        """Baixa um `.gguf`: link colado ou o recomendado (so' admin)."""
        session = self._require_auth(need_csrf=True, minimum_role=ROLE_ADMIN)
        if session is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        url = payload.get("url")
        save_as = payload.get("save_as")
        try:
            result = self.admin_state.start_model_download(
                session[0],
                str(url).strip() if isinstance(url, str) and url.strip() else None,
                str(save_as).strip() if isinstance(save_as, str) and save_as.strip()
                else None)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        logger.info("download de modelo pedido por %s", session[0])
        self._send_json(202, {"ok": True, **result})

    def _post_rebuild(self) -> None:
        """Reconstroi o ``sessions.db`` e responde com as contagens."""
        session = self._require_auth(need_csrf=True)
        if session is None:
            return
        try:
            counts = self.admin_state.rebuild()
        except Exception as exc:
            logger.error("rebuild disparado por %s falhou", session[0], exc_info=True)
            self._send_json(500, {"ok": False, "error": "rebuild falhou",
                                  "detail": str(exc)})
            return
        logger.info("rebuild disparado por %s", session[0])
        self._send_json(200, {"ok": True, "counts": counts})


def serve(state: AdminState, host: str | None = None, port: int | None = None) -> None:
    """Sobe a interface e bloqueia ate ``KeyboardInterrupt``.

    Nao registra handlers de sinal: o processo que chamar ``serve`` (normalmente
    ``hub/main.py``) e dono do ciclo de vida e do SIGTERM.
    """
    AdminRequestHandler.admin_state = state
    bind_host = host or state.listen_host
    bind_port = port or state.listen_port
    server = http.server.ThreadingHTTPServer((bind_host, bind_port), AdminRequestHandler)
    server.daemon_threads = True

    logger.info("admin ouvindo em http://%s:%d/admin/", bind_host, bind_port)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        logger.info("admin interrompido pelo teclado")
    finally:
        server.server_close()
        logger.info("admin encerrado")
