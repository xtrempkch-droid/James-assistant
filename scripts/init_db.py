"""Inicializa a estrutura de /memoria e o sessions.db (GDS secao 14 e Apendice A).

Roda uma vez no instalador (ou no primeiro boot) e e idempotente: rodar de novo
so confirma o que ja existe, sem apagar dados.

Faz: le o perfil, opcionalmente monta o device de memoria, cria a arvore
``/memoria/{raw,windows,daily,weekly}``, cria/valida o ``sessions.db``, confere
FTS5 e copia os configs de exemplo que ainda nao existem.

Nao faz: instalar dependencias, subir servicos, sintetizar saudacoes, validar o
perfil contra o hardware (isso e ``hub/main.py``).

Exemplo::

    sudo python3 -m scripts.init_db --profile gpu-simples --mount
    python3 -m scripts.init_db --memoria-dir /tmp/memoria_teste \\
        --config-dir ./config --schema-dir doc/schemas
"""

from __future__ import annotations

import argparse
import datetime
import getpass
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from hub.memory import MemoryStore
from hub.schema import validate_json_schema

logger = logging.getLogger("scripts.init_db")

DEFAULT_CONFIG_DIR = "/config"
DEFAULT_MEMORIA_DIR = "/memoria"
DEFAULT_SCHEMA_DIR = "/usr/share/james-assistant/schemas"
DEFAULT_PROFILE = "gpu-simples"

DB_NAME = "sessions.db"
SUBDIRS = ("raw", "windows", "daily", "weekly")
LUKS_NAME = "memoria"
MOUNTS_PATH = Path("/proc/mounts")
EXAMPLE_PATTERNS = ("*.example.json", "*.example.yaml")

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_DEVICE = 2
EXIT_NO_ROOT = 3
EXIT_NO_FTS5 = 4
EXIT_INTEGRITY = 5
EXIT_OTHER = 6

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class _Fatal(Exception):
    """Aborta o bootstrap com um exit code do contrato."""

    def __init__(self, code: int, message: str) -> None:
        """Guarda ``code`` e ``message`` para ``main`` logar e retornar."""
        super().__init__(message)
        self.code = code
        self.message = message


class _Parser(argparse.ArgumentParser):
    """``ArgumentParser`` que sai com ``EXIT_USAGE`` em vez do 2 do argparse."""

    def error(self, message: str) -> None:
        """Levanta ``_Fatal(EXIT_USAGE)`` preservando o texto do argparse."""
        raise _Fatal(EXIT_USAGE, f"argumentos invalidos: {message}")


def _configure_logging(verbose: bool) -> None:
    """Aplica o formato do contrato; ``force`` permite reconfigurar."""
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format=LOG_FORMAT, force=True)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = _Parser(prog="init_db",
                     description="Inicializa /memoria e sessions.db (idempotente).")
    parser.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR,
                        help=f"diretorio de configuracao (default {DEFAULT_CONFIG_DIR})")
    parser.add_argument("--memoria-dir", default=DEFAULT_MEMORIA_DIR,
                        help=f"mount point da memoria (default {DEFAULT_MEMORIA_DIR})")
    parser.add_argument("--schema-dir", default=DEFAULT_SCHEMA_DIR,
                        help=f"sessions.sql e schemas (default {DEFAULT_SCHEMA_DIR})")
    parser.add_argument("--profile", default=DEFAULT_PROFILE,
                        help=f"perfil em <config-dir>/profiles (default {DEFAULT_PROFILE})")
    parser.add_argument("--mount", action="store_true",
                        help="monta storage.memoria_device do perfil (exige root)")
    parser.add_argument("--force", action="store_true",
                        help=f"recria {DB_NAME} mesmo se existir")
    parser.add_argument("--dry-run", action="store_true",
                        help="imprime o que faria sem tocar no filesystem")
    parser.add_argument("--verbose", action="store_true", help="habilita DEBUG")
    return parser.parse_args(argv)


def _is_root() -> bool:
    """``True`` quando o processo roda como root."""
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _is_mounted(mount_dir: Path) -> bool:
    """Confere o ponto de montagem na coluna 2 de ``/proc/mounts``."""
    try:
        content = MOUNTS_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.warning("%s ilegivel (%s); assumindo nao montado", MOUNTS_PATH, exc)
        return False
    target = os.path.realpath(str(mount_dir))
    points = (line.split()[1] for line in content.splitlines() if len(line.split()) > 1)
    return any(os.path.realpath(p.replace("\\040", " ")) == target for p in points)


