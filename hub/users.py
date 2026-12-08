"""Contas do painel com papeis (``admin`` e ``user``).

Duas pessoas usam o painel, com poderes diferentes:

``user``   o morador. Ajusta o que e' do dia a dia: quais aparelhos existem,
           nome de exibicao, ligar/desligar aparelho, saudacoes, testar o
           assistente e reconstruir o indice. Nao ve' nem troca chave de API.

``admin``  quem administra o sistema. Alem de tudo do ``user``, edita os
           arquivos crus (``models.json``/``priorities.json``), cria e remove
           contas, reseta senhas, troca chaves de API, muda o endereco de
           escuta e rotaciona o segredo de sessao.

Por que dois arquivos: ``admin.json`` ja' existia e guarda a conta original
(que passa a ser ``admin``) junto com ``listen_host``/``listen_port``. Migrar
aquele arquivo quebraria instalacoes existentes e poderia perder a senha. As
outras contas moram em ``users.json``, criado na instalacao.

Formato de ``users.json``::

    {"users": [{"username": "user", "role": "user",
                "password_hash": "pbkdf2_sha256$600000$<salt>$<hash>",
                "created_ts": 1765226400}]}

O hash e' o mesmo formato de ``admin.json`` (PBKDF2-HMAC-SHA256, 600k
iteracoes), e a verificacao e' feita em tempo constante.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

PBKDF2_PREFIX = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 600000
MIN_PASSWORD_LENGTH = 8
MIN_USERNAME_LENGTH = 2
MAX_USERNAME_LENGTH = 32
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

ROLE_ADMIN = "admin"
ROLE_USER = "user"
ROLES = (ROLE_ADMIN, ROLE_USER)

# Ordem de poder. Serve para comparar papeis sem espalhar if/elif pelo codigo.
ROLE_RANK = {ROLE_USER: 1, ROLE_ADMIN: 2}

USERS_FILE_NAME = "users.json"


# ---------------------------- hash de senha --------------------------------


def make_password_hash(password: str) -> str:
    """Gera ``pbkdf2_sha256$<iteracoes>$<salt_hex>$<hash_hex>``."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"),
                                 salt, PBKDF2_ITERATIONS)
    return "%s$%d$%s$%s" % (PBKDF2_PREFIX, PBKDF2_ITERATIONS, salt.hex(), digest.hex())


def parse_password_hash(value: str) -> tuple[int, bytes, bytes] | None:
    """Devolve ``(iteracoes, salt, hash)`` ou ``None`` se o formato for invalido."""
    if not isinstance(value, str):
        return None
    parts = value.split("$")
    if len(parts) != 4 or parts[0] != PBKDF2_PREFIX:
        return None
    try:
        iterations = int(parts[1])
    except ValueError:
        return None
    if iterations <= 0:
        return None
    try:
        salt = bytes.fromhex(parts[2])
        digest = bytes.fromhex(parts[3])
    except ValueError:
        return None
    if not salt or not digest:
        return None
    return iterations, salt, digest


def verify_password(password: str, password_hash: str) -> bool:
    """Confere ``password`` contra ``password_hash`` em tempo constante."""
    parsed = parse_password_hash(password_hash)
    if parsed is None:
        return False
    iterations, salt, expected = parsed
    try:
        candidate = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"),
                                        salt, iterations)
    except (ValueError, OverflowError):
        return False
    return hmac.compare_digest(candidate, expected)


def validate_password(password: str) -> str | None:
    """Devolve a mensagem de erro, ou ``None`` quando aceitavel."""
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        return "a senha precisa ter pelo menos %d caracteres" % MIN_PASSWORD_LENGTH
    if password.strip() != password:
        return "a senha nao pode comecar ou terminar com espaco"
    return None


def validate_username(username: str) -> str | None:
    """Devolve a mensagem de erro, ou ``None`` quando aceitavel."""
    if not isinstance(username, str):
        return "nome de usuario invalido"
    name = username.strip()
    if not (MIN_USERNAME_LENGTH <= len(name) <= MAX_USERNAME_LENGTH):
        return ("o nome precisa ter entre %d e %d caracteres"
                % (MIN_USERNAME_LENGTH, MAX_USERNAME_LENGTH))
    if not USERNAME_RE.match(name):
        return ("use apenas letras minusculas, numeros, '-' e '_', "
                "comecando por letra ou numero")
    return None


def role_at_least(role: str, minimum: str) -> bool:
    """``True`` quando ``role`` tem poder igual ou maior que ``minimum``."""
    return ROLE_RANK.get(role, 0) >= ROLE_RANK.get(minimum, 99)


# ------------------------------ armazenamento ------------------------------


