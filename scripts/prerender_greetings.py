"""Pre-renderiza as saudacoes e o chime em WAV via Kokoro (GDS secao 11 e 14).

Roda no boot, depois do ``kokoro.service``. Idempotente: o manifest guarda o
hash de ``texto|voz|velocidade`` de cada id, entao so o que mudou volta ao
Kokoro. O WAV definitivo vive em ``--persistent-dir``; a copia em ``--tmpfs-dir``
e a que o Hub toca em runtime. Kokoro fora do ar nao derruba o boot: o cache
existente continua valido e o script sai 0 com WARNING.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import logging
import math
import os
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from hub.greetings import _parse_yaml_minimal

logger = logging.getLogger("scripts.prerender_greetings")

DEFAULT_CONFIG = "doc/config/greetings.yaml"
DEFAULT_PERSISTENT_DIR = "/var/cache/greetings"
DEFAULT_TMPFS_DIR = "/tmp/greetings"
DEFAULT_KOKORO_URL = "http://127.0.0.1:8880/v1/synthesize"
DEFAULT_VOICE = "pt-br-female-1"
DEFAULT_SPEED = 1.0
DEFAULT_CHIME_FILE = "/var/cache/chime/confirm.wav"
MANIFEST_NAME = "_manifest.json"
MANIFEST_VERSION = 1
HEALTH_TIMEOUT_S = 3
WAV_MAGIC = b"RIFF"

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_CONFIG = 2
# Exit 3 serve para dois casos do contrato: persistent_dir nao gravavel e
# --verify com cache miss. As mensagens distinguem qual foi.
EXIT_BLOCKED = 3
EXIT_FATAL = 4

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class _Fatal(Exception):
    """Aborta com um exit code do contrato."""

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


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = _Parser(prog="prerender_greetings",
                     description="Pre-renderiza saudacoes em WAV via Kokoro.")
    parser.add_argument("--config", default=DEFAULT_CONFIG,
                        help=f"greetings.yaml (default {DEFAULT_CONFIG})")
    parser.add_argument("--persistent-dir", default=DEFAULT_PERSISTENT_DIR,
                        help=f"cache definitivo (default {DEFAULT_PERSISTENT_DIR})")
    parser.add_argument("--tmpfs-dir", default=DEFAULT_TMPFS_DIR,
                        help=f"cache volatil (default {DEFAULT_TMPFS_DIR})")
    parser.add_argument("--kokoro-url", default=DEFAULT_KOKORO_URL,
                        help=f"endpoint de sintese (default {DEFAULT_KOKORO_URL})")
    parser.add_argument("--timeout", type=int, default=30, help="segundos por requisicao")
    parser.add_argument("--force", action="store_true",
                        help="re-sintetiza tudo, ignorando o manifest")
    parser.add_argument("--verify", action="store_true",
                        help="so compara cache com manifest; nao sintetiza nem copia")
    parser.add_argument("--dry-run", action="store_true", help="imprime sem tocar em nada")
    parser.add_argument("--skip-kokoro-check", action="store_true",
                        help="nao consulta /health antes")
    parser.add_argument("--verbose", action="store_true", help="habilita DEBUG")
    return parser.parse_args(argv)


# ------------------------------- config -----------------------------------


def _load_config(path: Path) -> dict:
    """Le e valida ``greetings.yaml`` (``ValueError`` se invalido)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"{path}: nao foi possivel ler ({exc})") from None
    try:
        config = _parse_yaml_minimal(text)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from None
    if not isinstance(config.get("categories"), dict):
        raise ValueError(f"{path}: campo 'categories' ausente ou invalido")
    return config


