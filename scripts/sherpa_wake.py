#!/usr/bin/env python3
"""Detector de palavra-gatilho: envolve o ``sherpa-onnx-keyword-spotter``.

O dashboard e as units do systemd/openrc sempre falaram com um binario chamado
``sherpa-onnx-wake`` com estas opcoes::

    sherpa-onnx-wake --model /models/wakeword_pt.onnx --sensitivity 0.6 \
                     --output-pipe /run/wake-word/event.pipe

Esse binario **nunca existiu**: nem o sherpa-onnx nem nenhum projeto publica um
com esse nome ou com essas opcoes. O programa real e'
``sherpa-onnx-keyword-spotter``, que exigem seis caminhos de arquivo
(encoder/decoder/joiner/tokens) e um arquivo de palavras-chave no formato
BPE -- nada disso cabe numa opcao ``--model``.

Este arquivo e' o tradutor. Ele:

  - resolve a familia de modelos a partir do nome do arquivo (zipformer, lstm,
    nemo-ctc) e acha as partes dentro do diretorio;
  - extrai a palavra do ``config/wake_word.yaml`` (a palavra **nao** e' fixa no
    codigo, conforme a regra do projeto) e converte para tokens BPE com o
    ``tokens.txt`` do proprio modelo;
  - roda o spotter lendo do microfone do PipeWire (``pw-cat``) ou de um
    dispositivo ALSA;
  - publica uma linha JSON no FIFO a cada disparo, que e' o que o Hub le'.

Sem microfone configurado ele ainda valida a configuracao e avisa -- melhor que
morrer em silencio num servico que o usuario acha que esta' funcionando.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

logger = logging.getLogger("sherpa_wake")

DEFAULT_CONFIG = "/config/wake_word.yaml"
DEFAULT_MODEL_DIR = "/models/wakeword"
DEFAULT_OUTPUT_PIPE = "/run/wake-word/event.pipe"
SPOTTER = "/usr/local/lib/james-wakeword/sherpa-onnx-keyword-spotter"
FALLBACK_SPOTTERS = ("/usr/local/lib/james-wakeword/sherpa-onnx-wake",
                     "/usr/local/bin/sherpa-onnx-keyword-spotter")

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# Nomes de arquivo reconhecidos por familia de modelo do sherpa-onnx.
FAMILY_FILES = (
    ("zipformer2", ("encoder.onnx", "decoder.onnx", "joiner.onnx")),
    ("zipformer", ("encoder.onnx", "decoder.onnx", "joiner.onnx")),
    ("lstm", ("encoder.onnx", "decoder.onnx", "joiner.onnx")),
    ("nemo-ctc", ("model.onnx",)),
    ("wenet-ctc", ("model.onnx",)),
)
MODEL_TYPE_FOR = {"zipformer2": "zipformer2", "zipformer": "zipformer",
                  "lstm": "lstm", "nemo-ctc": "nemo_ctc", "wenet-ctc": "wenet_ctc"}


class ConfigurationError(Exception):
    """Configuracao ausente ou incompativel com o modelo encontrado."""


# ------------------------------- config -----------------------------------


def load_wake_config(path: Path) -> dict:
    """Le o ``wake_word.yaml`` usando o parser minimo do Hub.

    Reusar ``hub.greetings._parse_yaml_minimal`` evita um segundo parser de YAML
    no projeto -- com dois, um deles aceitaria uma construcao que o outro nao.
    """
    try:
        from hub.greetings import _parse_yaml_minimal
    except ImportError:  # pragma: no cover - roda instalado, com PYTHONPATH
        sys.path.insert(0, "/opt/james-assistant")
        from hub.greetings import _parse_yaml_minimal
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigurationError(f"{path}: nao foi possivel ler ({exc})") from None
    try:
        payload = _parse_yaml_minimal(text)
    except ValueError as exc:
        raise ConfigurationError(f"{path}: YAML invalido ({exc})") from None
    if not isinstance(payload, dict):
        raise ConfigurationError(f"{path}: esperado um mapping na raiz")
    return payload


def find_model_parts(model_dir: Path) -> tuple[str, dict[str, Path], Path]:
    """Descobre a familia do modelo e os arquivos de dentro de ``model_dir``.

    Devolve ``(familia, {papel: caminho}, tokens.txt)``. ``ConfigurationError``
    quando nao ha' conjunto completo -- melhor falhar no start do que ficar
    "rodando" sem detectar nada.
    """
    if not model_dir.is_dir():
        raise ConfigurationError(
            f"{model_dir}: diretorio do modelo nao existe. Copie os arquivos do "
            "sherpa-onnx (encoder/decoder/joiner/tokens) para ca' e defina a "
            "palavra em config/wake_word.yaml")

    files = [path for path in model_dir.iterdir() if path.is_file()]
    tokens = next((path for path in files if path.name == "tokens.txt"), None)
    if tokens is None:
        raise ConfigurationError(f"{model_dir}: tokens.txt ausente")

    # Os nomes reais das releases trazem o sufixo do treino:
    #   encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx
    # Casar por prefixo e' obrigatorio; procurar "encoder.onnx" exato nao acha
    # nada e o detector conclui, errado, que o modelo nao existe.
    def pick(role: str) -> Path | None:
        matches = [path for path in files
                   if path.name.startswith(role + "-") or path.name.startswith(role + ".")
                   or path.name == f"{role}.onnx"]
        if not matches:
            return None
        # Prefere int8 (menor e mais rapido na CPU); senao o primeiro.
        int8 = [path for path in matches if ".int8." in path.name]
        return sorted(int8 or matches)[0]

    onnx_sets = {"encoder": pick("encoder"), "decoder": pick("decoder"),
                 "joiner": pick("joiner")}
    if all(onnx_sets.values()):
        family = "zipformer2" if any("zipformer2" in path.name
                                     for path in files) else "zipformer"
        return family, {name: path for name, path in onnx_sets.items() if path}, tokens

    model = pick("model") or pick("model.onnx".replace(".onnx", ""))
    if model is not None:
        return "nemo-ctc", {"model": model}, tokens

    names = ", ".join(sorted(path.name for path in files))
    raise ConfigurationError(
        f"{model_dir}: nao reconheci o modelo. Esperado encoder/decoder/joiner "
        f"(zipformer, lstm) ou model.onnx (nemo-ctc). Encontrado: {names}")


def build_keyword_line(word: str, tokens_path: Path) -> str:
    """Converte a palavra para o formato BPE do ``--keywords-file``.

    O spotter espera os tokens separados por espaco, nao a palavra. Se o tokens
    nao tiver a palavra (ou o modelo nao usar BPE), devolve a palavra em
    maiusculas como esta', que e' o formato aceito para ``cjkchar`` e para
    modelos com vocabulario por caractere.
    """
    symbol = "\u2581"  # ▁ (lower one eighth block), marcador de inicio em BPE
    try:
        content = tokens_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ConfigurationError(f"{tokens_path}: ilegivel ({exc})") from None

    vocabulary: dict[str, int] = {}
    for line in content.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            vocabulary[parts[0]] = int(parts[1])
    if not vocabulary:
        raise ConfigurationError(f"{tokens_path}: vocabulario vazio")

    target = word.lower()
    spaced = f"{symbol}{target}"
    if spaced in vocabulary:
        # O vocabulario tem a palavra inteira como um token: usa direto.
        return spaced
    if target in vocabulary:
        return target

    # Tenta casar letra a letra, do maior pedaco para o menor.
    pieces: list[str] = []
    index = 0
    text = spaced
    while index < len(text):
        matched = ""
        for size in range(len(text) - index, 0, -1):
            candidate = text[index:index + size]
            if candidate in vocabulary:
                matched = candidate
                break
        if not matched:
            matched = text[index]
            logger.debug("token ausente no vocabulario: %r", matched)
        pieces.append(matched)
        index += len(matched)
    logger.info("palavra %r segmentada em %d token(s): %s", word, len(pieces),
                " ".join(pieces))
    return " ".join(pieces)


def write_keywords_file(destination: Path, line: str, score: float,
                        keyword: str) -> Path:
    """Grava o arquivo de palavras-chave no formato ``tokens :boost #label``."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    content = f"{line} :{score:g} #{keyword}\n"
    tmp = destination.with_name(destination.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, destination)
    return destination