class UserStore:
    """Le e grava ``<config-dir>/users.json`` com escrita atomica.

    O arquivo guarda **somente** contas que nao sao a original do
    ``admin.json``. Assim, apagar ``users.json`` nao tranca ninguem fora do
    painel: a conta admin continua valendo.
    """

    def __init__(self, config_dir: str | Path) -> None:
        """Guarda o diretorio; nada e' lido ate' o primeiro uso."""
        self._path = Path(config_dir) / USERS_FILE_NAME
        # RLock: set_role() confere a contagem de admins enquanto segura o
        # lock, e um Lock simples travaria o proprio processo.
        self._lock = threading.RLock()
        self._users: list[dict] = []
        self.reload()

    # -- leitura -----------------------------------------------------------

    @property
    def path(self) -> Path:
        """Caminho do arquivo de contas."""
        return self._path

    def reload(self) -> None:
        """(Re)le o arquivo do disco, ignorando entradas invalidas."""
        users: list[dict] = []
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            payload = {"users": []}
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("%s ilegivel (%s); comecando vazio", self._path, exc)
            payload = {"users": []}

        raw = payload.get("users") if isinstance(payload, dict) else None
        for entry in raw if isinstance(raw, list) else []:
            if not isinstance(entry, dict):
                continue
            name = entry.get("username")
            role = entry.get("role")
            password_hash = entry.get("password_hash")
            if validate_username(name) is not None:
                logger.warning("%s: conta com nome invalido ignorada (%r)",
                               self._path, name)
                continue
            if role not in ROLES:
                logger.warning("%s: conta %s com papel invalido (%r); ignorada",
                               self._path, name, role)
                continue
            if parse_password_hash(password_hash) is None:
                logger.warning("%s: conta %s com hash invalido; ignorada",
                               self._path, name)
                continue
            users.append({"username": str(name).strip(), "role": role,
                          "password_hash": password_hash,
                          "created_ts": int(entry.get("created_ts") or 0)})
        with self._lock:
            self._users = users

    def all(self) -> list[dict]:
        """Contas cadastradas, sem o hash (para a API e o HTML)."""
        with self._lock:
            return [{"username": u["username"], "role": u["role"],
                     "created_ts": u["created_ts"]} for u in self._users]

    def count_admins(self) -> int:
        """Quantas contas com papel ``admin`` existem neste arquivo."""
        with self._lock:
            return sum(1 for u in self._users if u["role"] == ROLE_ADMIN)

    def get(self, username: str) -> dict | None:
        """Copia da conta (com hash) ou ``None``."""
        name = (username or "").strip()
        with self._lock:
            for user in self._users:
                if user["username"] == name:
                    return dict(user)
        return None

    def authenticate(self, username: str, password: str) -> str | None:
        """Devolve o papel quando a senha confere, senao ``None``."""
        user = self.get(username)
        if user is None:
            # Comparacao de tempo constante tambem quando o usuario nao existe,
            # para nao revelar quais nomes sao validos pelo tempo de resposta.
            verify_password(password or "", make_password_hash("x"))
            return None
        return user["role"] if verify_password(password or "",
                                               user["password_hash"]) else None

    # -- escrita -----------------------------------------------------------

    def _save(self) -> None:
        """Grava o arquivo com ``tmp`` + ``os.replace`` (0600)."""
        payload = {"users": self._users}
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self._path)

    def add(self, username: str, password: str, role: str) -> None:
        """Cria uma conta; ``ValueError`` quando invalida ou duplicada."""
        error = validate_username(username) or validate_password(password)
        if error:
            raise ValueError(error)
        if role not in ROLES:
            raise ValueError("papel invalido: %r" % (role,))
        name = username.strip()
        with self._lock:
            if any(u["username"] == name for u in self._users):
                raise ValueError("ja' existe uma conta com o nome %r" % name)
            self._users.append({"username": name, "role": role,
                                "password_hash": make_password_hash(password),
                                "created_ts": int(time.time())})
            self._save()
        logger.info("conta %s (%s) criada", name, role)

    def set_password(self, username: str, password: str) -> None:
        """Troca a senha; ``ValueError`` quando a conta nao existe."""
        error = validate_password(password)
        if error:
            raise ValueError(error)
        name = (username or "").strip()
        with self._lock:
            for user in self._users:
                if user["username"] == name:
                    user["password_hash"] = make_password_hash(password)
                    self._save()
                    logger.info("senha da conta %s redefinida", name)
                    return
        raise ValueError("conta %r nao existe" % name)

    def set_role(self, username: str, role: str) -> None:
        """Muda o papel de uma conta.

        Nao ha' guarda de "ultimo admin" aqui: a conta raiz de ``admin.json`` e'
        sempre administradora e o painel nunca a remove nem rebaixa, entao o
        sistema nunca fica sem um caminho de volta. Uma guarda que contasse so'
        ``users.json`` recusaria um rebaixamento legitimo.
        """
        if role not in ROLES:
            raise ValueError("papel invalido: %r" % (role,))
        name = (username or "").strip()
        with self._lock:
            for user in self._users:
                if user["username"] == name:
                    user["role"] = role
                    self._save()
                    logger.info("papel da conta %s agora e' %s", name, role)
                    return
        raise ValueError("conta %r nao existe" % name)

    def remove(self, username: str) -> None:
        """Remove uma conta; ``ValueError`` quando nao existe."""
        name = (username or "").strip()
        with self._lock:
            remaining = [u for u in self._users if u["username"] != name]
            if len(remaining) == len(self._users):
                raise ValueError("conta %r nao existe" % name)
            self._users = remaining
            self._save()
        logger.info("conta %s removida", name)

    def ensure(self, username: str, password: str, role: str) -> bool:
        """Cria a conta se ela ainda nao existir. ``True`` quando criou."""
        if self.get(username) is not None:
            return False
        self.add(username, password, role)
        return True