def _collect_ids(config: dict) -> list[tuple[str, str]]:
    """Lista ``(id, texto)`` de todas as categorias, na ordem do arquivo.

    Ids repetidos entre categorias sao aceitos: o ultimo vence, com WARNING.
    """
    pairs: dict[str, str] = {}
    origin: dict[str, str] = {}
    for category, body in (config.get("categories") or {}).items():
        items = body.get("items") if isinstance(body, dict) else None
        if not isinstance(items, list):
            logger.warning("categoria %s sem 'items'; ignorando", category)
            continue
        for item in items:
            greeting_id = item.get("id") if isinstance(item, dict) else None
            text = item.get("text") if isinstance(item, dict) else None
            if not isinstance(greeting_id, str) or not greeting_id:
                logger.warning("categoria %s tem item sem id; ignorando", category)
                continue
            if not isinstance(text, str) or not text.strip():
                logger.warning("saudacao %s sem texto; ignorando", greeting_id)
                continue
            if greeting_id in pairs:
                logger.warning("id %s repetido (categoria %s e %s); usando o ultimo",
                               greeting_id, origin[greeting_id], category)
                pairs.pop(greeting_id)
            pairs[greeting_id] = text
            origin[greeting_id] = category
    return list(pairs.items())


def _voice_and_speed(config: dict) -> tuple[str, float]:
    """Extrai ``cache.voice`` e ``cache.speed`` com os defaults do contrato."""
    cache = config.get("cache") if isinstance(config.get("cache"), dict) else {}
    voice = cache.get("voice")
    speed = cache.get("speed")
    if not isinstance(voice, str) or not voice:
        voice = DEFAULT_VOICE
    if isinstance(speed, bool) or not isinstance(speed, (int, float)):
        speed = DEFAULT_SPEED
    return voice, float(speed)


def _content_hash(text: str, voice: str, speed: float) -> str:
    """Hash curto de ``texto|voz|velocidade``; muda quando qualquer um muda."""
    raw = f"{text}|{voice}|{speed}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


# ------------------------------- manifest ---------------------------------


