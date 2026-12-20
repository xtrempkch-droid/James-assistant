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
import glob
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path

# O instalador **copia** este arquivo para /usr/local/bin/james-wake-word, entao
# `scripts.onnx_metadata` nao existe nesse contexto (nao ha' pacote `scripts` em
# /usr/local/bin). Procura a raiz do repositorio instalado antes de importar.
for _base in (Path("/opt/james-assistant"), Path(__file__).resolve().parent.parent):
    if (_base / "hub").is_dir() and str(_base) not in sys.path:
        sys.path.insert(0, str(_base))

try:
    from scripts.onnx_metadata import read_metadata_file
    from scripts.sp_unigram import (UNK_PENALTY, TokenizerError, UnigramEncoder,
                                    encode_words, find_model_file)
except ImportError:  # pragma: no cover - instalacao sem o repositorio ao lado
    read_metadata_file = None  # type: ignore[assignment]
    UNK_PENALTY = 10.0
    TokenizerError = ValueError  # type: ignore[assignment,misc]
    UnigramEncoder = None  # type: ignore[assignment,misc]
    encode_words = None  # type: ignore[assignment]
    find_model_file = None  # type: ignore[assignment]

logger = logging.getLogger("sherpa_wake")

DEFAULT_CONFIG = "/config/wake_word.yaml"
DEFAULT_MODEL_DIR = "/models/wakeword"
DEFAULT_OUTPUT_PIPE = "/run/wake-word/event.pipe"
# A biblioteca com a API C do sherpa-onnx. Usada por ctypes: o executavel
# `sherpa-onnx-keyword-spotter` so' aceita **arquivos WAV** como argumento
# (verificado no binario 1.12.15: sem arquivo ele imprime o uso e sai), entao
# nao serve para escuta continua. A API C aceita amostras em fluxo.
CAPI_LIBS = ("/usr/local/lib/james-wakeword/libsherpa-onnx-c-api.so",
             "/usr/local/lib/james-wakeword/libsherpa-onnx-c-api.dylib",
             "/usr/local/lib/james-wakeword/libsherpa-onnx-c-api.so.1")
# Quantas amostras por leitura do microfone: 100 ms a 16 kHz.
CHUNK_SAMPLES = 1600

# Silencio prolongado que reinicia o fluxo do detector (ver SilenceReset).
SILENCE_RESET_S = 1.5
# Piso absoluto (RMS em [-1, 1]) para considerar um bloco silencioso mesmo
# quando o piso adaptativo ainda nao convergiu.
SILENCE_FLOOR = 0.0015

# --- captura do comando depois da palavra-gatilho --------------------------
# O detector e' o dono do microfone (um `arecord` so'). Depois de detectar, ele
# continua lendo o mesmo fluxo para gravar o comando e publica o WAV junto do
# evento -- assim o loop de voz nao disputa o ALSA (em placa sem PipeWire so'
# um processo abre o dispositivo de captura por vez).
COMMAND_SAMPLE_RATE = 16000
COMMAND_LEAD_S = 5.0        # quanto esperar a fala comecar depois do wake
COMMAND_SILENCE_S = 1.0     # silencio que encerra o comando
COMMAND_MAX_S = 12.0        # teto absoluto da gravacao do comando
COMMAND_MIN_SPEECH_S = 0.25 # menos que isso e' ruido/chime, nao comando
COMMAND_PRE_ROLL_S = 0.2    # audio guardado antes de detectar a fala
VOICE_RUNTIME_DIR = "/run/voice"
# Janela de conversa: depois da palavra-gatilho e da primeira resposta, o
# detector continua capturando comandos sem exigir "james" de novo ate' o
# silencio de `silence_timeout_s` ou uma frase de despedida.
CONVERSATION_SILENCE_TIMEOUT_S = 60.0
CONVERSATION_CLOSE_NAME = "close"


def voice_runtime_dir() -> Path:
    """Diretorio de runtime do ``voice-loop.service`` (override por env)."""
    override = os.environ.get("JAMES_VOICE_RUNTIME_DIR")
    return Path(override) if override else Path(VOICE_RUNTIME_DIR)


def voice_loop_available(runtime_dir: Path | None = None) -> bool:
    """``True`` quando o ``voice-loop.service`` criou o arquivo ``ready``."""
    directory = Path(runtime_dir) if runtime_dir is not None else voice_runtime_dir()
    try:
        return (directory / "ready").is_file()
    except OSError:
        return False