# ------------------------------ captura -----------------------------------


def audio_command(config: dict) -> list[str]:
    """Comando que produz PCM 16 kHz mono s16le no stdout.

    Prefere o PipeWire (que o projeto ja' usa para tudo); cai para ALSA quando
    ``pw-cat`` nao existe.
    """
    rate = 16000
    device = str(config.get("device") or "").strip()
    if shutil.which("pw-cat"):
        command = ["pw-cat", "--record", "--rate", str(rate), "--channels", "1",
                   "--format", "s16", "--raw", "-"]
        if device:
            command[1:1] = ["--target", device]
        return command
    if shutil.which("arecord"):
        command = ["arecord", "-q", "-f", "S16_LE", "-r", str(rate), "-c", "1",
                   "-t", "raw"]
        if device:
            command[2:2] = ["-D", device]
        return command
    raise ConfigurationError(
        "nem pw-cat nem arecord estao instalados; o detector precisa de um "
        "deles para ler o microfone (apk add alsa-utils / pacote pipewire)")


def spotter_path() -> str:
    """Caminho do binario do sherpa-onnx."""
    for candidate in (SPOTTER, *FALLBACK_SPOTTERS):
        if Path(candidate).is_file():
            return candidate
    raise ConfigurationError(
        "sherpa-onnx-keyword-spotter nao encontrado; instale o componente "
        "'wakeword' pelo painel (aba Voz e componentes)")


