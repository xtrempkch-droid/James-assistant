"""Interface web administrativa do Hub, nao privilegiada (GDS secao 13 e 15).

Serve em porta separada do ``hub/api.py`` e trata apenas o que muda sem reboot:
``models.json``, ``priorities.json`` e o rebuild do ``sessions.db``. Troca de
perfil de hardware continua sendo boot-time.

Seguranca: senha em PBKDF2-HMAC-SHA256 comparada em tempo constante, sessao em
cookie HMAC-assinado (``HttpOnly``, ``SameSite=Strict``, ``Path=/admin``),
token CSRF em todo ``PUT``/``POST`` de escrita, rate limit de login por IP e
recusa de ``listen_host`` fora da rede local.

Hash da senha (formato aceito em ``admin.json``)::

    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", senha.encode(), salt, 600000)
    hash_str = f"pbkdf2_sha256$600000${salt.hex()}${digest.hex()}"
"""

from __future__ import annotations

import hashlib
import hmac
import html
import http.cookies
import http.server
import json
import logging
import os
import secrets
import threading
import time
import urllib.parse
from pathlib import Path

from hub import __version__
from hub.schema import validate_json_schema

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
PRIORITY_LEVELS = frozenset({"low", "normal", "high"})
PRIORITIES_SECTIONS = ("by_model", "by_device", "aging", "retention")
BANNER = ("Alteracoes em models.json/priorities.json exigem restart do Hub "
          "(systemctl restart hub) para ter efeito.")

_CSS = """
body { font-family: monospace; max-width: 960px; margin: 2em auto;
       padding: 0 1em; background: #fafafa; color: #222; }
textarea { width: 100%; min-height: 300px; font-family: monospace; }
button { padding: 0.5em 1em; margin: 0.5em 0.5em 0.5em 0; }
input { padding: 0.4em; margin: 0.2em 0; font-family: monospace; }
table { border-collapse: collapse; margin: 0.5em 0; }
td, th { border: 1px solid #ccc; padding: 0.3em 0.6em; text-align: left; }
.banner { background: #fff3cd; border: 1px solid #ffc107;
          padding: 1em; margin-bottom: 1em; }
.error { color: #c00; }
.ok { color: #070; }
"""

_JS = """
const CSRF = document.querySelector('meta[name="csrf-token"]').content;
function setStatus(id, text, ok) {
  const el = document.getElementById(id);
  el.textContent = text;
  el.className = ok ? 'ok' : 'error';
}
async function call(path, opts, statusId, done) {
  try {
    const res = await fetch(path, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const extra = (data.errors || []).join('; ');
      setStatus(statusId, 'Erro: ' + (data.error || res.status) +
        (extra ? ' - ' + extra : ''), false);
      return;
    }
    setStatus(statusId, done(data), true);
  } catch (err) {
    setStatus(statusId, 'Falha: ' + err, false);
  }
}
function saveFile(path, areaId, statusId) {
  setStatus(statusId, 'Salvando...', true);
  call(path, {method: 'PUT',
    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': CSRF},
    body: document.getElementById(areaId).value}, statusId,
    () => 'Salvo. Reinicie o Hub para aplicar.');
}
function rebuildDb() {
  if (!confirm('Rebuild pode levar minutos. Continuar?')) return;
  setStatus('rebuild-status', 'Reconstruindo...', true);
  call('/admin/api/rebuild', {method: 'POST', headers: {'X-CSRF-Token': CSRF}},
    'rebuild-status', (d) => 'Rebuild concluido: ' + JSON.stringify(d.counts || {}));
}
"""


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
    """Decompoe ``pbkdf2_sha256$iter$salt$hash``; ``None`` se malformado."""
    parts = password_hash.split("$")
    if len(parts) != 4 or parts[0] != PBKDF2_PREFIX:
        return None
    try:
        iterations, salt, digest = int(parts[1]), bytes.fromhex(parts[2]), bytes.fromhex(parts[3])
    except ValueError:
        return None
    if iterations <= 0 or not salt or not digest:
        return None
    return PBKDF2_PREFIX, iterations, salt, digest


