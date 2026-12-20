#!/usr/bin/env python3
"""Servidor HTTP de reconhecimento de fala (Whisper via sherpa-onnx, CPU).

O Hub ja' fala com um modelo de papel ``stt`` em ``127.0.0.1:<porta>`` pelo
contrato::

    POST /v1/audio/transcriptions   {"audio_b64": "<WAV ou PCM s16le 16k>"}
         -> 200 {"text": "..."}

Este arquivo implementa esse contrato para o ``whisper-stt`` do
``/config/models.json`` (porta 8083). Antes dele nao existia servidor nenhum:
o Hub respondia 503 em ``input_mode=audio`` e o loop de voz local nao tinha
como transcrever o comando.

Roda em loopback e como usuario ``hub``. O modelo Whisper (ONNX) e' carregado
sob demanda e o ``/health`` responde 200 so' quando os arquivos existem e a
biblioteca Python importa. Qualquer falha vira JSON legivel, nunca traceback.

Uso::

    python3 scripts/stt_server.py --model-dir /models/whisper \
        --host 127.0.0.1 --port 8083 --language pt
"""

from __future__ import annotations

import argparse
import base64
import binascii
import io
import json
import logging
import re
import threading
import time
import urllib.parse
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

logger = logging.getLogger("stt_server")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8083
DEFAULT_MODEL_DIR = "/models/whisper"
# Idioma fixo por instalacao. Para o assistente em pt-BR, "pt". Whisper
# multilingue aceita "" (deteccao automatica), mas em audio curto de casa a
# deteccao erra mais que o idioma fixo.
DEFAULT_LANGUAGE = "pt"
DEFAULT_TASK = "transcribe"
DEFAULT_THREADS = 4
# 32 MB: um comando de 12 s a 16 kHz mono tem ~400 KB; o teto e' so' defesa.
MAX_BODY_BYTES = 32 * 1024 * 1024

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

_ENCODER_RE = re.compile(r"encoder.*\.onnx$", re.IGNORECASE)
_DECODER_RE = re.compile(r"decoder.*\.onnx$", re.IGNORECASE)


class SttError(Exception):
    """Erro de configuracao ou de transcricao com mensagem para o cliente."""


def _prefer_int8(paths: list[Path]) -> Path | None:
    """Escolhe o ``.int8.onnx`` quando existir; senao o primeiro arquivo."""
    if not paths:
        return None
    for path in paths:
        if ".int8." in path.name.lower():
            return path
    return sorted(paths)[0]


def find_model_files(model_dir: Path) -> dict[str, Path]:
    """Descobre encoder, decoder e tokens de um pacote Whisper do sherpa.

    O pacote oficial (``sherpa-onnx-whisper-base``) traz
    ``base-encoder.onnx``, ``base-encoder.int8.onnx``, ``base-decoder*.onnx``
    e ``base-tokens.txt``. Preferimos o ``int8`` (menor e mais rapido na CPU);
    quem quiser o fp32 apaga os ``.int8.onnx`` da pasta.
    """
    directory = Path(model_dir)
    try:
        entries = list(directory.iterdir())
    except OSError as exc:
        raise SttError(f"{directory}: nao foi possivel ler ({exc})") from None

    encoders = [p for p in entries if p.is_file() and _ENCODER_RE.search(p.name)]
    decoders = [p for p in entries if p.is_file() and _DECODER_RE.search(p.name)]
    tokens = sorted(p for p in entries
                    if p.is_file() and p.name.lower().endswith("tokens.txt"))

    encoder = _prefer_int8(encoders)
    decoder = _prefer_int8(decoders)
    if encoder is None:
        raise SttError(f"{directory}: encoder*.onnx nao encontrado")
    if decoder is None:
        raise SttError(f"{directory}: decoder*.onnx nao encontrado")
    if not tokens:
        raise SttError(f"{directory}: *tokens.txt nao encontrado")
    return {"encoder": encoder, "decoder": decoder, "tokens": tokens[0]}