def _load_manifest(path: Path, voice: str, speed: float) -> dict:
    """Le o manifest; corrompido ou ausente vira manifest vazio com WARNING."""
    fresh = {"version": MANIFEST_VERSION, "voice": voice, "speed": speed, "entries": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return fresh
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("%s ilegivel (%s); recomecando do zero", path, exc)
        return fresh

    entries = payload.get("entries") if isinstance(payload, dict) else None
    if not isinstance(entries, dict):
        logger.warning("%s sem 'entries' valido; recomecando do zero", path)
        return fresh
    if payload.get("voice") not in (None, voice) or payload.get("speed") not in (None, speed):
        logger.info("manifest gerado para voz/velocidade diferentes; tudo sera "
                    "re-sintetizado")
    fresh["entries"] = entries
    return fresh


def _write_atomic(path: Path, data: bytes) -> None:
    """Grava ``data`` via ``.tmp`` + ``os.replace`` (sem escrever parcial)."""
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_bytes(data)
        os.replace(tmp_path, path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise


# -------------------------------- kokoro ----------------------------------


def _check_kokoro_health(url: str, timeout: int = HEALTH_TIMEOUT_S) -> bool:
    """``GET {scheme}://{netloc}/health``; ``True`` em 2xx."""
    parts = urllib.parse.urlsplit(url)
    health_url = f"{parts.scheme}://{parts.netloc}/health"
    try:
        with urllib.request.urlopen(health_url, timeout=timeout) as response:
            return 200 <= int(response.status) < 300
    except (urllib.error.URLError, OSError, ValueError) as exc:
        logger.debug("health em %s falhou: %s", health_url, exc)
        return False


def _call_kokoro(url: str, text: str, voice: str, speed: float,
                 timeout: int = 30) -> bytes:
    """Sintetiza ``text`` e devolve o WAV em bytes.

    Levanta ``ValueError`` quando a resposta nao e um WAV utilizavel e deixa
    ``URLError``/``HTTPError``/``TimeoutError`` subirem para o caller contar.
    """
    payload = json.dumps({"text": text, "voice": voice, "speed": speed}).encode("utf-8")
    request = urllib.request.Request(url, data=payload, method="POST",
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        content_type = response.headers.get("Content-Type", "")
        body = response.read()

    media_type = content_type.split(";")[0].strip().lower()
    if not media_type:
        logger.debug("Kokoro sem Content-Type; aceitando WAV por magic bytes")
    elif media_type not in ("audio/wav", "audio/x-wav", "audio/wave"):
        raise ValueError(f"Content-Type inesperado: {content_type!r}")
    if not body:
        raise ValueError("corpo vazio")
    if not body.startswith(WAV_MAGIC):
        raise ValueError(f"corpo nao e WAV (inicio={body[:4]!r}, {len(body)} bytes)")
    return body


# ---------------------------------- cache ---------------------------------


def _sync_tmpfs(persistent_dir: Path, tmpfs_dir: Path, *, dry_run: bool) -> int:
    """Copia os WAVs para ``tmpfs_dir`` quando estao ausentes ou defasados."""
    if persistent_dir.resolve() == tmpfs_dir.resolve():
        logger.info("tmpfs_dir == persistent_dir; nada a copiar")
        return 0

    copied = 0
    for source in sorted(persistent_dir.glob("*.wav")):
        target = tmpfs_dir / source.name
        try:
            if target.exists() and target.stat().st_mtime >= source.stat().st_mtime:
                logger.debug("%s ja atualizado em tmpfs", source.name)
                continue
        except OSError as exc:
            logger.warning("nao foi possivel comparar %s: %s", target, exc)
            continue
        if dry_run:
            logger.info("[dry-run] copiaria %s -> %s", source, target)
            copied += 1
            continue
        try:
            shutil.copy2(source, target)
        except OSError as exc:
            logger.warning("falha ao copiar %s: %s", source, exc)
            continue
        logger.debug("%s copiado para tmpfs", source.name)
        copied += 1
    return copied


def _beep_wav(duration_ms: int = 100, frequency_hz: float = 880.0,
              sample_rate: int = 24000, volume: float = 0.25) -> bytes:
    """Gera um bipe curto em WAV PCM 16 bits mono.

    O config descreve o chime como 100 ms e "sintetizado de um som, nao de
    texto", mas o codigo so' sabia sintetizar texto -- entao o chime nunca
    existia e o aviso antes de ouvir ficava mudo. Um tom puro resolve isso sem
    depender do Kokoro (e sem `numpy`).

    O envelope de 10% no inicio e no fim evita o "clique" seco de cortar uma
    senoide no meio.
    """
    frames = max(int(sample_rate * duration_ms / 1000), 1)
    fade = max(frames // 10, 1)
    amplitude = int(32767 * max(min(volume, 1.0), 0.0))
    data = bytearray()
    for index in range(frames):
        envelope = 1.0
        if index < fade:
            envelope = index / fade
        elif index > frames - fade:
            envelope = (frames - index) / fade
        value = int(amplitude * envelope * math.sin(
            2.0 * math.pi * frequency_hz * index / sample_rate))
        data += int(value).to_bytes(2, "little", signed=True)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(bytes(data))
    return buffer.getvalue()


def _ensure_chime(config: dict, *, url: str, voice: str, speed: float, timeout: int,
                  mode: str, allow_synthesis: bool) -> str:
    """Confere (e talvez sintetize) o chime.

    ``mode`` e ``normal``, ``verify`` ou ``dry-run``. Devolve ``ok``,
    ``synthesized``, ``would-synthesize``, ``missing`` ou ``disabled``. Chime
    ausente nunca e erro: o GDS manda avisar e seguir.
    """
    chime = config.get("chime") if isinstance(config.get("chime"), dict) else {}
    if not chime.get("enabled", True):
        logger.info("chime desabilitado no config; pulando")
        return "disabled"

    raw_path = chime.get("file")
    chime_path = Path(raw_path if isinstance(raw_path, str) and raw_path
                      else DEFAULT_CHIME_FILE)
    if chime_path.is_file():
        logger.info("chime presente em %s", chime_path)
        return "ok"

    text = chime.get("text")
    if not isinstance(text, str) or not text.strip():
        # Sem texto: bipe. Ver a docstring de _beep_wav.
        if mode == "dry-run":
            logger.info("[dry-run] geraria o bipe do chime em %s", chime_path)
            return "would-synthesize"
        if not allow_synthesis:
            logger.warning("chime ausente em %s; geracao desabilitada", chime_path)
            return "missing"
        try:
            duration = int(chime.get("duration_ms") or 100)
            _write_atomic(chime_path, _beep_wav(duration_ms=duration))
        except OSError as exc:
            logger.warning("nao consegui gravar o chime em %s: %s", chime_path, exc)
            return "missing"
        logger.info("bipe do chime gerado em %s (%d ms)", chime_path, duration)
        return "synthesized"
    if mode == "dry-run":
        logger.info("[dry-run] sintetizaria o chime em %s", chime_path)
        return "would-synthesize"
    if not allow_synthesis:
        logger.warning("chime ausente em %s; %s", chime_path,
                       "sintese desabilitada" if mode == "verify"
                       else "Kokoro indisponivel")
        return "missing"

    try:
        _write_atomic(chime_path, _call_kokoro(url, text, voice, speed, timeout=timeout))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        logger.warning("falha ao sintetizar o chime em %s: %s", chime_path, exc)
        return "missing"
    logger.info("chime sintetizado em %s", chime_path)
    return "synthesized"


def _prepare_dirs(persistent_dir: Path, tmpfs_dir: Path, *, dry_run: bool) -> None:
    """Cria os dois caches; diretorio nao gravavel e exit 3."""
    for path in (persistent_dir, tmpfs_dir):
        if dry_run:
            logger.info("[dry-run] mkdir -p %s", path)
            continue
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise _Fatal(EXIT_BLOCKED, f"{path} nao gravavel ({exc}); o cache de "
                                       f"saudacoes precisa de escrita")


def _emit(summary: dict) -> None:
    """Imprime o sumario no stdout, no formato do contrato."""
    print("prerender_greetings:")
    for key, value in summary.items():
        print(f"  {key}: {value}")


def _process(pairs: list[tuple[str, str]], manifest: dict, *,
             persistent_dir: Path, url: str, voice: str, speed: float,
             timeout: int, force: bool, dry_run: bool, online: bool,
             verify_only: bool = False) -> tuple[dict, list[str]]:
    """Sintetiza o que faltou (ou so confere, em ``verify_only``).

    Devolve ``(contagens, misses)``; ``misses`` so e preenchido em modo verify.
    """
    counts = {"total": len(pairs), "cache_hit": 0, "synthesized": 0, "failed": 0}
    misses: list[str] = []
    entries = manifest["entries"]

    for greeting_id, text in pairs:
        digest = _content_hash(text, voice, speed)
        wav_path = persistent_dir / f"{greeting_id}.wav"
        entry = entries.get(greeting_id)
        cached = (isinstance(entry, dict) and entry.get("hash") == digest
                  and wav_path.is_file())

        if verify_only:
            if cached:
                counts["cache_hit"] += 1
                continue
            reason = "hash divergente ou ausente" if not isinstance(entry, dict) else (
                "hash divergente" if entry.get("hash") != digest
                else f"WAV ausente em {persistent_dir}")
            logger.error("cache miss: %s (%s)", greeting_id, reason)
            misses.append(greeting_id)
            continue

        if cached and not force:
            counts["cache_hit"] += 1
            logger.debug("%s em cache (hash %s)", greeting_id, digest)
            continue

        if dry_run:
            print(f"would synthesize: {greeting_id}")
            continue
        if not online:
            logger.warning("%s sem cache e Kokoro indisponivel; mantendo como esta",
                           greeting_id)
            counts["failed"] += 1
            continue

        try:
            wav = _call_kokoro(url, text, voice, speed, timeout=timeout)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            logger.warning("falha ao sintetizar %s: %s", greeting_id, exc)
            counts["failed"] += 1
            continue
        try:
            _write_atomic(wav_path, wav)
        except OSError as exc:
            logger.warning("falha ao gravar %s: %s", wav_path, exc)
            counts["failed"] += 1
            continue

        entries[greeting_id] = {"hash": digest, "size": len(wav),
                                "synth_ts": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                          time.gmtime())}
        counts["synthesized"] += 1
        logger.info("sintetizada %s (%d bytes)", greeting_id, len(wav))

    return counts, misses


def _run(args: argparse.Namespace) -> int:
    """Fluxo principal do pre-render."""
    started = time.monotonic()
    persistent_dir = Path(args.persistent_dir)
    tmpfs_dir = Path(args.tmpfs_dir)

    try:
        config = _load_config(Path(args.config))
    except ValueError as exc:
        raise _Fatal(EXIT_CONFIG, str(exc))
    voice, speed = _voice_and_speed(config)
    pairs = _collect_ids(config)
    logger.info("%d saudacoes em %s (voz=%s, velocidade=%s)",
                len(pairs), args.config, voice, speed)

    _prepare_dirs(persistent_dir, tmpfs_dir, dry_run=args.dry_run)
    manifest = _load_manifest(persistent_dir / MANIFEST_NAME, voice, speed)
    base = {"persistent_dir": str(persistent_dir), "tmpfs_dir": str(tmpfs_dir)}
    chime_kwargs = {"url": args.kokoro_url, "voice": voice, "speed": speed,
                    "timeout": args.timeout}

    if args.verify:
        _, misses = _process(pairs, manifest, persistent_dir=persistent_dir, url="",
                             voice=voice, speed=speed, timeout=args.timeout,
                             force=False, dry_run=False, online=False, verify_only=True)
        chime_status = _ensure_chime(config, mode="verify", allow_synthesis=False,
                                     **chime_kwargs)
        _emit({"total": len(pairs), "cache_hit": len(pairs) - len(misses),
               "synthesized": 0, "failed": 0, "misses": len(misses),
               "chime": chime_status, **base,
               "total_time_s": round(time.monotonic() - started, 3)})
        if misses:
            logger.error("--verify: %d cache miss(es): %s", len(misses),
                         ", ".join(misses))
            return EXIT_BLOCKED
        logger.info("--verify: cache integro (%d entradas)", len(pairs))
        return EXIT_OK

    online = True
    if not args.skip_kokoro_check and not args.dry_run:
        online = _check_kokoro_health(args.kokoro_url)
        if not online:
            logger.warning("Kokoro indisponivel em %s; pulando sintese e usando o "
                           "que ja esta em %s", args.kokoro_url, persistent_dir)

    counts, _ = _process(pairs, manifest, persistent_dir=persistent_dir,
                         url=args.kokoro_url, voice=voice, speed=speed,
                         timeout=args.timeout, force=args.force,
                         dry_run=args.dry_run, online=online)

    if not args.dry_run:
        body = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True)
        try:
            _write_atomic(persistent_dir / MANIFEST_NAME, (body + "\n").encode("utf-8"))
        except OSError as exc:
            raise _Fatal(EXIT_BLOCKED, f"nao foi possivel gravar o manifest: {exc}")

    copied = _sync_tmpfs(persistent_dir, tmpfs_dir, dry_run=args.dry_run)
    chime_status = _ensure_chime(config, mode="dry-run" if args.dry_run else "normal",
                                 allow_synthesis=online, **chime_kwargs)

    _emit({"total": counts["total"], "cache_hit": counts["cache_hit"],
           "synthesized": counts["synthesized"], "failed": counts["failed"],
           "copied_to_tmpfs": copied, "chime": chime_status, **base,
           "total_time_s": round(time.monotonic() - started, 3)})
    if counts["failed"]:
        logger.warning("%d saudacao(oes) nao sintetizadas; o Hub segue com o cache",
                       counts["failed"])
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; devolve o exit code do contrato."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, force=True)
    try:
        args = _parse_args(argv)
        if args.verbose:
            logging.getLogger().setLevel(logging.DEBUG)
        return _run(args)
    except _Fatal as exc:
        logger.error("%s", exc.message)
        logger.debug("traceback", exc_info=True)
        return exc.code
    except KeyboardInterrupt:
        logger.warning("interrompido pelo usuario")
        return EXIT_FATAL
    except Exception as exc:
        if logger.isEnabledFor(logging.DEBUG):
            logger.exception("erro inesperado: %s", exc)
        else:
            logger.error("erro inesperado: %s (use --verbose para o traceback)", exc)
        return EXIT_FATAL


if __name__ == "__main__":
    sys.exit(main())