class AdminState:
    """Configuracao, sessoes e acesso aos arquivos editaveis da interface web.

    ``hub_state`` e opcional: sem ele a interface continua servindo os editores
    e apenas o painel de metricas/rebuild fica em modo degradado.
    """

    def __init__(self, config_dir: str, memoria_dir: str, schema_dir: str,
                 hub_state=None, secret_path: str | None = None) -> None:
        """Carrega ``admin.json`` e a chave HMAC; ``ValueError``/``RuntimeError``.

        ``secret_path`` e injetavel para testes, como ``cache_dir`` em
        ``greetings.GreetingSelector``: ``None`` usa o default de producao,
        ``/etc/hub/secret`` (GDS secao 13), mas o caller decide o caminho.
        """
        self._config_dir = Path(config_dir)
        self._memoria_dir = Path(memoria_dir)
        self._schema_dir = Path(schema_dir)
        self._secret_path = SECRET_PATH if secret_path is None else Path(secret_path)
        self.hub_state = hub_state
        self._config = self._load_config()
        self._secret = self._load_secret()
        self._sessions: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._csrf_secret = os.urandom(32)
        self._login_attempts: dict[str, list[float]] = {}
        self._models_path = self._config_dir / "models.json"
        self._priorities_path = self._config_dir / "priorities.json"
        self._models_schema = self._load_models_schema()

    # -- configuracao ------------------------------------------------------

    def _load_config(self) -> dict:
        """Le e valida ``admin.json``."""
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
        return {"username": payload["username"], "password_hash": payload["password_hash"],
                "session_ttl_s": float(ttl), "listen_host": host, "listen_port": port}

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

    def check_password(self, username: str, password: str) -> bool:
        """Compara credenciais em tempo constante (PBKDF2 + ``compare_digest``)."""
        parsed = _parse_priority_hash(str(self._config["password_hash"]))
        if parsed is None:
            return False
        _, iterations, salt, expected = parsed
        candidate = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"),
                                        salt, iterations)
        password_ok = hmac.compare_digest(candidate, expected)
        user_ok = hmac.compare_digest((username or "").encode("utf-8"),
                                      str(self._config["username"]).encode("utf-8"))
        return bool(password_ok and user_ok)

    def create_session(self, username: str) -> tuple[str, float]:
        """Cria a sessao e devolve ``(token, expires_ts)``."""
        token = secrets.token_urlsafe(32)
        expires = time.time() + float(self._config["session_ttl_s"])
        with self._lock:
            self._sessions[token] = {"user": username, "expires_ts": expires}
        logger.info("sessao admin criada para %s", username)
        return token, expires

    def validate_session(self, token: str) -> str | None:
        """Devolve o usuario da sessao valida, ou ``None`` (purgando expiradas)."""
        if not token:
            return None
        now = time.time()
        with self._lock:
            for key in [k for k, v in self._sessions.items() if v["expires_ts"] <= now]:
                self._sessions.pop(key, None)
            session = self._sessions.get(token)
            if session is None or session["expires_ts"] <= now:
                return None
            return str(session["user"])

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

    def resolve_cookie(self, cookie_value: str) -> tuple[str, str] | None:
        """Valida o cookie e devolve ``(username, token)`` ou ``None``."""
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

        username = self.validate_session(token)
        return None if username is None else (username, token)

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


# ------------------------------- HTML -------------------------------------


def _page(title: str, body: str, head_extra: str = "") -> str:
    """Envelopa ``body`` no documento HTML minimo."""
    return (
        "<!DOCTYPE html><html lang=\"pt-BR\"><head><meta charset=\"utf-8\">"
        f"<title>{html.escape(title)}</title><style>{_CSS}</style>{head_extra}"
        f"</head><body>{body}</body></html>"
    )