def decode_audio(audio_b64: str) -> tuple[object, int]:
    """Decodifica ``audio_b64`` em ``(amostras float32, sample_rate)``.

    Aceita WAV (``RIFF``) ou PCM s16le mono 16 kHz cru -- o contrato do Hub diz
    que a entrada e' WAV/PCM, e um cliente ESP32 pode mandar so' o PCM.
    """
    import numpy as np

    if not isinstance(audio_b64, str) or not audio_b64.strip():
        raise SttError("'audio_b64' vazio")
    raw_b64 = audio_b64.strip()
    if raw_b64.startswith("data:") and "," in raw_b64:
        raw_b64 = raw_b64.split(",", 1)[1]
    try:
        data = base64.b64decode(raw_b64, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise SttError(f"base64 invalido ({exc})") from None
    if not data:
        raise SttError("audio vazio")

    if data[:4] == b"RIFF":
        try:
            with wave.open(io.BytesIO(data), "rb") as handle:
                channels = handle.getnchannels()
                width = handle.getsampwidth()
                rate = handle.getframerate()
                frames = handle.readframes(handle.getnframes())
        except (wave.Error, EOFError) as exc:
            raise SttError(f"WAV invalido ({exc})") from None
        if width != 2:
            raise SttError(f"WAV precisa ser PCM 16 bits (recebido {width * 8})")
        samples = np.frombuffer(frames, dtype="<i2").astype("float32") / 32768.0
        if channels > 1:
            usable = (len(samples) // channels) * channels
            samples = samples[:usable].reshape(-1, channels).mean(axis=1)
        samples = samples.astype("float32")
        return samples, int(rate)

    # PCM cru s16le mono 16 kHz.
    if len(data) % 2:
        data = data[:-1]
    samples = np.frombuffer(data, dtype="<i2").astype("float32") / 32768.0
    return samples, 16000


class Engine:
    """Carrega o ``sherpa_onnx.OfflineRecognizer`` do Whisper sob demanda."""

    def __init__(self, model_dir: Path, language: str = DEFAULT_LANGUAGE,
                 task: str = DEFAULT_TASK, threads: int = DEFAULT_THREADS) -> None:
        self._model_dir = Path(model_dir)
        self.language = language
        self.task = task
        self.threads = max(int(threads), 1)
        self._recognizer = None
        self._load_error: str | None = None
        self._files: dict[str, Path] | None = None
        # O recognizer do sherpa nao e' documentado como thread-safe; o Hub
        # atende um pedido por vez mas o servidor HTTP e' concorrente.
        self._lock = threading.Lock()
        self._loaded_at = 0.0

    @property
    def model_dir(self) -> Path:
        """Diretorio do modelo Whisper."""
        return self._model_dir

    def available(self) -> tuple[bool, str]:
        """``(True, "")`` quando os arquivos existem e ``sherpa_onnx`` importa."""
        try:
            files = find_model_files(self._model_dir)
        except SttError as exc:
            return False, str(exc)
        self._files = files
        try:
            import sherpa_onnx  # noqa: F401
        except ImportError as exc:
            return False, ("a biblioteca python 'sherpa-onnx' nao esta' "
                           f"instalada ({exc})")
        try:
            import numpy  # noqa: F401
        except ImportError as exc:
            return False, f"numpy ausente ({exc})"
        return True, ""

    def load(self):
        """Cria o recognizer na primeira chamada (idempotente)."""
        if self._recognizer is not None:
            return self._recognizer
        if self._load_error is not None:
            raise SttError(self._load_error)

        ok, reason = self.available()
        if not ok:
            self._load_error = reason
            raise SttError(reason)
        assert self._files is not None

        started = time.monotonic()
        try:
            import sherpa_onnx
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_whisper(
                encoder=str(self._files["encoder"]),
                decoder=str(self._files["decoder"]),
                tokens=str(self._files["tokens"]),
                num_threads=self.threads,
                language=self.language,
                task=self.task,
                provider="cpu",
            )
        except Exception as exc:  # noqa: BLE001 - erro do onnxruntime/sherpa
            self._load_error = f"nao consegui carregar o Whisper: {exc}"
            logger.exception("falha ao carregar o modelo")
            raise SttError(self._load_error) from None
        self._loaded_at = time.time()
        logger.info("Whisper carregado em %.1f s (%s, idioma %r)",
                    time.monotonic() - started, self._model_dir,
                    self.language or "auto")
        return self._recognizer

    def transcribe(self, audio_b64: str) -> str:
        """Transcreve o audio base64 e devolve o texto reconhecido."""
        samples, rate = decode_audio(audio_b64)
        if len(samples) == 0:
            return ""
        recognizer = self.load()
        with self._lock:
            try:
                stream = recognizer.create_stream()
                stream.accept_waveform(rate, samples)
                recognizer.decode_stream(stream)
                text = str(stream.result.text)
            except Exception as exc:  # noqa: BLE001 - erro do onnxruntime/sherpa
                raise SttError(f"falha na transcricao: {exc}") from None
        return text.strip()


class SttHandler(BaseHTTPRequestHandler):
    """Handler HTTP com ``/health`` e ``/v1/audio/transcriptions``."""

    engine: Engine
    server_version = "JamesSTT/1.0"
    sys_version = ""

    def log_message(self, fmt: str, *args: object) -> None:
        """Manda o log de acesso para o logger (nao para o stderr cru)."""
        logger.debug("%s", fmt % args)

    def _send(self, code: int, payload: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_json(self, code: int, data: dict) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802 - nome exigido pelo BaseHTTPRequestHandler
        """``/health``."""
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        try:
            if path in ("/health", "/healthz", "/"):
                ok, reason = self.engine.available()
                body = {"ok": ok, "engine": "sherpa-onnx-whisper",
                        "model_dir": str(self.engine.model_dir),
                        "language": self.engine.language,
                        "detail": reason}
                self._send_json(200 if ok else 503, body)
                return
            self._send_json(404, {"error": "rota inexistente", "detail": path})
        except Exception:  # noqa: BLE001
            logger.exception("erro em GET %s", path)
            self._send_json(500, {"ok": False, "error": "erro interno"})

    def do_POST(self) -> None:  # noqa: N802 - nome exigido pelo BaseHTTPRequestHandler
        """``/v1/audio/transcriptions``."""
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        if path != "/v1/audio/transcriptions":
            self._send_json(404, {"error": "rota inexistente", "detail": path})
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length <= 0:
            self._send_json(400, {"error": "corpo vazio"})
            return
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            self._send_json(413, {"error": "corpo grande demais"})
            return

        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "JSON invalido"})
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"error": "corpo deve ser um objeto"})
            return

        audio_b64 = payload.get("audio_b64")
        if not isinstance(audio_b64, str) or not audio_b64.strip():
            self._send_json(400, {"error": "'audio_b64' obrigatorio"})
            return

        started = time.monotonic()
        try:
            text = self.engine.transcribe(audio_b64)
        except SttError as exc:
            message = str(exc)
            code = 400 if ("vazio" in message or "invalido" in message
                           or "obrigatorio" in message) else 503
            logger.warning("transcricao falhou: %s", message)
            self._send_json(code, {"ok": False, "error": message})
            return
        except Exception:  # noqa: BLE001
            logger.exception("erro inesperado na transcricao")
            self._send_json(500, {"ok": False, "error": "erro interno"})
            return

        logger.info("transcrito %d bytes base64 -> %d caracteres em %.2f s",
                    len(audio_b64), len(text), time.monotonic() - started)
        self._send_json(200, {"text": text})


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = argparse.ArgumentParser(
        prog="stt_server",
        description="Servidor STT (Whisper via sherpa-onnx, CPU).")
    parser.add_argument("--model-dir", default=DEFAULT_MODEL_DIR,
                        help=f"pasta com encoder/decoder/tokens "
                             f"(default {DEFAULT_MODEL_DIR})")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--language", default=DEFAULT_LANGUAGE,
                        help="idioma do Whisper (ex.: pt, en; vazio = auto)")
    parser.add_argument("--task", default=DEFAULT_TASK,
                        help="transcribe (padrao) ou translate")
    parser.add_argument("--threads", type=int, default=DEFAULT_THREADS)
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; 0 no shutdown limpo, 2 quando nao sobe."""
    args = _parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format=LOG_FORMAT, force=True)

    engine = Engine(Path(args.model_dir), language=args.language,
                    task=args.task, threads=args.threads)
    ok, reason = engine.available()
    if not ok:
        # Igual ao kokoro_server: sobe e responde 503 no /health em vez de
        # entrar em loop de restart enquanto o operador instala o modelo.
        logger.error("motor indisponivel: %s", reason)
        logger.error("o servico vai subir, mas /health responde 503 ate' "
                     "isso ser resolvido")

    SttHandler.engine = engine
    try:
        server = ThreadingHTTPServer((args.host, args.port), SttHandler)
    except OSError as exc:
        logger.error("nao consegui abrir %s:%d (%s)", args.host, args.port, exc)
        return 2
    server.daemon_threads = True

    logger.info("STT (sherpa-onnx Whisper) em http://%s:%d | modelo %s | idioma %s",
                args.host, args.port, args.model_dir, args.language or "auto")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        logger.info("interrompido pelo teclado")
    finally:
        server.server_close()
        logger.info("servidor encerrado")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
