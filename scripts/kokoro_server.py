#!/usr/bin/env python3
"""Servidor HTTP do Kokoro-82M (TTS) na CPU.

Substitui o binario externo `/usr/local/bin/kokoro-server` que a unit esperava e
que nao existe como pacote oficial: o projeto de referencia
(`thewh1teagle/kokoro-onnx`) distribui os modelos ONNX e uma biblioteca Python,
nao um executavel. Este arquivo e' o executavel.

Contrato com o resto do projeto (o mesmo que `scripts/prerender_greetings.py`
usa):

    GET  /health                  -> 200 {"ok": true, ...}
    GET  /v1/voices               -> 200 {"voices": ["pf_dora", ...]}
    POST /v1/synthesize           -> 200 WAV (audio/wav)
         {"text": "...", "voice": "pf_dora", "speed": 1.0}

Roda em loopback (`127.0.0.1:8880`) e como usuario `hub`: nada fora da maquina
fala com ele, e o Hub e' a unica porta de entrada.

Dependencias: `kokoro-onnx` (que traz onnxruntime, numpy, phonemizer e
espeakng-loader). Sem ela o servidor nao sobe e diz exatamente o que instalar --
`install_component.py` cuida disso.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import sys
import threading
import time
import urllib.parse
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

logger = logging.getLogger("kokoro_server")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8880
DEFAULT_MODEL = "/models/kokoro/kokoro-v1.0.onnx"
DEFAULT_VOICES = "/models/kokoro/voices-v1.0.bin"
DEFAULT_VOICE = "pf_dora"
DEFAULT_LANG = "pt-br"
DEFAULT_SPEED = 1.0
MAX_TEXT_CHARS = 600
MAX_BODY_BYTES = 8 * 1024
SAMPLE_WIDTH = 2

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class SynthesisError(Exception):
    """Erro de sintese com mensagem pronta para o cliente."""


class Engine:
    """Envolve o ``kokoro_onnx.Kokoro`` com carregamento tardio e exclusao mutua.

    O carregamento e' tardio de proposito: o ``/health`` deve responder assim que
    o processo sobe, e assim o servico fica "de pe'" mesmo antes da primeira
    sintese. Um erro de modelo aparece na primeira chamada, com a mensagem do
    proprio import (que diz qual arquivo falta).
    """

    def __init__(self, model: Path, voices: Path, voice: str = DEFAULT_VOICE,
                 lang: str = DEFAULT_LANG) -> None:
        """Guarda os caminhos e os padroes; nada e' lido ainda."""
        self._model = model
        self._voices = voices
        self.voice = voice
        self.lang = lang
        self._kokoro = None
        self._load_error: str | None = None
        # onnxruntime nao garante paralelismo seguro na mesma sessao entre
        # requisicoes; serializar aqui e' mais simples do que arriscar.
        self._lock = threading.Lock()
        self._loaded_at = 0.0

    @property
    def model_path(self) -> Path:
        """Caminho do modelo ONNX."""
        return self._model

    @property
    def voices_path(self) -> Path:
        """Caminho do arquivo de vozes."""
        return self._voices

    def available(self) -> tuple[bool, str]:
        """``(True, "")`` quando tudo que o carregamento precisa existe."""
        for path in (self._model, self._voices):
            if not path.is_file():
                return False, f"{path}: arquivo nao encontrado"
        try:
            import kokoro_onnx  # noqa: F401
        except ImportError as exc:
            return False, (f"a biblioteca python 'kokoro-onnx' nao esta' "
                           f"instalada ({exc})")
        return True, ""

    def load(self):
        """Carrega o modelo (idempotente). Levanta ``SynthesisError``."""
        if self._kokoro is not None:
            return self._kokoro
        if self._load_error is not None:
            raise SynthesisError(self._load_error)

        ok, reason = self.available()
        if not ok:
            self._load_error = reason
            raise SynthesisError(reason)

        started = time.monotonic()
        try:
            from kokoro_onnx import Kokoro
            self._kokoro = Kokoro(str(self._model), str(self._voices))
        except Exception as exc:
            self._load_error = f"nao consegui carregar o modelo: {exc}"
            logger.exception("falha ao carregar o modelo")
            raise SynthesisError(self._load_error) from None
        self._loaded_at = time.time()
        logger.info("modelo carregado em %.1f s", time.monotonic() - started)
        return self._kokoro

    def voices(self) -> list[str]:
        """Vozes disponiveis no arquivo de vozes."""
        return sorted(str(name) for name in self.load().get_voices())

    def synthesize(self, text: str, voice: str, speed: float) -> tuple[bytes, int]:
        """Sintetiza ``text`` e devolve ``(wav_bytes, sample_rate)``."""
        engine = self.load()
        with self._lock:
            try:
                samples, sample_rate = engine.create(text, voice=voice,
                                                     speed=speed, lang=self.lang)
            except Exception as exc:
                raise SynthesisError(f"falha na sintese: {exc}") from None
        return _to_wav(samples, sample_rate), int(sample_rate)