def _html_login(error: str | None = None) -> str:
    """Formulario de login; ``error`` aparece em vermelho quando presente."""
    message = f'<p class="error">{html.escape(error)}</p>' if error else ""
    body = (
        "<h1>James-assistant Admin</h1>"
        f"{message}"
        '<form method="post" action="/admin/login">'
        '<label>Usuario<br><input name="username" autocomplete="username" required></label><br>'
        '<label>Senha<br><input name="password" type="password" '
        'autocomplete="current-password" required></label><br>'
        '<button type="submit">Entrar</button></form>'
    )
    return _page("Login - James-assistant Admin", body)


def _html_dashboard(state: AdminState, username: str, csrf: str) -> str:
    """Painel autenticado com editores, metricas e manutencao."""
    models = json.dumps(state.read_models(), ensure_ascii=False, indent=2)
    priorities = json.dumps(state.read_priorities(), ensure_ascii=False, indent=2)
    head = (f'<meta name="csrf-token" content="{html.escape(csrf)}">'
            f"<script>{_JS}</script>")
    body = (
        f'<div class="banner">{html.escape(BANNER)}</div>'
        "<h1>James-assistant Admin</h1>"
        f"<p>Usuario: <strong>{html.escape(username)}</strong> "
        '<a href="/admin/logout">Sair</a></p>'
        "<h2>Models</h2>"
        f'<textarea id="models-json">{html.escape(models)}</textarea><br>'
        '<button onclick="saveFile(\'/admin/api/models\', \'models-json\', '
        '\'models-status\')">Salvar models</button>'
        '<span id="models-status"></span>'
        "<h2>Priorities</h2>"
        f'<textarea id="priorities-json">{html.escape(priorities)}</textarea><br>'
        '<button onclick="saveFile(\'/admin/api/priorities\', \'priorities-json\', '
        '\'priorities-status\')">Salvar priorities</button>'
        '<span id="priorities-status"></span>'
        "<h2>Metricas</h2><pre id=\"metrics\">carregando...</pre>"
        "<h2>Manutencao</h2>"
        '<button onclick="rebuildDb()">Rebuild DB</button>'
        '<span id="rebuild-status"></span>'
    )
    script = """<script>
(async () => {
  const box = document.getElementById('metrics');
  try {
    const res = await fetch('/admin/api/metrics');
    box.textContent = JSON.stringify(await res.json(), null, 2);
  } catch (err) { box.textContent = 'erro: ' + err; }
})();
</script>"""
    return _page("James-assistant Admin", body + script, head)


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

    def _send_json(self, code: int, data: dict) -> None:
        """Envia JSON UTF-8."""
        self._send_bytes(code, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                         "application/json; charset=utf-8")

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

    def _get_session(self) -> tuple[str, str] | None:
        """Sessao atual como ``(username, token)`` ou ``None``."""
        value = self._cookie_value()
        return None if value is None else self.admin_state.resolve_cookie(value)

    def _require_auth(self, need_csrf: bool = False) -> tuple[str, str] | None:
        """Exige sessao valida (e CSRF, se ``need_csrf``); responde 401/403."""
        session = self._get_session()
        if session is None:
            self._send_json(401, {"ok": False, "error": "nao autenticado"})
            return None
        if need_csrf:
            header = str(self.headers.get("X-CSRF-Token") or "")
            if not self.admin_state.verify_csrf_token(session[1], header):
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
        try:
            if handler is None:
                self._send_json(404, {"ok": False, "error": "rota inexistente",
                                      "detail": route})
            else:
                handler()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            logger.exception("erro nao tratado em %s %s", method, route)
            self._send_json(500, {"ok": False, "error": "erro interno"})
        finally:
            logger.info("%s %s %.0f ms", method, route,
                        (time.monotonic() - started) * 1000)

    def do_GET(self) -> None:
        """Paginas e APIs de leitura."""
        self._dispatch("GET", {
            "/admin/login": self._get_login,
            "/admin/logout": self._do_logout,
            "/admin": self._get_dashboard,
            "/admin/api/models": self._get_models,
            "/admin/api/priorities": self._get_priorities,
            "/admin/api/metrics": self._get_metrics,
        })

    def do_POST(self) -> None:
        """Login, logout, rebuild e escrita por POST."""
        self._dispatch("POST", {
            "/admin/login": self._post_login,
            "/admin/logout": self._do_logout,
            "/admin/api/models": self._put_models,
            "/admin/api/priorities": self._put_priorities,
            "/admin/api/rebuild": self._post_rebuild,
        })

    def do_PUT(self) -> None:
        """Edicao de models/priorities por PUT."""
        self._dispatch("PUT", {
            "/admin/api/models": self._put_models,
            "/admin/api/priorities": self._put_priorities,
        })

    # -- login/logout ------------------------------------------------------

    def _get_login(self) -> None:
        """Mostra o formulario, ou redireciona quando ja autenticado."""
        if self._get_session() is not None:
            self._send_redirect("/admin/")
            return
        self._send_html(200, _html_login())

    def _post_login(self) -> None:
        """Valida credenciais, aplica rate limit e abre a sessao."""
        ip = self.client_address[0]
        retry_after = self.admin_state.login_retry_after(ip)
        if retry_after:
            self._send_json(429, {"ok": False, "error": "muitas tentativas",
                                  "detail": f"tente em {retry_after}s"})
            return

        raw = self._read_body()
        if raw is None:
            return
        form = urllib.parse.parse_qs(raw.decode("utf-8", errors="replace"))
        username = (form.get("username") or [""])[0]
        password = (form.get("password") or [""])[0]

        if not self.admin_state.check_password(username, password):
            self.admin_state.note_login_failure(ip)
            logger.warning("login admin falhou para %r de %s", username, ip)
            self._send_html(401, _html_login("credenciais invalidas"))
            return

        self.admin_state.clear_login_failures(ip)
        token, expires = self.admin_state.create_session(
            self.admin_state.config_username)
        cookie = self.admin_state.sign_cookie(token, expires)
        ttl = max(int(expires - time.time()), 1)
        self._send_redirect("/admin/", {"Set-Cookie": self._session_cookie(cookie, ttl)})

    def _do_logout(self) -> None:
        """Encerra a sessao e limpa o cookie (idempotente, sem auth)."""
        session = self._get_session()
        if session is not None:
            self.admin_state.delete_session(session[1])
        self._send_redirect("/admin/login",
                            {"Set-Cookie": self._session_cookie("", 0)})

    # -- paginas -----------------------------------------------------------

    def _get_dashboard(self) -> None:
        """Painel autenticado, ou redirect para o login."""
        session = self._get_session()
        if session is None:
            self._send_redirect("/admin/login")
            return
        username, token = session
        csrf = self.admin_state.make_csrf_token(token)
        self._send_html(200, _html_dashboard(self.admin_state, username, csrf))

    # -- APIs --------------------------------------------------------------

    def _get_models(self) -> None:
        """Conteudo atual de ``models.json``."""
        if self._require_auth() is None:
            return
        self._send_json(200, self.admin_state.read_models())

    def _get_priorities(self) -> None:
        """Conteudo atual de ``priorities.json``."""
        if self._require_auth() is None:
            return
        self._send_json(200, self.admin_state.read_priorities())

    def _get_metrics(self) -> None:
        """Metricas read-only do Hub."""
        if self._require_auth() is None:
            return
        self._send_json(200, self.admin_state.metrics())

    def _put_models(self) -> None:
        """Valida e grava ``models.json``."""
        session = self._require_auth(need_csrf=True)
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
        """Valida e grava ``priorities.json``."""
        session = self._require_auth(need_csrf=True)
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
            self._send_json(500, {"ok": False, "error": "falha ao gravar priorities.json",
                                  "detail": str(exc)})
            return

        logger.info("priorities.json editado por %s", session[0])
        self._send_json(200, {"ok": True, "restart_required": True})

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
