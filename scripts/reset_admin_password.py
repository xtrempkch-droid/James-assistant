#!/usr/bin/env python3
"""Define (ou redefine) a senha do painel admin.

O `/config/admin.json` guarda so' o HASH da senha (pbkdf2-sha256, 600k
iteracoes). A senha em claro existe uma unica vez, no arquivo de credenciais
gerado na instalacao. Se esse arquivo for perdido - ou reescrito por engano -
a senha e' irrecuperavel e o painel fica inacessivel.

Este script resolve isso: gera uma senha nova, troca o hash e registra a senha
em claro no arquivo de credenciais.

Uso::

    sudo python3 -m scripts.reset_admin_password
    sudo python3 -m scripts.reset_admin_password --password 'minha-senha'
    sudo python3 -m scripts.reset_admin_password --dry-run

Exit codes: 0 ok | 1 uso invalido | 2 config/credenciais inacessiveis
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

DEFAULT_CONFIG_DIR = "/config"
DEFAULT_CRED_FILE = "/root/james-credentials.txt"

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_CONFIG = 2

# Parametros do hash. Precisam casar com o que hub/admin.py aceita: o formato
# e' pbkdf2_sha256$<iteracoes>$<salt_hex>$<hash_hex>.
HASH_ALGORITHM = "pbkdf2_sha256"
HASH_ITERATIONS = 600000
MIN_PASSWORD_LENGTH = 8

CRED_HEADER = "# James-assistant - credenciais desta instalacao"


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = argparse.ArgumentParser(
        prog="reset_admin_password",
        description="Define uma nova senha para o painel admin (:8090).",
    )
    parser.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR,
                        help=f"onde fica admin.json (default {DEFAULT_CONFIG_DIR})")
    parser.add_argument("--cred-file", default=DEFAULT_CRED_FILE,
                        help=f"arquivo de credenciais (default {DEFAULT_CRED_FILE})")
    parser.add_argument("--password", default=None,
                        help="usa esta senha em vez de gerar uma aleatoria")
    parser.add_argument("--dry-run", action="store_true",
                        help="mostra o que faria, sem gravar")
    return parser.parse_args(argv)


def _generate_password() -> str:
    """Senha aleatoria de 18 bytes em base64url (24 caracteres)."""
    return secrets.token_urlsafe(18)


def make_hash(password: str) -> str:
    """Gera o hash no formato aceito por ``hub.admin``."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 salt, HASH_ITERATIONS)
    return "%s$%d$%s$%s" % (HASH_ALGORITHM, HASH_ITERATIONS, salt.hex(), digest.hex())


def _load_payload(path: Path) -> dict:
    """Conteudo atual do ``admin.json`` (``{}`` se ausente ou invalido).

    Ler o arquivo inteiro (e nao so' o usuario) e' essencial: ``admin.json``
    tambem guarda ``listen_host`` e ``listen_port``. Reescrever o arquivo com
    apenas ``username``/``password_hash`` jogava o endereco de escuta fora e o
    painel voltava a escutar so' em 127.0.0.1 -- ou seja, parava de abrir pela
    rede depois de um reset de senha.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _load_username(path: Path) -> str:
    """Nome de usuario configurado, ou ``admin`` se o arquivo nao existir."""
    username = _load_payload(path).get("username")
    return username if isinstance(username, str) and username else "admin"


def _write_json_secure(path: Path, payload: dict, *, dry_run: bool) -> None:
    """Grava o JSON com permissao 0640 e dono hub:hub quando possivel."""
    if dry_run:
        return
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)
    try:
        import grp
        import pwd
        uid = pwd.getpwnam("hub").pw_uid
        gid = grp.getgrnam("hub").gr_gid
        os.chown(path, uid, gid)
    except (KeyError, ImportError, OSError):
        # Sem o usuario hub (ex.: rodando fora do servidor), segue como root.
        pass


def _update_cred_file(path: Path, username: str, password: str, *,
                      dry_run: bool) -> None:
    """Substitui (ou acrescenta) a linha do admin, preservando as demais."""
    lines: list[str] = []
    # `path.exists()` levanta PermissionError quando o diretorio pai e'
    # fechado (ex.: rodar como usuario comum e o arquivo estar em /root).
    # Testar com try/except e' o unico jeito de nao estourar aqui.
    try:
        if path.exists():
            lines = [l.rstrip("\n") for l in path.read_text(encoding="utf-8").splitlines()]
    except OSError as exc:
        raise ValueError(f"nao consegui ler {path}: {exc}") from None

    lines = [l for l in lines if not l.startswith("%s " % username)
             and not l.startswith("%s\t" % username)]
    if not any(l.startswith("#") for l in lines):
        lines.insert(0, CRED_HEADER)
    lines.append("%-12s usuario %s / senha %s" % (username, username, password))

    if dry_run:
        return
    try:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(path, 0o600)
    except OSError as exc:
        raise ValueError(f"nao consegui gravar {path}: {exc}") from None


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; devolve o exit code do contrato."""
    args = _parse_args(argv)

    admin_path = Path(args.config_dir) / "admin.json"
    cred_path = Path(args.cred_file)

    if args.password is not None and len(args.password) < MIN_PASSWORD_LENGTH:
        print("erro: a senha precisa ter pelo menos %d caracteres"
              % MIN_PASSWORD_LENGTH, file=sys.stderr)
        return EXIT_USAGE

    username = _load_username(admin_path)
    password = args.password or _generate_password()

    # Parte do conteudo atual para nao perder listen_host/listen_port nem
    # qualquer chave que o instalador tenha deixado no arquivo.
    payload = _load_payload(admin_path)
    payload["username"] = username
    payload["password_hash"] = make_hash(password)

    try:
        _write_json_secure(admin_path, payload, dry_run=args.dry_run)
    except ValueError as exc:
        print("erro: %s" % exc, file=sys.stderr)
        return EXIT_CONFIG

    # A senha ja' foi trocada. Falhar em registra-la no arquivo de credenciais
    # nao pode desfazer isso -- so' vira um aviso, porque a senha esta' impressa
    # logo abaixo e o operador consegue anotar.
    try:
        _update_cred_file(cred_path, username, password, dry_run=args.dry_run)
        cred_written = True
    except ValueError as exc:
        print("aviso: %s" % exc, file=sys.stderr)
        print("aviso: a senha abaixo NAO foi registrada no arquivo de credenciais",
              file=sys.stderr)
        cred_written = False

    if args.dry_run:
        print("[dry-run] atualizaria %s e registraria a senha em %s"
              % (admin_path, cred_path))
        return EXIT_OK

    print("senha do admin definida")
    print("  usuario : %s" % username)
    print("  senha   : %s" % password)
    if cred_written:
        print("  arquivo : %s (0600)" % cred_path)
    else:
        print("  arquivo : (nao gravado -- anote a senha acima)")
    print("")
    print("reinicie o painel para aplicar:")
    print("  sudo rc-service james-admin restart      # Alpine")
    print("  sudo systemctl restart admin.service     # Debian/Ubuntu")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