def _parse_bool(value: object, default: bool) -> bool:
    """Booleano de yaml: aceita ``true``/``false`` e strings equivalentes."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("0", "false", "nao", "no", "off"):
            return False
        if lowered in ("1", "true", "sim", "yes", "on"):
            return True
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _number_option(config: dict, key: str, default: float, low: float,
                   high: float) -> float:
    """Numero do yaml dentro de ``[low, high]``, ou ``default``."""
    raw = config.get(key)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return default
    return min(max(float(raw), low), high)


def command_capture_settings(config: dict) -> dict:
    """Opcoes de captura do comando, com defaults e limites seguros."""
    return {
        "enabled": _parse_bool(config.get("command_capture", True), True),
        "lead_s": _number_option(config, "command_lead_s", COMMAND_LEAD_S,
                                 0.5, 15.0),
        "silence_s": _number_option(config, "command_silence_s",
                                    COMMAND_SILENCE_S, 0.3, 5.0),
        "max_s": _number_option(config, "command_max_s", COMMAND_MAX_S,
                                1.0, 30.0),
        "min_speech_s": COMMAND_MIN_SPEECH_S,
        "pre_roll_chunks": max(1, int(round(
            COMMAND_PRE_ROLL_S * COMMAND_SAMPLE_RATE / CHUNK_SAMPLES))),
    }


def conversation_settings(config: dict) -> dict:
    """Configuracao da janela de conversa continua (sem repetir o gatilho).

    ``conversation_window: false`` desliga o modo continuo e volta ao
    comportamento de exigir a palavra-gatilho a cada comando. O tempo de
    silencio vem de ``silence_timeout_s`` (segundos).
    """
    return {
        "enabled": _parse_bool(config.get("conversation_window", True), True),
        "silence_timeout_s": _number_option(
            config, "silence_timeout_s", CONVERSATION_SILENCE_TIMEOUT_S,
            1.0, 600.0),
    }


def close_requested(runtime_dir: Path | None = None) -> bool:
    """``True`` quando o voice-loop pediu o fim da conversa (despedida)."""
    directory = Path(runtime_dir) if runtime_dir is not None else voice_runtime_dir()
    try:
        return (directory / CONVERSATION_CLOSE_NAME).is_file()
    except OSError:
        return False


def clear_close_request(runtime_dir: Path | None = None) -> None:
    """Remove o pedido de fim de conversa (consumido ou de uma sessao antiga)."""
    directory = Path(runtime_dir) if runtime_dir is not None else voice_runtime_dir()
    try:
        (directory / CONVERSATION_CLOSE_NAME).unlink()
    except OSError:
        pass


def capture_command_audio(stream, sample_rate: int = COMMAND_SAMPLE_RATE,
                          chunk_samples: int = CHUNK_SAMPLES,
                          lead_s: float = COMMAND_LEAD_S,
                          silence_s: float = COMMAND_SILENCE_S,
                          max_s: float = COMMAND_MAX_S,
                          min_speech_s: float = COMMAND_MIN_SPEECH_S,
                          pre_roll_chunks: int = 2) -> bytes | None:
    """Le o PCM s16le do ``arecord`` e devolve os bytes do comando falado.

    Espera a fala comecar (ate' ``lead_s``), guarda ``pre_roll_chunks`` blocos
    anteriores para nao cortar a primeira silaba e encerra depois de
    ``silence_s`` de silencio. ``max_s`` limita so' a gravacao (nao a espera):
    sem isso o modo conversa, que espera ate' ``silence_timeout_s`` (60 s) pela
    proxima fala, nunca chegaria a gravar dentro de ``max_s``. Devolve ``None``
    quando ninguem falou (so' o wake word ou janela vazia) ou a fala foi curta
    demais.
    """
    chunk_bytes = chunk_samples * 2
    noise: float | None = None
    speech_started = False
    speech_s = 0.0
    quiet_s = 0.0
    waited_s = 0.0
    recorded_s = 0.0
    pre_roll: list[bytes] = []
    collected: list[bytes] = []

    while waited_s < lead_s and recorded_s < max_s:
        try:
            chunk = stream.read(chunk_bytes)
        except (OSError, ValueError):
            return None
        if not chunk:
            return None
        if len(chunk) % 2:
            chunk += b"\x00"
        samples = pcm_to_floats(chunk)
        if not samples:
            continue
        duration_s = len(samples) / float(sample_rate)
        rms = math.sqrt(sum(value * value for value in samples) / len(samples))
        if noise is None:
            noise = rms
        elif rms < noise:
            noise = 0.8 * noise + 0.2 * rms
        else:
            noise = min(rms, noise * 1.02 + 1e-6)
        threshold = max(noise * 1.8, 0.012)
        speech = rms >= threshold

        if not speech_started:
            if speech:
                speech_started = True
                collected = pre_roll[-pre_roll_chunks:] + [chunk]
                speech_s = duration_s
                recorded_s = duration_s
                quiet_s = 0.0
                pre_roll = []
            else:
                pre_roll.append(chunk)
                if len(pre_roll) > pre_roll_chunks:
                    pre_roll.pop(0)
                waited_s += duration_s
            continue

        collected.append(chunk)
        recorded_s += duration_s
        if speech:
            speech_s += duration_s
            quiet_s = 0.0
        else:
            quiet_s += duration_s
            if quiet_s >= silence_s:
                if speech_s >= min_speech_s:
                    break
                # Rabicho do wake word ou estalo curto: nao e' comando.
                # Descarta e continua esperando a fala de verdade dentro do
                # mesmo prazo de lead (importante quando se fala "James",
                # espera um pouco e so' entao diz o comando).
                logger.debug("segmento curto (%.2f s) descartado na captura",
                             speech_s)
                waited_s += speech_s + quiet_s
                speech_started = False
                speech_s = 0.0
                quiet_s = 0.0
                recorded_s = 0.0
                collected = []
                pre_roll = []

    if not speech_started or speech_s < min_speech_s:
        return None
    return b"".join(collected)


def pcm16_to_wav_bytes(pcm: bytes, sample_rate: int = COMMAND_SAMPLE_RATE) -> bytes:
    """Empacota PCM s16le mono num WAV em memoria (sem tocar no disco)."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(int(sample_rate))
        handle.writeframes(pcm)
    return buffer.getvalue()


def write_command_wav(pcm: bytes, directory: Path,
                      sample_rate: int = COMMAND_SAMPLE_RATE) -> Path:
    """Grava o WAV do comando em tmpfs (``/run/wake-word``) e devolve o caminho."""
    directory.mkdir(parents=True, exist_ok=True)
    for stale in directory.glob("command-*.wav"):
        try:
            stale.unlink()
        except OSError:
            pass
    path = directory / f"command-{int(time.time() * 1000)}.wav"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(pcm16_to_wav_bytes(pcm, sample_rate))
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)
    return path


def wait_for_voice_loop(runtime_dir: Path | None = None, appear_s: float = 10.0,
                        done_s: float = 90.0) -> None:
    """Espera o loop de voz processar o comando (marcador ``request``).

    O loop cria ``/run/voice/request`` ao receber o evento e apaga quando
    termina de tocar a resposta. Esperar evita o detector capturar a propria
    fala do alto-falante. Se o marcador nao aparecer (loop fora do ar), segue.
    """
    directory = Path(runtime_dir) if runtime_dir is not None else voice_runtime_dir()
    marker = directory / "request"
    deadline = time.monotonic() + appear_s
    while time.monotonic() < deadline:
        try:
            if marker.exists():
                break
        except OSError:
            break
        time.sleep(0.05)
    else:
        logger.warning("voice loop nao assumiu o comando em %.0f s; seguindo",
                       appear_s)
        return
    deadline = time.monotonic() + done_s
    while marker.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    if marker.exists():
        logger.warning("voice loop ainda ocupado depois de %.0f s; seguindo",
                       done_s)


def _command_payload(word: str, hit: str | None, audio_path: Path | None,
                     sample_rate: int, conversation: str,
                     window_ttl_s: float | None = None) -> dict:
    """JSON publicado no FIFO para um comando (do wake word ou da janela)."""
    payload = {"event": "wake_word", "word": word,
               "ts": round(time.time(), 3), "source": "sherpa-onnx",
               "conversation": conversation}
    if hit is not None:
        payload["detected"] = hit
    if audio_path is not None:
        payload.update({
            "audio_path": str(audio_path),
            "audio_format": "wav",
            "sample_rate": sample_rate,
        })
        if window_ttl_s is not None:
            payload["window_ttl_s"] = float(window_ttl_s)
    return payload


def conversation_turn(stream, spotter, pipe: Path, word: str, settings: dict,
                      conversation: dict, runtime_dir: Path | None = None, *,
                      publish_fn=None, wait_fn=None) -> bool:
    """Um turno da janela de conversa aberta (sem palavra-gatilho).

    Le o microfone ate' ``silence_timeout_s`` esperando o proximo comando.
    Devolve ``True`` se o comando foi capturado e publicado (a janela continua
    aberta para o proximo turno) e ``False`` quando a janela deve fechar:
    silencio prolongado, voice-loop indisponivel ou despedida sinalizada pelo
    voice-loop (``/run/voice/close``).
    """
    if not voice_loop_available(runtime_dir):
        logger.warning("voice loop indisponivel; janela de conversa encerrada")
        return False
    if publish_fn is None:
        publish_fn = publish
    if wait_fn is None:
        wait_fn = wait_for_voice_loop
    started = time.monotonic()
    pcm = capture_command_audio(
        stream, sample_rate=spotter.sample_rate,
        lead_s=conversation["silence_timeout_s"],
        silence_s=settings["silence_s"], max_s=settings["max_s"],
        min_speech_s=settings["min_speech_s"],
        pre_roll_chunks=settings["pre_roll_chunks"])
    if not pcm:
        logger.info("janela de conversa encerrada por silencio (%.0f s sem fala)",
                    conversation["silence_timeout_s"])
        return False
    try:
        audio_path = write_command_wav(pcm, pipe.parent, spotter.sample_rate)
    except OSError as exc:
        logger.error("nao consegui gravar o comando: %s", exc)
        return False
    logger.info("comando da janela capturado: %.2f s -> %s",
                len(pcm) / 2.0 / spotter.sample_rate, audio_path)
    payload = _command_payload(word, None, audio_path, spotter.sample_rate,
                               "continue", conversation["silence_timeout_s"])
    publish_fn(pipe, payload)
    wait_fn(runtime_dir)
    if close_requested(runtime_dir):
        clear_close_request(runtime_dir)
        logger.info("conversa encerrada por palavra de despedida (%.1f s)",
                    time.monotonic() - started)
        return False
    return True

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# Nomes de arquivo reconhecidos por familia de modelo do sherpa-onnx.
FAMILY_FILES = (
    ("zipformer2", ("encoder.onnx", "decoder.onnx", "joiner.onnx")),
    ("zipformer", ("encoder.onnx", "decoder.onnx", "joiner.onnx")),
    ("lstm", ("encoder.onnx", "decoder.onnx", "joiner.onnx")),
    ("nemo-ctc", ("model.onnx",)),
    ("wenet-ctc", ("model.onnx",)),
)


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


# Valores aceitos pelo sherpa no `--model-type` (parse-options: so' estes
# reduzem o tempo de carga; qualquer outro faz o modelo ser lido duas vezes).
KNOWN_MODEL_TYPES = ("zipformer2", "zipformer", "lstm", "conformer", "wenet_ctc",
                     "nemo_ctc")

# Letras acentuadas que nao existem em ingles. Uma so' ja' descarta o modelo
# ingles -- e' prova, nao palpite, ao contrario da caixa das letras.
ACCENTED_LETTERS = frozenset("áàâãäéèêëíìîïóòôõöúùûüçñÁÀÂÃÄÉÈÊËÍÌÎÏÓÒÔÕÖÚÙÛÜÇÑ")

# O rotulo que descreve o modelo de gigaspeech que acompanha o projeto.
UPPERCASE_HINT = "so maiusculas (ingles, ou corpus em caixa alta)"


def declared_model_type(encoder: Path) -> str:
    """``model_type`` que o proprio ONNX declara nos metadados.

    Nao e' detalhe: o modelo de palavra-gatilho do gigaspeech declara
    ``zipformer2`` e tem entradas ``cached_nonlin_attn_*``. Passar
    ``--model-type=zipformer`` (o palpite por nome de arquivo, que nao contem
    "zipformer2") faz o sherpa usar a classe zipformer **classica**, que procura
    a chave ``attention_dims`` -- ausente no modelo -- e morre com
    "'attention_dims' does not exist in the metadata". Foi esse o erro que
    apareceu no servidor real.
    """
    if read_metadata_file is None:  # pragma: no cover
        return "zipformer"
    try:
        metadata = read_metadata_file(encoder)
    except (OSError, ValueError) as exc:
        logger.debug("%s: metadados ilegiveis (%s)", encoder, exc)
        return "zipformer"
    declared = str(metadata.get("model_type") or "").strip().lower()
    if declared in KNOWN_MODEL_TYPES:
        return declared
    if declared:
        logger.warning("%s declara model_type=%r, que o sherpa nao aceita; "
                       "usando 'zipformer'", encoder.name, declared)
    return "zipformer"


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
        family = declared_model_type(onnx_sets["encoder"])
        return family, {name: path for name, path in onnx_sets.items() if path}, tokens

    model = pick("model") or pick("model.onnx".replace(".onnx", ""))
    if model is not None:
        return "nemo-ctc", {"model": model}, tokens

    names = ", ".join(sorted(path.name for path in files))
    raise ConfigurationError(
        f"{model_dir}: nao reconheci o modelo. Esperado encoder/decoder/joiner "
        f"(zipformer, lstm) ou model.onnx (nemo-ctc). Encontrado: {names}")


def load_vocabulary(tokens_path: Path) -> dict[str, int]:
    """Le o ``tokens.txt`` do sherpa (``token id`` por linha)."""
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
    return vocabulary


def _case_variants(word: str) -> list[str]:
    """Formas da palavra a tentar, na ordem. O vocabulario e' que decide.

    O modelo de gigaspeech, por exemplo, so' tem maiusculas (``S``, ``T``,
    ``\u2581THE``): procurar ``assistente`` em minusculas nunca casa, e o
    detector acaba com "Cannot find ID for token s".
    """
    variants = [word.lower(), word.upper()]
    if word[:1]:
        variants.append(word[:1].upper() + word[1:].lower())
    seen: list[str] = []
    for variant in variants:
        if variant not in seen:
            seen.append(variant)
    return seen


def build_keyword_line(word: str, tokens_path: Path) -> str:
    """Converte a palavra para o formato do ``--keywords-file``.

    O spotter espera os tokens separados por espaco, nao a palavra. A
    segmentacao vem do ``bpe.model`` que acompanha o modelo acustico, porque e'
    ele que define o caminho que o modelo aprendeu (ver `sp_unigram`). Sem esse
    arquivo cai para um guloso, que serve mas pode errar.

    Levanta ``ConfigurationError`` quando o vocabulario nao cobre a palavra:
    melhor falhar dizendo o que falta do que subir um detector que nunca
    dispara.
    """
    words = str(word).split()
    if not words:
        raise ConfigurationError("palavra-gatilho vazia")
    vocabulary = load_vocabulary(tokens_path)

    encoder = _sp_encoder(tokens_path)
    if encoder is not None:
        tokens = _encode_with_encoder(encoder, words, vocabulary)
        logger.info("palavra %r segmentada em %d token(s): %s", word,
                    len(tokens), " ".join(tokens))
        return " ".join(tokens)

    return _greedy_keyword_line(words, vocabulary, tokens_path)


def _sp_encoder(tokens_path: Path):
    """Tokenizador do SentencePiece ao lado do ``tokens.txt``, se existir."""
    model_file = find_model_file(Path(tokens_path).parent)
    if model_file is None:
        return None
    try:
        return UnigramEncoder(model_file)
    except TokenizerError as exc:
        logger.warning("%s; usando segmentacao gulosa", exc)
        return None


def _encode_with_encoder(encoder: "UnigramEncoder", words: list[str],
                         vocabulary: dict[str, int]) -> list[str]:
    """Melhor segmentacao entre as variantes de caixa da palavra.

    O SentencePiece nao adivinha caixa: o modelo de gigaspeech so' tem
    maiusculas, o pt-BR so' minusculas. A variante escolhida e' a de maior
    pontuacao -- e, se alguma cair fora do ``tokens.txt``, ela e' descartada.
    """
    best: tuple[float, list[str]] | None = None
    for variant in _case_variants(" ".join(words)):
        tokens = encode_words(encoder, variant.split())
        if not all(token in vocabulary for token in tokens):
            continue
        score = sum(encoder.scores.get(token, encoder.min_score - UNK_PENALTY)
                    for token in tokens)
        if best is None or score > best[0]:
            best = (score, tokens)
    if best is None:
        missing = sorted({char for char in " ".join(words)
                          if char.upper() not in vocabulary
                          and char.lower() not in vocabulary})
        detail = f" (sem token para: {', '.join(missing)})" if missing else ""
        raise ConfigurationError(
            f"o vocabulario de {', '.join(words)!r} nao cobre a palavra{detail}. "
            "Os modelos de palavra-gatilho em ingles/chines trazem poucas "
            "letras -- use uma palavra que exista no modelo ou preencha "
            "'tokens:' em config/wake_word.yaml com uma sequencia a mao")
    return best[1]


def _greedy_keyword_line(words: list[str], vocabulary: dict[str, int],
                         tokens_path: Path) -> str:
    """Segmentacao de reserva, sem o ``bpe.model``: maior pedaco que exista."""
    symbol = "\u2581"
    for variant in _case_variants(" ".join(words)):
        pieces = _split_into_tokens(symbol + symbol.join(variant.split()),
                                    vocabulary)
        if pieces is not None:
            logger.info("segmentacao gulosa (sem bpe.model): %s",
                        " ".join(pieces))
            return " ".join(pieces)
    raise ConfigurationError(
        f"o vocabulario de {tokens_path.name} nao permite escrever "
        f"{' '.join(words)!r}. Copie o bpe.model junto do modelo acustico "
        "para a segmentacao sair igual a do treino, ou preencha 'tokens:' em "
        "config/wake_word.yaml")


def _split_into_tokens(text: str, vocabulary: dict[str, int]) -> list[str] | None:
    """Divide ``text`` em tokens do vocabulario; ``None`` se algum faltar.

    Do maior pedaco para o menor, para aproveitar palavras inteiras do
    vocabulario quando existirem.
    """
    pieces: list[str] = []
    index = 0
    while index < len(text):
        matched = ""
        for size in range(len(text) - index, 0, -1):
            candidate = text[index:index + size]
            if candidate in vocabulary:
                matched = candidate
                break
        if not matched:
            return None
        pieces.append(matched)
        index += len(matched)
    return pieces


def keywords_path(output_pipe: Path) -> Path:
    """Onde gravar o ``keywords.txt`` gerado sem depender do runtime dir.

    Com o servico rodando, ``/run/wake-word`` existe (``RuntimeDirectory=``) e
    e' gravavel pelo ``hub``. Fora do servico (``--check-only`` ou
    ``--input-wav`` com o ``wake-word.service`` parado) ``/run/wake-word`` nao
    existe e ``/run`` nao e' gravavel: gravar la' dava ``PermissionError`` e o
    comando de diagnostico do tutorial morria com traceback. Cai para
    ``/var/cache/wake-word`` e depois para ``/tmp``.
    """
    candidates = [output_pipe.parent, Path("/var/cache/wake-word"),
                  Path("/tmp") / f"james-wake-word-{os.getuid()}"]
    for directory in candidates:
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        if os.access(directory, os.W_OK):
            return directory / "keywords.txt"
    return candidates[-1] / "keywords.txt"


def write_keywords_file(destination: Path, line: str, score: float,
                        keyword: str, threshold: float = 0.25) -> Path:
    """Grava o arquivo de palavras-chave no formato do sherpa.

    Formato, lido em `utils.cc` (EncodeBase) da versao 1.12.15::

        <token> <token> ... :<boost> #<limiar> @<frase original>

    O `#` e' o **limiar** e o `@` e' a frase -- nao sao rotulos livres. Um
    ``#assistente`` faz o `std::stof("assistente")` do sherpa lancar
    ``std::invalid_argument`` e o processo morre com "terminate called ... stof".
    Foi exatamente o que aconteceu no servidor real.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    # A frase depois do `@` e' lida como UM campo separado por espaco: com
    # "light up" o sherpa acha que `up` e' um token, imprime "Cannot find ID for
    # token up" e aborta o start. O espaco vira `_`, como no modelo oficial.
    label = "_".join(str(keyword).split()) or "wake"
    content = f"{line} :{score:g} #{threshold:g} @{label}\n"
    tmp = destination.with_name(destination.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, destination)
    return destination


# ------------------------------ captura -----------------------------------


DEVICE_NODE_GLOB = "/dev/snd/pcmC*D*c"


def find_capture_device() -> str | None:
    """Primeiro dispositivo de captura do ALSA, no formato ``plughw:C,D``.

    Descoberto pelos nos em /dev/snd porque /proc/asound nem sempre expoe
    ``pcm*c`` (no servidor real o cartao aparece, os PCMs nao). Usa ``plughw``
    e nunca ``hw``: a placa desta maquina (ALC662) so' aceita 2 canais, e o
    detector precisa de 1. Com ``hw`` vem "Channels count non available"; com
    ``plughw`` a conversao de canais e de taxa fica com o proprio alsa.
    """
    try:
        nodes = sorted(glob.glob(DEVICE_NODE_GLOB))
    except OSError:
        return None
    for node in nodes:
        match = re.search(r"pcmC(\d+)D(\d+)c$", node)
        if match:
            return f"plughw:{match.group(1)},{match.group(2)}"
    return None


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
        if not device:
            device = find_capture_device() or ""
        if device:
            command[2:2] = ["-D", device]
        return command
    raise ConfigurationError(
        "nem pw-cat nem arecord estao instalados; o detector precisa de um "
        "deles para ler o microfone (instale o componente 'audio' no painel "
        "ou use o pacote pipewire)")


# ---------------------- detector pela API C -------------------------------


class SpotterError(Exception):
    """Falha ao carregar a biblioteca ou criar o detector."""


def capi_path() -> str:
    """Caminho da biblioteca com a API C do sherpa-onnx."""
    for candidate in CAPI_LIBS:
        if Path(candidate).is_file():
            return candidate
    raise SpotterError(
        "libsherpa-onnx-c-api.so nao encontrada em "
        f"{Path(CAPI_LIBS[0]).parent}; instale o componente 'wakeword' "
        "(aba Voz e componentes do painel)")


def _load_ctypes() -> object:
    """Importa ctypes so' quando o detector e' usado (--help nao precisa)."""
    try:
        import ctypes
    except ImportError as exc:  # pragma: no cover - ctypes e' da stdlib
        raise SpotterError(f"ctypes indisponivel: {exc}") from exc
    return ctypes


def build_structs(ctypes: object) -> dict:
    """Estruturas do ``c-api.h`` da versao 1.12.15 (a mesma do pacote).

    A ordem dos campos importa: um campo trocado de lugar aqui vira leitura de
    ponteiro invalido dentro do C, ou seja, segfault. Conferido contra
    https://raw.githubusercontent.com/k2-fsa/sherpa-onnx/v1.12.15/sherpa-onnx/c-api/c-api.h
    """
    c_char_p, c_int32, c_float = ctypes.c_char_p, ctypes.c_int32, ctypes.c_float

    class Transducer(ctypes.Structure):
        _fields_ = [("encoder", c_char_p), ("decoder", c_char_p),
                    ("joiner", c_char_p)]

    class Paraformer(ctypes.Structure):
        _fields_ = [("encoder", c_char_p), ("decoder", c_char_p)]

    class Zipformer2Ctc(ctypes.Structure):
        _fields_ = [("model", c_char_p)]

    class NemoCtc(ctypes.Structure):
        _fields_ = [("model", c_char_p)]

    class ToneCtc(ctypes.Structure):
        _fields_ = [("model", c_char_p)]

    class OnlineModelConfig(ctypes.Structure):
        _fields_ = [
            ("transducer", Transducer),
            ("paraformer", Paraformer),
            ("zipformer2_ctc", Zipformer2Ctc),
            ("tokens", c_char_p),
            ("num_threads", c_int32),
            ("provider", c_char_p),
            ("debug", c_int32),
            ("model_type", c_char_p),
            ("modeling_unit", c_char_p),
            ("bpe_vocab", c_char_p),
            ("tokens_buf", c_char_p),
            ("tokens_buf_size", c_int32),
            ("nemo_ctc", NemoCtc),
            ("t_one_ctc", ToneCtc),
        ]

    class FeatureConfig(ctypes.Structure):
        _fields_ = [("sample_rate", c_int32), ("feature_dim", c_int32)]

    class KeywordSpotterConfig(ctypes.Structure):
        _fields_ = [
            ("feat_config", FeatureConfig),
            ("model_config", OnlineModelConfig),
            ("max_active_paths", c_int32),
            ("num_trailing_blanks", c_int32),
            ("keywords_score", c_float),
            ("keywords_threshold", c_float),
            ("keywords_file", c_char_p),
            ("keywords_buf", c_char_p),
            ("keywords_buf_size", c_int32),
        ]

    return {"Transducer": Transducer, "OnlineModelConfig": OnlineModelConfig,
            "FeatureConfig": FeatureConfig,
            "KeywordSpotterConfig": KeywordSpotterConfig}


class KeywordSpotter:
    """Detector de palavra-gatilho em fluxo, via API C do sherpa-onnx."""

    def __init__(self, library: str, parts: dict, tokens: Path, keywords: Path,
                 threshold: float, model_type: str | None = None,
                 threads: int = 2, sample_rate: int = 16000,
                 feature_dim: int = 80, score: float = 1.5) -> None:
        ctypes = _load_ctypes()
        self._ctypes = ctypes
        self._structs = build_structs(ctypes)
        try:
            self._lib = ctypes.CDLL(library)
        except OSError as exc:
            raise SpotterError(f"{library}: {exc}") from exc
        self._bind()

        model = self._structs["OnlineModelConfig"]()
        if "encoder" in parts:
            model.transducer.encoder = str(parts["encoder"]).encode()
            model.transducer.decoder = str(parts["decoder"]).encode()
            model.transducer.joiner = str(parts["joiner"]).encode()
        elif "model" in parts:
            model.zipformer2_ctc.model = str(parts["model"]).encode()
        else:
            raise SpotterError("modelo sem encoder/decoder/joiner nem model.onnx")
        model.tokens = str(tokens).encode()
        model.num_threads = int(threads)
        model.provider = b"cpu"
        model.debug = 0
        model.model_type = (model_type or "").encode()

        self._config = self._structs["KeywordSpotterConfig"]()
        self._config.feat_config.sample_rate = int(sample_rate)
        self._config.feat_config.feature_dim = int(feature_dim)
        self._config.model_config = model
        self._config.max_active_paths = 4
        self._config.num_trailing_blanks = 1
        self._config.keywords_score = float(score)
        self._config.keywords_threshold = float(threshold)
        self._config.keywords_file = str(keywords).encode()
        self._config.keywords_buf = None
        self._config.keywords_buf_size = 0

        self._spotter = self._lib.SherpaOnnxCreateKeywordSpotter(
            self._ctypes.byref(self._config))
        if not self._spotter:
            raise SpotterError(
                f"o sherpa-onnx nao conseguiu criar o detector com {keywords}; "
                "veja o modelo e o arquivo de palavras-chave")
        self._stream = self._lib.SherpaOnnxCreateKeywordStream(self._spotter)
        if not self._stream:
            self._lib.SherpaOnnxDestroyKeywordSpotter(self._spotter)
            self._spotter = None
            raise SpotterError("nao consegui criar o fluxo de audio do detector")
        self.sample_rate = int(sample_rate)

    def _bind(self) -> None:
        lib, ctypes = self._lib, self._ctypes
        lib.SherpaOnnxCreateKeywordSpotter.restype = ctypes.c_void_p
        lib.SherpaOnnxCreateKeywordSpotter.argtypes = [ctypes.c_void_p]
        lib.SherpaOnnxDestroyKeywordSpotter.argtypes = [ctypes.c_void_p]
        lib.SherpaOnnxCreateKeywordStream.restype = ctypes.c_void_p
        lib.SherpaOnnxCreateKeywordStream.argtypes = [ctypes.c_void_p]
        lib.SherpaOnnxDestroyOnlineStream.argtypes = [ctypes.c_void_p]
        lib.SherpaOnnxOnlineStreamAcceptWaveform.argtypes = [
            ctypes.c_void_p, ctypes.c_int32,
            ctypes.POINTER(ctypes.c_float), ctypes.c_int32]
        lib.SherpaOnnxIsKeywordStreamReady.restype = ctypes.c_int32
        lib.SherpaOnnxIsKeywordStreamReady.argtypes = [ctypes.c_void_p,
                                                       ctypes.c_void_p]
        lib.SherpaOnnxDecodeKeywordStream.argtypes = [ctypes.c_void_p,
                                                      ctypes.c_void_p]
        lib.SherpaOnnxResetKeywordStream.argtypes = [ctypes.c_void_p,
                                                     ctypes.c_void_p]
        lib.SherpaOnnxGetKeywordResultAsJson.restype = ctypes.c_void_p
        lib.SherpaOnnxGetKeywordResultAsJson.argtypes = [ctypes.c_void_p,
                                                         ctypes.c_void_p]
        lib.SherpaOnnxFreeKeywordResultJson.argtypes = [ctypes.c_void_p]

    def feed(self, samples: list[float]) -> str | None:
        """Entrega amostras ([-1, 1]) e devolve a palavra detectada, ou None."""
        ctypes = self._ctypes
        buffer = (ctypes.c_float * len(samples))(*samples)
        self._lib.SherpaOnnxOnlineStreamAcceptWaveform(
            self._stream, self.sample_rate, buffer, len(samples))
        keyword = None
        while self._lib.SherpaOnnxIsKeywordStreamReady(self._spotter,
                                                       self._stream):
            self._lib.SherpaOnnxDecodeKeywordStream(self._spotter, self._stream)
            payload = self._lib.SherpaOnnxGetKeywordResultAsJson(
                self._spotter, self._stream)
            if not payload:
                continue
            try:
                text = ctypes.string_at(payload).decode("utf-8", "replace")
                hit = str(json.loads(text).get("keyword") or "").strip()
            except ValueError:
                hit = ""
            finally:
                self._lib.SherpaOnnxFreeKeywordResultJson(payload)
            if hit:
                keyword = hit
                # Reset SO' depois de uma deteccao, como no exemplo oficial
                # (keyword-spotter.cc). Zerar o decodificador a cada bloco
                # descarta o caminho parcial e a palavra nunca fecha -- foi o
                # que fez o detector processar audio correto sem detectar nada.
                self._lib.SherpaOnnxResetKeywordStream(self._spotter,
                                                       self._stream)
        return keyword

    def reset(self) -> None:
        """Zera o estado do fluxo (hipoteses, contexto e encoder).

        O reset interno do sherpa-onnx so' acontece depois de 1,5 s seguidos
        de tokens blank. Com ruido de fundo o modelo emite tokens espurios e o
        estado nunca zera: medido nesta maquina, o mesmo "james" que dispara
        num trecho de 6 s nao disparava no meio de uma gravacao de 90 s. Quem
        chama decide quando resetar (ver :class:`SilenceReset`).
        """
        if getattr(self, "_spotter", None) and getattr(self, "_stream", None):
            self._lib.SherpaOnnxResetKeywordStream(self._spotter, self._stream)

    def close(self) -> None:
        """Libera o fluxo e o detector (idempotente)."""
        if getattr(self, "_stream", None):
            self._lib.SherpaOnnxDestroyOnlineStream(self._stream)
            self._stream = None
        if getattr(self, "_spotter", None):
            self._lib.SherpaOnnxDestroyKeywordSpotter(self._spotter)
            self._spotter = None

    def __enter__(self) -> "KeywordSpotter":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class SilenceReset:
    """Decide quando reiniciar o fluxo depois de silencio prolongado.

    O reset interno do sherpa-onnx so' acontece depois de 1,5 s de tokens
    blank seguidos. Com ruido de fundo o modelo emite tokens espurios de vez
    em quando e o estado do decodificador acumula segundos de audio; medido
    na maquina real, o mesmo "james" que dispara num trecho isolado de 6 s
    nao disparava no meio de uma gravacao de 90 s. Reiniciar o fluxo quando o
    nivel fica abaixo do piso de ruido por 1,5 s devolve o detector ao estado
    limpo sem cortar fala em andamento.

    O piso de ruido e' adaptativo: cai rapido quando o ambiente fica mais
    quieto e sobe devagar quando aparece fala, para nao confundir a propria
    palavra com silencio.
    """

    def __init__(self, quiet_s: float = SILENCE_RESET_S,
                 factor: float = 2.5, floor: float = SILENCE_FLOOR) -> None:
        self.quiet_s = float(quiet_s)
        self.factor = float(factor)
        self.floor = float(floor)
        self._noise: float | None = None
        self._quiet = 0.0

    @property
    def noise_floor(self) -> float:
        """Piso de ruido estimado (RMS em [-1, 1]); 0 antes do primeiro bloco."""
        return self._noise if self._noise is not None else 0.0

    def feed(self, samples: list[float], duration_s: float) -> bool:
        """Recebe um bloco; devolve ``True`` quando o fluxo deve ser reiniciado."""
        if not samples:
            return False
        rms = math.sqrt(sum(value * value for value in samples) / len(samples))
        if self._noise is None:
            self._noise = rms
        elif rms < self._noise:
            self._noise = 0.8 * self._noise + 0.2 * rms
        else:
            self._noise = min(rms, self._noise * 1.02 + 1e-6)
        if rms < max(self._noise * self.factor, self.floor):
            self._quiet += float(duration_s)
            if self._quiet >= self.quiet_s:
                self._quiet = 0.0
                return True
        else:
            self._quiet = 0.0
        return False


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
    """Garante que o FIFO existe (o systemd usa RuntimeDirectory; openrc nao).

    Fora do servico (``--input-wav`` com o ``wake-word.service`` parado) o
    diretorio ``/run/wake-word`` nao existe e ``/run`` nao e' gravavel pelo
    ``hub``; nesse caso o FIFO vai para um diretorio em ``/tmp``. O evento de
    diagnostico e' opcional (ninguem le), mas o comando nao pode morrer com
    traceback.
    """
    candidates = [pipe_path]
    fallback = Path("/tmp") / f"james-wake-word-{os.getuid()}" / pipe_path.name
    if fallback != pipe_path:
        candidates.append(fallback)
    last_error: OSError | None = None
    for candidate in candidates:
        try:
            candidate.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            last_error = exc
            continue
        if not os.access(candidate.parent, os.W_OK):
            last_error = OSError(f"{candidate.parent}: sem permissao de escrita")
            continue
        if not candidate.exists():
            try:
                os.mkfifo(candidate, 0o660)
                logger.info("FIFO criado em %s", candidate)
            except OSError as exc:
                last_error = exc
                continue
        return candidate
    raise ConfigurationError(f"nao consegui criar {pipe_path}: {last_error}") from None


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
    parser.add_argument("--input-wav", default=None,
                        help="em vez do microfone, le um WAV (diagnostico: "
                             "confirma se o modelo ouve a palavra)")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(argv)


# De quanto em quanto tempo tentar de novo quando falta o utilitario de captura.
CAPTURE_RETRY_S = 60.0


def vocabulary_hint(tokens_path: Path) -> str:
    """Diz, pelo vocabulario, para que lingua o modelo parece ter sido treinado.

    Nao ha' metadado de idioma no ONNX, entao isto e' um palpite -- e um palpite
    que precisa saber onde esta' chutando. Acento e' prova: ``\u00c3`` e ``\u00c7``
    nao existem em vocabulario ingles, portanto um unico pedaco acentuado ja'
    decide que o modelo nao e' ingles. Caixa, por outro lado, **nao** decide
    nada: um corpus Kaldi em pt-BR costuma vir todo em maiuscula (``A\u00c7\u00c3O``,
    ``ASSISTENTE``), identico ao de gigaspeech. Rotular caixa alta como "ingles"
    faria o operador cacar um problema que nao existe.
    """
    try:
        vocabulary = load_vocabulary(tokens_path)
    except ConfigurationError:
        return "desconhecido"
    if any(ch in ACCENTED_LETTERS for token in vocabulary for ch in token):
        return "com acentos (nao-ingles)"
    letters = [token for token in vocabulary if len(token) == 1 and token.isalpha()]
    if not letters:
        return "desconhecido"
    upper = sum(1 for token in letters if token.isupper())
    lower = sum(1 for token in letters if token.islower())
    if upper and not lower:
        # Ingles e um corpus em caixa alta sao indistinguiveis por aqui.
        return "so maiusculas (ingles, ou corpus em caixa alta)"
    if lower and not upper:
        return "minusculas (sem acentos)"
    return "misto"


def looks_english(vocabulary_hint_text: str) -> bool:
    """O palpite e' compativel com um modelo ingles?

    Existe para o aviso de palavra estrangeira saber quando calar a boca: um
    vocabulario com acentos nunca e' ingles, entao avisar ali seria ruido.
    """
    return vocabulary_hint_text == UPPERCASE_HINT


def warn_if_word_foreign(tokens_path: Path, word: str, explicit: str) -> None:
    """Avisa quando a palavra tem som que o modelo provavelmente nao aprendeu.

    Medido no servidor real com o modelo de gigaspeech: "light up", "hello
    world" e "assistant" (audio sintetizado) disparam; a palavra portuguesa
    "assistente" no mesmo audio nao dispara em nenhum limiar. O vocabulario do
    modelo e' ingles e a sequencia de fonemas nao existe nele -- nao ha'
    ajuste de limiar que resolva.
    """
    hint = vocabulary_hint(tokens_path)
    logger.info("vocabulario: %s", hint)
    if explicit:
        return
    if not looks_english(hint):
        return
    logger.warning(
        "o modelo tem vocabulario em ingles e a palavra %r foi montada com os "
        "tokens desse vocabulario. Se ela nao for inglesa (ex.: 'assistente'), "
        "o detector provavelmente nao vai disparar -- medido: 'assistente' em "
        "pt-BR nao dispara em limiar nenhum. Opcoes: usar uma palavra inglesa "
        "(ex.: 'james', 'assistant', 'light up'), preencher 'tokens:' em "
        "config/wake_word.yaml, ou copiar para /models/wakeword um modelo "
        "treinado na lingua da palavra. Se o modelo ja' for em portugues, "
        "treinado com transcricoes em caixa alta e sem acento, ignore este "
        "aviso", word)


def wait_for_capture(config: dict, retry_s: float = CAPTURE_RETRY_S) -> list[str]:
    """Espera aparecer um utilitario de captura em vez de sair com erro.

    Numa maquina cujo pacote de audio ainda nao foi instalado, sair faria o
    openrc/systemd reiniciar em laco a cada 5 s -- e' exatamente o que
    aconteceu no servidor real: 5 linhas de erro por minuto, para sempre.
    Ficar esperando mantem o servico vivo e pronto para o dia em que o
    pacote aparecer, sem inundar o log: o aviso sai uma vez e depois a cada
    10 minutos.
    """
    announced = -1.0
    while True:
        try:
            return audio_command(config)
        except ConfigurationError as exc:
            now = time.monotonic()
            if announced < 0 or now - announced >= 600:
                logger.error("%s; tentando de novo a cada %.0f s", exc, retry_s)
                announced = now
            time.sleep(retry_s)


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

        explicit = str(config.get("tokens") or "").strip()
        if explicit:
            # Sequencia escolhida a mao: o operador pode aproximar a pronuncia
            # quando a palavra nao e' da lingua do modelo acustico.
            line, source = explicit, "tokens do yaml"
        else:
            line, source = build_keyword_line(word, tokens), "palavra do yaml"
        raw_score = config.get("score")
        score = float(raw_score) if isinstance(raw_score, (int, float)) else 1.5
        keywords = write_keywords_file(
            keywords_path(Path(args.output_pipe)), line, score, word,
            sensitivity)
        logger.info("palavra-gatilho: %r (%s) | familia: %s | limiar: %.2f",
                    word, source, family, sensitivity)
        library = capi_path()
    except ConfigurationError as exc:
        logger.error("%s", exc)
        return 2
    except SpotterError as exc:
        logger.error("%s", exc)
        return 2

    try:
        # `family` ja' e' o `model_type` declarado pelo proprio modelo.
        spotter = KeywordSpotter(library, parts, tokens, keywords, sensitivity,
                                 family)
    except SpotterError as exc:
        logger.error("%s", exc)
        return 2

    try:
        if args.check_only:
            logger.info("configuracao valida (--check-only)")
            logger.info("detector: %s (biblioteca %s)", family, library)
            warn_if_word_foreign(tokens, word, explicit)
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

        try:
            pipe = ensure_pipe(Path(args.output_pipe))
        except ConfigurationError as exc:
            logger.error("%s", exc)
            return 2
        if args.input_wav:
            return listen_wav(spotter, Path(args.input_wav), pipe, word)
        try:
            capture = wait_for_capture(config)
        except KeyboardInterrupt:
            logger.info("interrompido")
            return 0
        logger.info("captura: %s", " ".join(capture))
        return listen(spotter, capture, pipe, word, config)
    finally:
        spotter.close()


def pcm_to_floats(chunk: bytes) -> list[float]:
    """Converte s16le mono do microfone para o [-1, 1] que o sherpa espera."""
    import array
    samples = array.array("h")
    usable = len(chunk) - (len(chunk) % 2)
    if usable:
        samples.frombytes(chunk[:usable])
    return [value / 32768.0 for value in samples]


def resample(samples: list[float], source_rate: int,
             target_rate: int) -> list[float]:
    """Reamostra por interpolacao linear -- suficiente para diagnostico."""
    if source_rate == target_rate or not samples:
        return samples
    ratio = target_rate / float(source_rate)
    total = int(len(samples) * ratio)
    last = len(samples) - 1
    out: list[float] = []
    for index in range(total):
        position = index / ratio
        left = int(position)
        if left >= last:
            out.append(samples[last])
            continue
        fraction = position - left
        out.append(samples[left] * (1.0 - fraction) + samples[left + 1] * fraction)
    return out


def read_wav_samples(path: Path) -> tuple[list[float], int]:
    """Le um WAV PCM 16 bits e devolve (amostras em [-1, 1], taxa)."""
    import wave
    with wave.open(str(path), "rb") as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        raw = handle.readframes(handle.getnframes())
    if width != 2:
        raise ConfigurationError(
            f"{path}: esperado PCM 16 bits, encontrado {width * 8} bits")
    import array
    samples = array.array("h")
    samples.frombytes(raw[:len(raw) - (len(raw) % 2)])
    return [value / 32768.0 for value in samples], rate


def listen_wav(spotter: "KeywordSpotter", path: Path, pipe: Path,
               word: str) -> int:
    """Processa um WAV inteiro e publica o evento -- diagnostico.

    Serve para responder a pergunta que o operador realmente faz ("o detector
    esta' ouvindo?"): grava-se a palavra num arquivo e passa-se aqui. Sem isso
    o unico jeito de testar seria ficar falando na frente da maquina.
    """
    samples, rate = read_wav_samples(path)
    if rate != spotter.sample_rate:
        # Sem reamostrar, um WAV de 24 kHz era lido como se fosse 16 kHz: o
        # audio toca 1,5x mais devagar e a deteccao falha por um motivo que nao
        # tem nada a ver com o modelo.
        logger.info("%s: %d Hz -> %d Hz (reamostrado)", path, rate,
                    spotter.sample_rate)
        samples = resample(samples, rate, spotter.sample_rate)
    hits = 0
    resetter = SilenceReset()
    started = time.monotonic()
    for offset in range(0, len(samples), CHUNK_SAMPLES):
        chunk = samples[offset:offset + CHUNK_SAMPLES]
        hit = spotter.feed(chunk)
        if hit:
            hits += 1
            logger.info("palavra detectada aos %.2f s (%r)",
                        offset / spotter.sample_rate, hit)
            publish(pipe, {"event": "wake_word", "word": word, "detected": hit,
                           "ts": round(time.time(), 3), "source": "sherpa-onnx"})
        elif resetter.feed(chunk, len(chunk) / spotter.sample_rate):
            spotter.reset()
    elapsed = time.monotonic() - started
    duration = len(samples) / spotter.sample_rate if spotter.sample_rate else 0
    logger.info("%s: %.2f s de audio, %d deteccao(oes), %.2f s de CPU, RTF %.3f",
                path, duration, hits, elapsed, (elapsed / duration) if duration else 0)
    return 0 if hits else 3


def listen(spotter: "KeywordSpotter", capture: list[str], pipe: Path,
           word: str, config: dict | None = None) -> int:
    """Le o microfone continuamente e publica um evento a cada deteccao.

    O ``arecord`` e' reiniciado quando morre (microfone ocupado no boot, placa
    que reaparece no meio da noite) em vez de derrubar o servico. Depois de
    cada deteccao, se o ``voice-loop.service`` estiver ativo, o mesmo fluxo
    grava o comando falado e o evento leva ``audio_path`` (ver
    :func:`capture_command_audio`).

    Com ``conversation_window`` habilitado (padrao), depois do primeiro
    comando a janela de conversa fica aberta: apos a resposta do assistente o
    detector volta a escutar sozinho, sem exigir a palavra-gatilho de novo, e
    fecha quando passa ``silence_timeout_s`` sem fala ou quando o voice-loop
    sinaliza despedida (``/run/voice/close``).
    """
    bytes_per_chunk = CHUNK_SAMPLES * 2
    settings = command_capture_settings(config or {})
    conversation = conversation_settings(config or {})
    runtime_dir = voice_runtime_dir()
    window_open = False
    clear_close_request(runtime_dir)
    while True:
        spotter.reset()
        resetter = SilenceReset()
        restart_delay = CAPTURE_RETRY_S
        process = subprocess.Popen(capture, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
        logger.info("captura: pid %d", process.pid)
        try:
            assert process.stdout is not None
            if window_open:
                # Modo conversa: sem palavra-gatilho. O `arecord` e' reiniciado
                # a cada turno para descartar o audio da resposta que ficou no
                # cano enquanto o alto-falante toca.
                window_open = conversation_turn(
                    process.stdout, spotter, pipe, word, settings,
                    conversation, runtime_dir)
                restart_delay = 0.2
            else:
                while True:
                    chunk = process.stdout.read(bytes_per_chunk)
                    if not chunk:
                        break
                    samples = pcm_to_floats(chunk)
                    hit = spotter.feed(samples)
                    if hit:
                        audio_path: Path | None = None
                        if settings["enabled"] and voice_loop_available(runtime_dir):
                            logger.info("palavra-gatilho detectada (%r); "
                                        "capturando o comando", hit)
                            try:
                                pcm = capture_command_audio(
                                    process.stdout,
                                    sample_rate=spotter.sample_rate,
                                    lead_s=settings["lead_s"],
                                    silence_s=settings["silence_s"],
                                    max_s=settings["max_s"],
                                    min_speech_s=settings["min_speech_s"],
                                    pre_roll_chunks=settings["pre_roll_chunks"])
                            except Exception:  # noqa: BLE001 - nunca derrubar o servico
                                logger.exception("falha ao capturar o comando")
                                pcm = None
                            if pcm:
                                try:
                                    audio_path = write_command_wav(
                                        pcm, pipe.parent, spotter.sample_rate)
                                    logger.info("comando capturado: %.2f s -> %s",
                                                len(pcm) / 2.0 / spotter.sample_rate,
                                                audio_path)
                                except OSError as exc:
                                    logger.error("nao consegui gravar o comando: %s", exc)
                            else:
                                logger.info("nenhum comando falado depois da palavra-gatilho")
                        payload = _command_payload(
                            word, hit, audio_path, spotter.sample_rate,
                            "start", conversation["silence_timeout_s"])
                        publish(pipe, payload)
                        logger.info("palavra-gatilho detectada (%r)", hit)
                        if audio_path is not None:
                            wait_for_voice_loop(runtime_dir)
                            if close_requested(runtime_dir):
                                clear_close_request(runtime_dir)
                                logger.info("conversa encerrada na primeira fala")
                                window_open = False
                            else:
                                window_open = bool(conversation["enabled"])
                                if window_open:
                                    logger.info(
                                        "janela de conversa aberta: sem palavra-gatilho "
                                        "por ate' %.0f s de silencio",
                                        conversation["silence_timeout_s"])
                            # A resposta tocando no alto-falante e o audio que
                            # ficou no cano do arecord nao podem entrar no
                            # detector: reinicia a captura imediatamente.
                            restart_delay = 0.2
                            break
                    elif resetter.feed(samples, len(samples) / spotter.sample_rate):
                        logger.debug("silencio prolongado; fluxo do detector reiniciado")
                        spotter.reset()
        except KeyboardInterrupt:
            logger.info("interrompido")
            return 0
        finally:
            # Fechar o cano antes de terminar: se o arecord ficou bloqueado
            # escrevendo enquanto o detector esperava o voice-loop, o EPIPE
            # faz ele sair na hora -- sem os 5 s do wait(timeout=5).
            try:
                if process.stdout is not None:
                    process.stdout.close()
            except OSError:
                pass
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
            if process.stderr is not None:
                try:
                    detail = process.stderr.read().decode("utf-8", "replace").strip()
                except (OSError, ValueError):
                    detail = ""
                if detail:
                    logger.error("captura terminou: %s", detail.splitlines()[-1])
        if restart_delay >= 1.0:
            logger.warning("a captura parou; reiniciando em %.0f s", restart_delay)
        else:
            logger.debug("reiniciando a captura apos o comando")
        time.sleep(restart_delay)


if __name__ == "__main__":
    sys.exit(main())