def _to_wav(samples, sample_rate: int) -> bytes:
    """Converte as amostras float (-1..1) em WAV PCM 16 bits mono."""
    try:
        import numpy as np
    except ImportError:
        raise SynthesisError("numpy ausente (vem com kokoro-onnx)") from None

    clipped = np.clip(np.asarray(samples, dtype="float32"), -1.0, 1.0)
    pcm = (clipped * 32767.0).astype("<i2").tobytes()
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(SAMPLE_WIDTH)
        handle.setframerate(int(sample_rate))
        handle.writeframes(pcm)
    return buffer.getvalue()


class KokoroHandler(BaseHTTPRequestHandler):
    """Handler HTTP com as tres rotas do contrato."""

    engine: Engine
    server_version = "JamesKokoro/1.0"
    sys_version = ""

    def log_message(self, fmt: str, *args: object) -> None:
        """Manda o log de acesso para o logger (nao para o stderr cru)."""
        logger.debug("%s", fmt % args)

    def _send(self, code: int, payload: bytes, content_type: str) -> None:
        """Responde com corpo binario."""
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_json(self, code: int, data: dict) -> None:
        """Responde JSON."""
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802 - nome exigido pelo BaseHTTPRequestHandler
        """``/health`` e ``/v1/voices``."""
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        try:
            if path in ("/health", "/healthz", "/"):
                ok, reason = self.engine.available()
                self._send_json(200 if ok else 503,
                                {"ok": ok, "engine": "kokoro-onnx",
                                 "model": str(self.engine.model_path),
                                 "voices": str(self.engine.voices_path),
                                 "detail": reason})
                return
            if path == "/v1/voices":
                self._send_json(200, {"voices": self.engine.voices()})
                return
            self._send_json(404, {"error": "rota inexistente", "detail": path})
        except SynthesisError as exc:
            self._send_json(503, {"ok": False, "error": str(exc)})
        except Exception:
            logger.exception("erro em GET %s", path)
            self._send_json(500, {"ok": False, "error": "erro interno"})

    def do_POST(self) -> None:  # noqa: N802 - nome exigido pelo BaseHTTPRequestHandler
        """``/v1/synthesize``."""
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        if path != "/v1/synthesize":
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

        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            self._send_json(400, {"error": "'text' obrigatorio"})
            return
        text = text.strip()
        if len(text) > MAX_TEXT_CHARS:
            self._send_json(400, {"error": f"'text' acima de {MAX_TEXT_CHARS} caracteres"})
            return

        voice = payload.get("voice") or self.engine.voice
        if not isinstance(voice, str):
            self._send_json(400, {"error": "'voice' deve ser texto"})
            return
        try:
            speed = float(payload.get("speed", DEFAULT_SPEED))
        except (TypeError, ValueError):
            self._send_json(400, {"error": "'speed' deve ser numero"})
            return
        if not 0.5 <= speed <= 2.0:
            self._send_json(400, {"error": "'speed' deve ficar entre 0.5 e 2.0"})
            return

        started = time.monotonic()
        try:
            wav, sample_rate = self.engine.synthesize(text, voice, speed)
        except SynthesisError as exc:
            logger.warning("sintese falhou: %s", exc)
            self._send_json(503, {"ok": False, "error": str(exc)})
            return
        logger.info("sintetizado %d caracteres, voz %s, %d bytes em %.2f s",
                    len(text), voice, len(wav), time.monotonic() - started)
        self._send(200, wav, "audio/wav")


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = argparse.ArgumentParser(prog="kokoro_server",
                                     description="Servidor TTS Kokoro-82M (CPU).")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help=f"modelo ONNX (default {DEFAULT_MODEL})")
    parser.add_argument("--voices", default=DEFAULT_VOICES,
                        help=f"arquivo de vozes (default {DEFAULT_VOICES})")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--voice", default=DEFAULT_VOICE,
                        help=f"voz padrao (default {DEFAULT_VOICE})")
    parser.add_argument("--lang", default=DEFAULT_LANG,
                        help=f"idioma da fonemizacao (default {DEFAULT_LANG})")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; 0 no shutdown limpo, 2 quando falta dependencia."""
    args = _parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format=LOG_FORMAT, force=True)

    engine = Engine(Path(args.model), Path(args.voices), voice=args.voice,
                    lang=args.lang)
    ok, reason = engine.available()
    if not ok:
        # Nao sai com erro: a unit tem RestartSec e ficaria reiniciando em loop
        # para sempre. Sobe mesmo assim, responde 503 em /health com o motivo, e
        # o painel mostra isso ao usuario. Corrigido o problema, o servico passa
        # a funcionar sem precisar reiniciar.
        logger.error("motor indisponivel: %s", reason)
        logger.error("o servico vai subir, mas /health responde 503 ate' "
                     "isso ser resolvido")

    KokoroHandler.engine = engine
    try:
        server = ThreadingHTTPServer((args.host, args.port), KokoroHandler)
    except OSError as exc:
        logger.error("nao consegui abrir %s:%d (%s)", args.host, args.port, exc)
        return 2
    server.daemon_threads = True

    logger.info("Kokoro (kokoro-onnx) em http://%s:%d | voz padrao %s | lang %s",
                args.host, args.port, args.voice, args.lang)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        logger.info("interrompido pelo teclado")
    finally:
        server.server_close()
        logger.info("servidor encerrado")
    return 0


if __name__ == "__main__":
    sys.exit(main())
