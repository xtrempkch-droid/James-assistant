#!/usr/bin/env python3
"""Loop de voz local: evento de palavra-gatilho -> Hub -> alto-falante.

O ``wake-word.service`` detecta a palavra, captura o comando no mesmo
microfone (para nao disputar o ALSA com outro processo) e publica um JSON no
FIFO ``/run/wake-word/event.pipe`` com ``audio_path`` apontando para o WAV em
``tmpfs`` (``/run/wake-word/command-*.wav``).

Este daemon consome esse FIFO, autentica com a chave do aparelho configurado
em ``/config/voice.yaml`` (padrao ``local``), chama ``POST /v1/ask`` no Hub
com ``input_mode=audio`` e ``response_mode=audio`` e toca o WAV devolvido na
saida configurada no aparelho (``output_type`` + ``output_target`` em
``/config/devices.json``) ou no ALSA detectado automaticamente.

Por que o aparelho importa: o Hub nao toca audio sozinho -- ele devolve o WAV
para o cliente. Num aparelho ESP32 o cliente e' o firmware; num alto-falante
PipeWire e' o ``pw-play``; aqui e' este daemon com ``aplay``/``pw-play``.

Saida de audio em maquinas diferentes:
  * ``output_type: "alsa"``        + ``output_target: "plughw:0,0"``  -> aplay
  * ``output_type: "pipewire_sink"`` + ``output_target: "alsa_output..."`` -> pw-play
  * sem alvo valido / sem PipeWire -> detecta o primeiro dispositivo ALSA
    (``aplay -l``) e usa ``plughw:C,D``, avisando no log.

Nenhum audio e' gravado no disco: o WAV do comando fica em ``/run`` (tmpfs) e o
WAV da resposta e' escrito em ``/run/voice`` (``RuntimeDirectory=``) apenas
durante a reproducao. Logs nao contem texto da resposta, audio nem API key.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

# Rodando como `python3 scripts/voice_loop.py` (fora do pacote) o diretorio
# do repositorio nao esta' no sys.path. O instalador usa `-m scripts.voice_loop`.
for _base in (Path("/opt/james-assistant"), Path(__file__).resolve().parent.parent):
    if (_base / "hub").is_dir() and str(_base) not in sys.path:
        sys.path.insert(0, str(_base))

logger = logging.getLogger("voice_loop")

DEFAULT_CONFIG = "/config/voice.yaml"
DEFAULT_DEVICES = "/config/devices.json"
DEFAULT_EVENT_PIPE = "/run/wake-word/event.pipe"
DEFAULT_RUNTIME_DIR = "/run/voice"
DEFAULT_HUB_URL = "http://127.0.0.1:8080"
DEFAULT_DEVICE_ID = "local"
READY_NAME = "ready"
REQUEST_NAME = "request"
# Marcador criado quando a conversa deve terminar (despedida): o wake-word
# le' e fecha a janela de conversa, voltando a exigir a palavra-gatilho.
CLOSE_NAME = "close"

# Nome de PCM ALSA que o `aplay -D` entende direto. Um sink PipeWire
# (`alsa_output.pci-...analog-stereo`) tem ponto e normalmente nao tem dois
# pontos; `plughw:0,0`, `default`, `sysdefault:CARD=PCH` sao ALSA.
ALSA_PREFIXES = ("plughw:", "hw:", "default", "sysdefault", "front:",
                 "surround", "dmix:", "dsnoop:", "pulse", "pipewire", "hdmi:")

_CARD_DEVICE_RE = re.compile(r"^card\s+(\d+):\s+.+?,\s*device\s+(\d+):",
                             re.IGNORECASE)

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class VoiceError(Exception):
    """Erro de configuracao/saida de audio com mensagem legivel."""


@dataclass(frozen=True)
class OutputPlan:
    """Como tocar o audio: backend (``alsa``/``pipewire``) e alvo."""

    backend: str
    target: str
    source: str = ""


# ------------------------------- config -----------------------------------


def load_voice_config(path: Path) -> dict:
    """Le ``voice.yaml``; ausente ou invalido vira ``{}`` (defaults seguros)."""
    try:
        if not path.is_file():
            return {}
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("%s: nao foi possivel ler (%s)", path, exc)
        return {}
    try:
        from hub.greetings import _parse_yaml_minimal
    except ImportError:  # pragma: no cover - instalacao sem o repo ao lado
        from scripts.sherpa_wake import load_wake_config as _alt  # type: ignore
        try:
            return _alt(path)
        except Exception:  # noqa: BLE001
            return {}
    try:
        payload = _parse_yaml_minimal(text)
    except ValueError as exc:
        logger.warning("%s: YAML invalido (%s)", path, exc)
        return {}
    return payload if isinstance(payload, dict) else {}


def load_device(devices_path: Path, device_id: str) -> dict | None:
    """Aparelho pelo ``device_id`` em ``devices.json`` (ou ``None``)."""
    try:
        payload = json.loads(Path(devices_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("%s: ilegivel (%s)", devices_path, exc)
        return None
    devices = payload.get("devices") if isinstance(payload, dict) else None
    for device in devices or []:
        if isinstance(device, dict) and device.get("device_id") == device_id:
            return device
    return None


# ------------------------------ saida -------------------------------------


def looks_like_alsa_device(name: str) -> bool:
    """``True`` quando o nome parece um PCM ALSA (e nao um sink PipeWire)."""
    lowered = str(name or "").strip().lower()
    if not lowered:
        return False
    return lowered.startswith(ALSA_PREFIXES)


def detect_alsa_playback_device(run=subprocess.run) -> str | None:
    """Primeiro dispositivo de reproducao do ALSA em ``plughw:C,D``.

    Parseia a saida de ``aplay -l``. E' o que funciona sem PipeWire/Pulse e
    em placas-mae diferentes (o indice C e o codec D mudam de maquina para
    maquina; por isso nunca fixamos ``plughw:0,0`` no codigo).
    """
    try:
        result = run(["aplay", "-l"], capture_output=True, text=True,
                     timeout=8, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("aplay -l falhou: %s", exc)
        return None
    output = getattr(result, "stdout", "") or ""
    for line in output.splitlines():
        match = _CARD_DEVICE_RE.match(line.strip())
        if match:
            return f"plughw:{match.group(1)},{match.group(2)}"
    return None


def resolve_output(device: dict, config: dict, which=shutil.which,
                   run=subprocess.run) -> OutputPlan:
    """Decide backend e alvo de reproducao para um aparelho.

    Precedencia: ``output_device``/``output_backend`` do ``voice.yaml``; depois
    ``output_type``/``output_target`` do aparelho; por ultimo o primeiro
    dispositivo ALSA detectado. Um ``pipewire_sink`` so' e' usado quando
    ``pw-play`` existe e o alvo tem nome de sink; senao cai para ALSA com
    aviso (e' o caso tipico da imagem Ubuntu, que nao traz PipeWire).
    """
    override = str(config.get("output_device") or "").strip()
    backend_pref = str(config.get("output_backend") or "auto").strip().lower()
    if backend_pref not in ("auto", "alsa", "pipewire"):
        backend_pref = "auto"
    device_type = str(device.get("output_type") or "").strip()
    device_target = str(device.get("output_target") or "").strip()
    target = override or (device_target
                          if device_type in ("alsa", "pipewire_sink") else "")

    if backend_pref == "pipewire" or (
            backend_pref == "auto" and target
            and (device_type == "pipewire_sink"
                 or not looks_like_alsa_device(target))):
        if target and which("pw-play"):
            return OutputPlan("pipewire", target, "PipeWire")
        if backend_pref == "pipewire":
            logger.warning("pw-play nao instalado; tentando ALSA como alternativa")

    if backend_pref in ("auto", "alsa") and target and (
            backend_pref == "alsa" or device_type == "alsa"
            or looks_like_alsa_device(target)):
        if which("aplay"):
            return OutputPlan("alsa", target, "configurado")
        logger.warning("aplay nao instalado; tentando PipeWire")

    detected = detect_alsa_playback_device(run)
    if detected and which("aplay"):
        return OutputPlan("alsa", detected, "detectado")
    raise VoiceError(
        "nenhuma saida de audio utilizavel: instale alsa-utils (aplay) ou "
        "pipewire (pw-play) e confira `aplay -l`")


def play_command(plan: OutputPlan, path: Path) -> list[str]:
    """Linha de comando para tocar ``path`` no plano escolhido."""
    if plan.backend == "pipewire":
        return ["pw-play", "--target", plan.target, str(path)]
    return ["aplay", "-q", "-D", plan.target, str(path)]


class Player:
    """Toca WAVs no alto-falante configurado, com fallback para ALSA."""

    def __init__(self, device: dict, config: dict, runtime_dir: Path,
                 which=shutil.which, run=subprocess.run) -> None:
        self.device = device
        self.config = config
        self.runtime_dir = Path(runtime_dir)
        self._which = which
        self._run = run

    def plan(self) -> OutputPlan:
        """Plano de saida atual (levanta ``VoiceError`` se nao ha saida)."""
        return resolve_output(self.device, self.config, self._which, self._run)

    def _exec(self, plan: OutputPlan, path: Path) -> bool:
        command = play_command(plan, path)
        try:
            result = self._run(command, capture_output=True, text=True,
                               timeout=120, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("falha ao executar %s: %s", command[0], exc)
            return False
        if result.returncode != 0:
            detail = (getattr(result, "stderr", "") or
                      getattr(result, "stdout", "") or "").strip()
            last = detail.splitlines()[-1] if detail else f"rc={result.returncode}"
            logger.warning("saida %s %r falhou: %s", plan.backend,
                           plan.target, last)
            return False
        return True

    def play(self, wav_bytes: bytes) -> bool:
        """Grava o WAV em tmpfs, toca e apaga; devolve ``True`` se tocou."""
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        path = self.runtime_dir / f"playback-{os.getpid()}.wav"
        try:
            try:
                plan = self.plan()
            except VoiceError as exc:
                logger.error("%s", exc)
                return False
            try:
                path.write_bytes(wav_bytes)
                os.chmod(path, 0o600)
            except OSError as exc:
                logger.error("nao consegui gravar %s: %s", path, exc)
                return False
            if self._exec(plan, path):
                return True
            # O alvo configurado pode ser um nome de exemplo que nao existe
            # nesta placa (ex.: `alsa_output.usb-dac-sala` do template). Uma
            # tentativa com o ALSA detectado evita o silencio total.
            detected = detect_alsa_playback_device(self._run)
            if detected and self._which("aplay") and (
                    plan.backend != "alsa" or plan.target != detected):
                logger.warning("tentando o dispositivo ALSA detectado: %s",
                               detected)
                return self._exec(OutputPlan("alsa", detected, "fallback"), path)
            return False
        finally:
            try:
                path.unlink()
            except OSError:
                pass


# ------------------------------- Hub --------------------------------------


class HubError(Exception):
    """Falha ao falar com o Hub (rede, HTTP ou JSON)."""


def hub_ask(base_url: str, api_key: str, payload: dict, timeout: float = 180.0,
            opener=urllib.request.urlopen) -> dict:
    """``POST /v1/ask`` autenticado; devolve o JSON de resposta ou ``HubError``."""
    request = urllib.request.Request(
        base_url.rstrip("/") + "/v1/ask",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-API-Key": api_key},
        method="POST",
    )
    try:
        with opener(request, timeout=timeout) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            body = exc.read().decode("utf-8", "replace")
            parsed = json.loads(body)
            detail = str(parsed.get("error") or parsed.get("detail") or "")
        except (OSError, ValueError, AttributeError):
            detail = ""
        raise HubError(f"Hub respondeu {exc.code}"
                       + (f": {detail}" if detail else "")) from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise HubError(f"Hub inacessivel em {base_url}: {exc}") from None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HubError(f"resposta invalida do Hub (HTTP {status})") from None
    if status != 200 or not isinstance(data, dict) or not data.get("ok"):
        raise HubError(f"Hub respondeu HTTP {status} sem ok")
    return data


# ------------------------------ eventos -----------------------------------


def handle_wake_event(event: dict, *, config: dict, devices_path: Path,
                      hub_url: str, runtime_dir: Path,
                      player_factory=Player, ask=hub_ask) -> bool:
    """Processa um evento de wake word com ``audio_path``.

    Cria ``/run/voice/request`` enquanto trabalha: o ``wake-word.service``
    espera esse marcador sumir antes de voltar a escutar, para nao capturar a
    propria resposta do alto-falante. Devolve ``True`` se falou a resposta.
    """
    audio_path = str(event.get("audio_path") or "").strip()
    if not audio_path:
        logger.info("evento de palavra-gatilho sem comando capturado; ignorando")
        return False

    device_id = str(config.get("device_id") or DEFAULT_DEVICE_ID).strip() \
        or DEFAULT_DEVICE_ID
    runtime_dir = Path(runtime_dir)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    request_marker = runtime_dir / REQUEST_NAME
    try:
        request_marker.write_text(f"{os.getpid()}\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("nao consegui criar %s: %s", request_marker, exc)

    started = time.monotonic()
    try:
        device = load_device(Path(devices_path), device_id)
        if device is None:
            logger.error("aparelho %r nao existe em %s", device_id, devices_path)
            return False
        if not device.get("enabled", True):
            logger.warning("aparelho %r desabilitado; ignorando", device_id)
            return False
        api_key = str(device.get("api_key") or "")
        if not api_key:
            logger.error("aparelho %r sem api_key", device_id)
            return False

        source = Path(audio_path)
        try:
            wav_bytes = source.read_bytes()
        except OSError as exc:
            logger.error("comando em %s ilegivel: %s", source, exc)
            return False
        try:
            source.unlink()
        except OSError:
            pass
        if not wav_bytes:
            logger.warning("comando vazio em %s", source)
            return False

        payload = {
            "input_mode": "audio",
            "input_audio_b64": base64.b64encode(wav_bytes).decode("ascii"),
            "response_mode": "audio",
        }
        # O evento de palavra-gatilho abre uma conversa nova no Hub; os turnos
        # seguintes da janela (`conversation: continue`) continuam a mesma.
        if event.get("conversation") != "continue":
            payload["new_window"] = True
        ttl = event.get("window_ttl_s")
        if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and ttl > 0:
            payload["window_ttl_s"] = float(ttl)
        logger.info("comando de %d bytes (%s, conversa=%s); perguntando ao Hub",
                    len(wav_bytes), device_id,
                    event.get("conversation") or "start")
        try:
            response = ask(hub_url, api_key, payload)
        except HubError as exc:
            logger.error("%s", exc)
            return False

        if response.get("window_closed"):
            # Frase de despedida: o Hub ja' respondeu e fechou a janela dele.
            # Marca o fim para o wake-word parar de escutar automaticamente.
            try:
                (runtime_dir / CLOSE_NAME).write_text(f"{os.getpid()}\n",
                                                      encoding="utf-8")
            except OSError as exc:
                logger.warning("nao consegui criar %s: %s",
                               runtime_dir / CLOSE_NAME, exc)
            logger.info("conversa encerrada por palavra de despedida")

        audio_b64 = response.get("response_audio_b64")
        if not isinstance(audio_b64, str) or not audio_b64:
            logger.warning("Hub respondeu sem audio (TTS ou modelo indisponivel?); "
                           "nada para tocar")
            return False
        try:
            response_wav = base64.b64decode(audio_b64)
        except (binascii.Error, ValueError) as exc:
            logger.error("resposta em audio invalida: %s", exc)
            return False

        player = player_factory(device, config, runtime_dir)
        played = player.play(response_wav)
        elapsed = int((time.monotonic() - started) * 1000)
        if played:
            logger.info("resposta falada em %d ms (%d bytes de audio)",
                        elapsed, len(response_wav))
        else:
            logger.error("nao consegui tocar a resposta (%d ms)", elapsed)
        return bool(played)
    finally:
        try:
            request_marker.unlink()
        except OSError:
            pass


# ------------------------------- loop -------------------------------------


def _install_stop_handlers() -> None:
    """SIGTERM/SIGINT viram KeyboardInterrupt (limpa ready/request no finally)."""
    def _stop(signum, frame):  # noqa: ARG001
        raise KeyboardInterrupt
    try:
        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
    except (ValueError, OSError):  # pragma: no cover - thread/teste
        pass


def _handle_event_line(line: str, config_path: Path, devices_path: Path,
                       hub_url: str, runtime_path: Path) -> None:
    """Interpreta uma linha JSON do FIFO e processa o evento."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        logger.warning("evento invalido no FIFO (JSON)")
        return
    if not isinstance(event, dict):
        return
    if event.get("event") not in (None, "wake_word"):
        return
    # Reler config/devices a cada evento: mudar o aparelho local nao exige
    # reiniciar o servico.
    config = load_voice_config(config_path)
    try:
        handle_wake_event(event, config=config, devices_path=devices_path,
                          hub_url=hub_url, runtime_dir=runtime_path)
    except Exception:  # noqa: BLE001
        logger.exception("falha inesperada ao processar evento")


def serve(pipe_path: str | Path, config_path: str | Path,
          devices_path: str | Path, hub_url: str, runtime_dir: str | Path) -> int:
    """Escuta o FIFO de eventos para sempre (ate' SIGTERM).

    O descritor fica aberto (``O_RDONLY | O_NONBLOCK``) do inicio ao fim: o
    ``publish()`` do wake-word abre o FIFO com ``O_WRONLY | O_NONBLOCK``, e
    esse open **falha com ENXIO** se nenhum leitor ja' completou o open. Abrir
    e fechar a cada evento (ou bloquear num ``open`` esperando escritor) fazia
    o primeiro evento funcionar e todos os seguintes serem descartados em
    silencio. Se o ``wake-word.service`` reiniciar, o ``RuntimeDirectory``
    recria o FIFO com outro inode; detectamos pelo ``stat`` e reabrimos.
    """
    runtime_path = Path(runtime_dir)
    runtime_path.mkdir(parents=True, exist_ok=True)
    ready = runtime_path / READY_NAME
    request_marker = runtime_path / REQUEST_NAME
    close_marker = runtime_path / CLOSE_NAME
    try:
        close_marker.unlink()
    except OSError:
        pass
    try:
        ready.write_text(f"{os.getpid()}\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("nao consegui criar %s: %s", ready, exc)

    config = load_voice_config(Path(config_path))
    device_id = str(config.get("device_id") or DEFAULT_DEVICE_ID).strip() \
        or DEFAULT_DEVICE_ID
    logger.info("voice loop pronto | aparelho=%s | pipe=%s | hub=%s",
                device_id, pipe_path, hub_url)

    _install_stop_handlers()
    buffer = b""
    warned_missing = False
    try:
        while True:
            try:
                before = os.stat(pipe_path)
            except OSError as exc:
                if not warned_missing:
                    logger.warning("FIFO %s ainda nao existe (%s); aguardando o "
                                   "wake-word.service", pipe_path, exc)
                    warned_missing = True
                time.sleep(1.0)
                continue
            try:
                # Nao bloquear: o escritor e' nao-bloqueante e so' consegue
                # abrir se o leitor ja' tiver o FIFO aberto.
                descriptor = os.open(str(pipe_path),
                                     os.O_RDONLY | os.O_NONBLOCK)
                current = os.fstat(descriptor)
            except OSError as exc:
                logger.warning("nao consegui abrir %s: %s; tentando em 1 s",
                               pipe_path, exc)
                time.sleep(1.0)
                continue
            if warned_missing or before.st_ino:
                logger.info("escutando o FIFO %s", pipe_path)
                warned_missing = False
            try:
                while True:
                    try:
                        path_stat = os.stat(pipe_path)
                    except OSError:
                        break  # FIFO sumiu (servico parando/reiniciando)
                    if (path_stat.st_dev, path_stat.st_ino) != (
                            current.st_dev, current.st_ino):
                        break  # FIFO recriado: o descritor antigo ficou orfao
                    try:
                        chunk = os.read(descriptor, 4096)
                    except BlockingIOError:
                        time.sleep(0.05)
                        continue
                    except InterruptedError:
                        continue
                    if not chunk:
                        # Sem escritor agora; o fd continua aberto para o
                        # proximo publish() do wake-word funcionar.
                        time.sleep(0.05)
                        continue
                    buffer += chunk
                    while b"\n" in buffer:
                        raw_line, buffer = buffer.split(b"\n", 1)
                        line = raw_line.decode("utf-8", "replace").strip()
                        if line:
                            _handle_event_line(line, Path(config_path),
                                               Path(devices_path), hub_url,
                                               runtime_path)
            except InterruptedError:
                continue
            except OSError as exc:
                logger.warning("leitura do FIFO falhou: %s", exc)
            finally:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            time.sleep(0.2)
    except KeyboardInterrupt:
        logger.info("interrompido")
        return 0
    finally:
        for path in (ready, request_marker, close_marker):
            try:
                path.unlink()
            except OSError:
                pass


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = argparse.ArgumentParser(
        prog="voice_loop",
        description="Loop de voz local (palavra-gatilho -> Hub -> alto-falante).")
    parser.add_argument("--config", default=DEFAULT_CONFIG,
                        help=f"voice.yaml (default {DEFAULT_CONFIG})")
    parser.add_argument("--devices", default=DEFAULT_DEVICES,
                        help=f"devices.json (default {DEFAULT_DEVICES})")
    parser.add_argument("--pipe", default=DEFAULT_EVENT_PIPE,
                        help=f"FIFO de eventos (default {DEFAULT_EVENT_PIPE})")
    parser.add_argument("--hub-url", default=DEFAULT_HUB_URL,
                        help=f"URL do Hub (default {DEFAULT_HUB_URL})")
    parser.add_argument("--runtime-dir", default=DEFAULT_RUNTIME_DIR,
                        help=f"dir de runtime em tmpfs (default {DEFAULT_RUNTIME_DIR})")
    parser.add_argument("--check", action="store_true",
                        help="valida aparelho e saida de audio e sai")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; 0 ok, 2 configuracao invalida."""
    args = _parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format=LOG_FORMAT, force=True)

    if args.check:
        config = load_voice_config(Path(args.config))
        device_id = str(config.get("device_id") or DEFAULT_DEVICE_ID).strip() \
            or DEFAULT_DEVICE_ID
        device = load_device(Path(args.devices), device_id)
        if device is None:
            logger.error("aparelho %r nao encontrado em %s", device_id, args.devices)
            return 2
        if not device.get("enabled", True):
            logger.error("aparelho %r esta' desabilitado", device_id)
            return 2
        try:
            plan = resolve_output(device, config)
        except VoiceError as exc:
            logger.error("%s", exc)
            return 2
        logger.info("aparelho: %s (%s)", device_id, device.get("display_name", ""))
        logger.info("saida de audio: %s -> %s (%s)", plan.backend, plan.target,
                    plan.source)
        logger.info("configuracao valida (--check)")
        return 0

    return serve(args.pipe, args.config, args.devices, args.hub_url,
                 args.runtime_dir)


if __name__ == "__main__":
    raise SystemExit(main())