def build_spotter_command(spotter: str, family: str, parts: dict[str, Path],
                          tokens: Path, keywords: Path, sensitivity: float,
                          model_type: str | None) -> list[str]:
    """Monta a linha de comando do spotter a partir das partes do modelo."""
    command = [spotter,
               f"--tokens={tokens}",
               f"--keywords-file={keywords}",
               f"--keywords-threshold={sensitivity}",
               "--provider=cpu"]
    if "encoder" in parts:
        command += [f"--encoder={parts['encoder']}",
                    f"--decoder={parts['decoder']}",
                    f"--joiner={parts['joiner']}"]
    if "model" in parts:
        command += [f"--model={parts['model']}"]
    if model_type:
        command += [f"--model-type={model_type}"]
    return command


# ------------------------------ publicacao --------------------------------


def publish(pipe_path: Path, payload: dict) -> None:
    """Escreve uma linha JSON no FIFO, sem bloquear o detector.

    Abrir o FIFO para escrita bloqueia quando ninguem esta' lendo. Usar
    ``O_NONBLOCK`` e' obrigatorio: sem isso o detector travaria na primeira
    deteccao se o Hub estivesse reiniciando.
    """
    line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        descriptor = os.open(str(pipe_path), os.O_WRONLY | os.O_NONBLOCK)
    except OSError as exc:
        logger.debug("ninguem lendo %s (%s); evento descartado", pipe_path, exc)
        return
    try:
        os.write(descriptor, line)
    except OSError as exc:
        logger.debug("falha ao escrever no pipe: %s", exc)
    finally:
        os.close(descriptor)