def _run_cmd(args: list[str], *, check: bool,
             stdin_data: str | None = None) -> subprocess.CompletedProcess:
    """Executa ``args`` capturando saida; ``check`` converte rc!=0 em ``_Fatal``."""
    try:
        result = subprocess.run(args, input=stdin_data, capture_output=True,
                                text=True, check=False)
    except FileNotFoundError:
        raise _Fatal(EXIT_OTHER, f"comando nao encontrado: {args[0]} "
                                 f"(instale-o para continuar)") from None
    except OSError as exc:
        raise _Fatal(EXIT_OTHER, f"falha ao executar {args[0]}: {exc}") from None
    if check and result.returncode != 0:
        raise _Fatal(EXIT_OTHER, f"{' '.join(args)} falhou (rc={result.returncode}): "
                                 f"{result.stderr.strip()}")
    return result


def _read_passphrase(prompt: str) -> str:
    """Le a senha sem eco quando ha TTY, ou de stdin em modo batch."""
    if sys.stdin.isatty():
        value = getpass.getpass(prompt)
    else:
        logger.info("%s (lendo de stdin)", prompt)
        value = sys.stdin.readline()
    if not value.strip():
        raise _Fatal(EXIT_USAGE, "senha vazia; abortando")
    return value.rstrip("\r\n")


def _cryptsetup(args: list[str], passphrase: str) -> None:
    """Chama ``cryptsetup`` passando a senha por stdin (nunca por argv)."""
    _run_cmd(["cryptsetup", *args], check=True, stdin_data=passphrase + "\n")


def _luks_exists(device: Path) -> bool:
    """``cryptsetup isLuks`` retorna 0 quando o device ja tem header LUKS."""
    return _run_cmd(["cryptsetup", "isLuks", str(device)], check=False).returncode == 0