def build_keywords_file(destination: Path, word: str, tokens_path: Path,
                        score: float, config: dict) -> Path:
    """Grava o arquivo de palavras-chave no formato ``tokens :boost #label``.

    O sherpa espera ``<tokens separados por espaco> :<peso> #<rotulo>``. O
    rotulo e' o que volta no evento de deteccao, entao usamos a propria palavra.
    """
    line = build_keyword_line(word, tokens_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    content = f"{line} :{score:g} #{word}\n"
    tmp = destination.with_name(destination.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, destination)
    logger.info("palavras-chave em %s: %s", destination, content.strip())
    return destination


def list_audio_devices() -> dict:
    """Lista as fontes de audio disponiveis, para o painel mostrar ao usuario.

    Sem isso o morador nao tem como saber que o detector esta' de pe' mas surdo
    -- o sintoma ("chamo e nada acontece") nao aponta para o microfone.
    """
    devices: dict[str, list[str]] = {"pipewire": [], "alsa": []}
    if shutil.which("pw-cli"):
        try:
            output = subprocess.run(["pw-cli", "list-objects", "Node"],
                                    capture_output=True, text=True, timeout=8,
                                    check=False).stdout
            for line in output.splitlines():
                if "node.name" in line:
                    devices["pipewire"].append(line.split("=")[-1].strip().strip('"'))
        except (subprocess.SubprocessError, OSError) as exc:
            logger.debug("pw-cli falhou: %s", exc)
    if shutil.which("arecord"):
        try:
            output = subprocess.run(["arecord", "-l"], capture_output=True,
                                    text=True, timeout=8, check=False).stdout
            for line in output.splitlines():
                if line.startswith("card "):
                    devices["alsa"].append(line.strip())
        except (subprocess.SubprocessError, OSError) as exc:
            logger.debug("arecord falhou: %s", exc)
    return devices


def ensure_pipe(pipe_path: Path) -> Path:
    """Garante que o FIFO existe (o systemd usa RuntimeDirectory; openrc nao)."""
    pipe_path.parent.mkdir(parents=True, exist_ok=True)
    if not pipe_path.exists():
        try:
            os.mkfifo(pipe_path, 0o660)
            logger.info("FIFO criado em %s", pipe_path)
        except OSError as exc:
            raise ConfigurationError(f"nao consegui criar {pipe_path}: {exc}") from None
    return pipe_path


# --------------------------------- main -----------------------------------


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta as opcoes (as mesmas que as units ja' passam)."""
    parser = argparse.ArgumentParser(prog="sherpa-onnx-wake",
                                     description="Detector de palavra-gatilho.")
    parser.add_argument("--model", default=DEFAULT_MODEL_DIR,
                        help=f"diretorio (ou arquivo .onnx) do modelo "
                             f"(default {DEFAULT_MODEL_DIR})")
    parser.add_argument("--config", default=DEFAULT_CONFIG,
                        help=f"wake_word.yaml (default {DEFAULT_CONFIG})")
    parser.add_argument("--sensitivity", type=float, default=None,
                        help="limiar acustico 0-1 (default: do yaml, ou 0.25)")
    parser.add_argument("--output-pipe", default=DEFAULT_OUTPUT_PIPE,
                        help=f"FIFO de eventos (default {DEFAULT_OUTPUT_PIPE})")
    parser.add_argument("--check-only", action="store_true",
                        help="valida a configuracao e sai (para diagnostico)")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; 0 ok, 2 configuracao invalida, 3 falha do detector."""
    args = _parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format=LOG_FORMAT, force=True)

    try:
        config = load_wake_config(Path(args.config))
        model_path = Path(args.model)
        model_dir = model_path.parent if model_path.suffix == ".onnx" else model_path
        family, parts, tokens = find_model_parts(model_dir)

        word = str(config.get("word") or "").strip()
        if not word:
            raise ConfigurationError(
                f"{args.config}: campo 'word' obrigatorio (a palavra-gatilho nao "
                "e' fixa no codigo, de proposito)")

        sensitivity = args.sensitivity
        if sensitivity is None:
            raw = config.get("sensitivity")
            sensitivity = float(raw) if isinstance(raw, (int, float)) else 0.25
        sensitivity = min(max(sensitivity, 0.01), 0.99)

        keywords = build_keywords_file(
            Path(args.output_pipe).parent / "keywords.txt", word, tokens,
            sensitivity, config)
        logger.info("palavra-gatilho: %r | familia: %s | limiar: %.2f",
                    word, family, sensitivity)

        if args.check_only:
            logger.info("configuracao valida (--check-only)")
            devices = list_audio_devices()
            logger.info("microfones: pipewire=%d, alsa=%d",
                        len(devices["pipewire"]), len(devices["alsa"]))
            for name in devices["pipewire"][:5]:
                logger.info("  pipewire: %s", name)
            for name in devices["alsa"][:5]:
                logger.info("  alsa: %s", name)
            if not devices["pipewire"] and not devices["alsa"]:
                logger.warning("nenhum microfone encontrado -- o detector vai "
                               "subir mas nao vai ouvir nada")
            return 0

        command = build_spotter_command(spotter_path(), family, parts, tokens,
                                        keywords, sensitivity,
                                        MODEL_TYPE_FOR.get(family))
        capture = audio_command(config)
    except ConfigurationError as exc:
        logger.error("%s", exc)
        return 2

    pipe = ensure_pipe(Path(args.output_pipe))
    logger.info("iniciando: %s | %s", " ".join(capture[:3]), command[0])

    # O spotter consome PCM do stdin. Ligamos os dois com um pipe.
    capture_proc = subprocess.Popen(capture, stdout=subprocess.PIPE)
    logger.info("captura: pid %d", capture_proc.pid)
    spotter = subprocess.Popen(command, stdin=capture_proc.stdout,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, bufsize=1)
    if capture_proc.stdout is not None:
        capture_proc.stdout.close()

    try:
        assert spotter.stdout is not None
        for line in spotter.stdout:
            line = line.strip()
            if not line:
                continue
            logger.debug("spotter: %s", line)
            if "Detected keyword" in line or word.lower() in line.lower():
                publish(pipe, {"event": "wake_word", "word": word,
                               "ts": round(time.time(), 3),
                               "source": "sherpa-onnx"})
                logger.info("palavra-gatilho detectada")
    except KeyboardInterrupt:
        logger.info("interrompido")
    finally:
        for proc in (spotter, capture_proc):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
    return 3 if spotter.returncode not in (0, None, -15) else 0


if __name__ == "__main__":
    sys.exit(main())