def _has_filesystem(device: Path) -> bool:
    """Detecta filesystem existente via ``blkid`` (evita mkfs destrutivo)."""
    try:
        result = subprocess.run(["blkid", "-o", "value", "-s", "TYPE", str(device)],
                                capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise _Fatal(EXIT_OTHER, "blkid nao encontrado (util-linux ausente); "
                                 "sem ele nao da para saber se o device tem dados "
                                 "e recriar o filesystem apagaria tudo") from None
    return result.returncode == 0 and bool(result.stdout.strip())


def _mkfs_and_mount(source: Path, mount_dir: Path) -> None:
    """Formata ``source`` como ext4 se estiver vazio, depois monta."""
    if _has_filesystem(source):
        logger.info("%s ja tem filesystem; pulando mkfs.ext4", source)
    else:
        logger.info("mkfs.ext4 em %s (sem filesystem detectado)", source)
        result = _run_cmd(["mkfs.ext4", "-q", "-F", str(source)], check=False)
        if result.returncode not in (0, 1):
            raise _Fatal(EXIT_OTHER, f"mkfs.ext4 falhou em {source} "
                                     f"(rc={result.returncode}): {result.stderr.strip()}")
    _run_cmd(["mount", str(source), str(mount_dir)], check=True)
    logger.info("%s montado em %s", source, mount_dir)


def _ensure_plain(device: Path, mount_dir: Path, *, dry_run: bool) -> None:
    """Monta ``device`` em ``mount_dir`` com ext4 (mkfs so se estiver vazio)."""
    if dry_run:
        logger.info("[dry-run] montaria %s em %s (ext4, mkfs so se vazio)",
                    device, mount_dir)
        return
    _mkfs_and_mount(device, mount_dir)


def _ensure_luks(device: Path, mount_dir: Path, *, dry_run: bool) -> None:
    """Prepara LUKS2 (se necessario), abre como ``memoria`` e monta o mapper."""
    mapper = Path("/dev/mapper") / LUKS_NAME
    if dry_run:
        logger.info("[dry-run] garantiria LUKS2 em %s, abriria como %s e montaria "
                    "em %s", device, mapper, mount_dir)
        return

    passphrase: str | None = None
    if _luks_exists(device):
        logger.info("%s ja tem header LUKS; pulando luksFormat", device)
    else:
        logger.info("criando LUKS2 em %s (conteudo atual sera apagado)", device)
        passphrase = _read_passphrase(f"Senha LUKS para {device}: ")
        if _read_passphrase("Repita a senha: ") != passphrase:
            raise _Fatal(EXIT_USAGE, "senhas nao conferem; abortando")
        _cryptsetup(["luksFormat", "--type", "luks2", "--cipher", "aes-xts-plain64",
                     "--key-size", "512", "--hash", "sha256", "--batch-mode",
                     "--key-file", "-", str(device)], passphrase)

    if not mapper.exists():
        if passphrase is None:
            passphrase = _read_passphrase(f"Senha de {device}: ")
        _cryptsetup(["open", "--key-file", "-", str(device), LUKS_NAME], passphrase)
        logger.info("%s aberto como %s", device, mapper)

    _mkfs_and_mount(mapper, mount_dir)


def _load_profile(config_dir: Path, profile_name: str, schema_dir: Path) -> dict:
    """Le e valida ``<config-dir>/profiles/<profile>.json``."""
    profile_path = config_dir / "profiles" / f"{profile_name}.json"
    try:
        payload = json.loads(profile_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise _Fatal(EXIT_USAGE, f"perfil ilegivel {profile_path}: {exc} "
                                 f"(use --profile com um nome de {config_dir}/profiles)")
    except json.JSONDecodeError as exc:
        raise _Fatal(EXIT_USAGE, f"perfil invalido {profile_path}: {exc}")

    schema_path = schema_dir / "profile.schema.json"
    try:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise _Fatal(EXIT_OTHER, f"schema do perfil ausente {schema_path}: {exc} "
                                 f"(confira --schema-dir)")
    except json.JSONDecodeError as exc:
        raise _Fatal(EXIT_OTHER, f"schema do perfil invalido {schema_path}: {exc}")

    errors = validate_json_schema(payload, schema)
    if errors:
        raise _Fatal(EXIT_USAGE, "perfil invalido:\n  " + "\n  ".join(errors))
    logger.info("perfil %s carregado de %s", profile_name, profile_path)
    return payload


def _ensure_mount(profile: dict, mount_dir: Path, *, dry_run: bool) -> None:
    """Monta ``storage.memoria_device`` em ``mount_dir`` conforme o perfil."""
    storage = profile.get("storage") or {}
    raw_device = storage.get("memoria_device")
    encrypt = bool(storage.get("encrypt_memoria", False))

    if not isinstance(raw_device, str) or not raw_device.startswith("/dev/"):
        raise _Fatal(EXIT_DEVICE, f"storage.memoria_device invalido: {raw_device!r} "
                                  f"(esperado caminho /dev/*)")
    device = Path(raw_device)

    if dry_run:
        logger.info("[dry-run] validaria %s como dispositivo de bloco e garantiria "
                    "%s", device, mount_dir)
    else:
        if not device.is_block_device():
            raise _Fatal(EXIT_DEVICE, f"{device} nao existe ou nao e dispositivo de "
                                      f"bloco (confira storage.memoria_device)")
        logger.info("%s e dispositivo de bloco", device)
        try:
            mount_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise _Fatal(EXIT_OTHER, f"nao foi possivel criar {mount_dir}: {exc}")

    if _is_mounted(mount_dir):
        logger.warning("%s ja esta montado, ignorando --mount", mount_dir)
        return

    if not dry_run and not _is_root():
        raise _Fatal(EXIT_NO_ROOT, f"--mount exige root para montar em {mount_dir}; "
                                   f"rode com sudo")

    if encrypt:
        logger.info("memoria cifrada (encrypt_memoria=true)")
        _ensure_luks(device, mount_dir, dry_run=dry_run)
    else:
        _ensure_plain(device, mount_dir, dry_run=dry_run)


def _corrupt_backups(db_path: Path) -> set[str]:
    """Nomes dos ``sessions.db.corrupt.*`` criados por ``rebuild_from_jsons``."""
    return {path.name for path in db_path.parent.glob(f"{DB_NAME}.corrupt.*")}


def _prepare_memory(memoria_dir: Path, schema_dir: Path, *, force: bool,
                    dry_run: bool) -> dict:
    """Cria a arvore e o DB; devolve o resultado para o sumario."""
    db_path = memoria_dir / DB_NAME

    if dry_run:
        for name in SUBDIRS:
            logger.info("[dry-run] mkdir -p %s", memoria_dir / name)
        if db_path.exists() and not force:
            logger.info("[dry-run] verificaria a integridade de %s", db_path)
        else:
            logger.info("[dry-run] aplicaria %s em %s",
                        schema_dir / "sessions.sql", db_path)
        logger.info("[dry-run] validaria FTS5 e rodaria integrity_check")
        return {"db_path": str(db_path), "db_size_bytes": 0, "integrity_ok": True,
                "fts5_available": None, "action": "dry-run"}

    try:
        memoria_dir.mkdir(parents=True, exist_ok=True)
        for name in SUBDIRS:
            (memoria_dir / name).mkdir(exist_ok=True)
        logger.info("arvore de memoria pronta em %s", memoria_dir)
    except OSError as exc:
        raise _Fatal(EXIT_OTHER, f"sem permissao para preparar {memoria_dir}: {exc}")

    existing = db_path.exists()
    forced = existing and force
    if forced:
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(str(db_path) + suffix).unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise _Fatal(EXIT_OTHER, f"nao foi possivel remover {db_path}: {exc}")
        logger.warning("--force: %s removido", db_path)
        existing = False

    backups_before = _corrupt_backups(db_path)
    store = MemoryStore(str(memoria_dir), str(schema_dir))
    try:
        store.init()
    except RuntimeError as exc:
        if "FTS5" in str(exc).upper():
            raise _Fatal(EXIT_NO_FTS5, "sqlite3 sem FTS5 - instale libsqlite3 com "
                                       f"FTS5 (detalhe: {exc})")
        raise _Fatal(EXIT_OTHER, f"falha ao inicializar {db_path}: {exc}")

    rebuilt = bool(_corrupt_backups(db_path) - backups_before)
    try:
        ok, message = store.integrity_check()
        stats = store.stats()
    finally:
        store.close()
    if not ok:
        raise _Fatal(EXIT_INTEGRITY, f"integrity_check falhou em {db_path}: {message}")

    if forced:
        action = "recriado (--force)"
    elif rebuilt:
        action = "reconstruido (o anterior foi movido para .corrupt.*)"
    elif existing:
        action = "reutilizado"
        logger.info("%s ja existe e esta integro", db_path)
    else:
        action = "criado"

    return {"db_path": str(db_path),
            "db_size_bytes": int(stats.get("db_size_bytes", 0)),
            "integrity_ok": True,
            "fts5_available": bool(stats.get("fts5_available")),
            "action": action}


def _copy_examples(config_dir: Path, *, dry_run: bool) -> tuple[list[str], list[str]]:
    """Copia ``*.example.{json,yaml}`` para o nome real, sem sobrescrever."""
    created: list[str] = []
    skipped: list[str] = []
    for pattern in EXAMPLE_PATTERNS:
        for source in sorted(config_dir.glob(pattern)):
            target = source.with_name(source.name.replace(".example", "", 1))
            if target.exists():
                logger.info("%s ja existe; preservando", target)
                skipped.append(str(target))
                continue
            if dry_run:
                logger.info("[dry-run] copiaria %s -> %s", source, target)
                created.append(str(target))
                continue
            try:
                shutil.copy2(source, target)
            except OSError as exc:
                raise _Fatal(EXIT_OTHER, f"falha ao copiar {source} -> {target}: {exc}")
            logger.info("%s -> %s", source, target)
            created.append(str(target))
    return created, skipped


def _count_devices(config_dir: Path) -> int:
    """Numero de devices em ``<config-dir>/devices.json`` (0 se ausente)."""
    path = config_dir / "devices.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("%s ilegivel (%s); devices_loaded=0", path, exc)
        return 0
    devices = payload.get("devices") if isinstance(payload, dict) else None
    return len(devices) if isinstance(devices, list) else 0


def _run(args: argparse.Namespace) -> int:
    """Fluxo principal do bootstrap."""
    started = datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z"
    config_dir = Path(args.config_dir)
    memoria_dir = Path(args.memoria_dir)
    schema_dir = Path(args.schema_dir)

    logger.info("init_db iniciado em %s (dry-run=%s, mount=%s)",
                started, args.dry_run, args.mount)

    if args.mount:
        profile = _load_profile(config_dir, args.profile, schema_dir)
        _ensure_mount(profile, memoria_dir, dry_run=args.dry_run)
    elif args.dry_run:
        logger.info("[dry-run] --mount nao setado; assumindo %s ja montado",
                    memoria_dir)

    memory = _prepare_memory(memoria_dir, schema_dir,
                            force=args.force, dry_run=args.dry_run)
    created, skipped = _copy_examples(config_dir, dry_run=args.dry_run)

    summary = {
        "memoria_dir": str(memoria_dir),
        "mounted": _is_mounted(memoria_dir),
        "db_path": memory["db_path"],
        "db_size_bytes": memory["db_size_bytes"],
        "db_action": memory["action"],
        "integrity_ok": memory["integrity_ok"],
        "fts5_available": ("nao verificado (dry-run)" if memory["fts5_available"] is None
                           else memory["fts5_available"]),
        "configs_created": created,
        "configs_skipped": skipped,
        "devices_loaded": _count_devices(config_dir),
    }
    for key, value in summary.items():
        logger.info("%s: %s", key, value)
    logger.info("init_db concluido")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; devolve o exit code do contrato."""
    _configure_logging(verbose=False)
    try:
        args = _parse_args(argv)
        if args.verbose:
            _configure_logging(verbose=True)
        return _run(args)
    except _Fatal as exc:
        logger.error("%s", exc.message)
        logger.debug("traceback", exc_info=True)
        return exc.code
    except KeyboardInterrupt:
        logger.warning("interrompido pelo usuario")
        return EXIT_OTHER
    except Exception as exc:
        if logger.isEnabledFor(logging.DEBUG):
            logger.exception("erro inesperado: %s", exc)
        else:
            logger.error("erro inesperado: %s (use --verbose para o traceback)", exc)
        return EXIT_OTHER


if __name__ == "__main__":
    sys.exit(main())
