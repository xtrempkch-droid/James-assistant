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
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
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
        "o modelo tem vocabulario em ingles e a palavra %r nao e' inglesa: "
        "ela foi escrita letra a letra, e o detector provavelmente nao vai "
        "disparar (medido: 'assistente' em pt-BR nao dispara). Opcoes: usar "
        "uma palavra em ingles, preencher 'tokens:' em config/wake_word.yaml, "
        "ou copiar para /models/wakeword um modelo treinado na lingua da "
        "palavra. Se o modelo ja' for em portugues, treinado com transcricoes "
        "em caixa alta e sem acento, ignore este aviso", word)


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
            Path(args.output_pipe).parent / "keywords.txt", line, score, word,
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

        pipe = ensure_pipe(Path(args.output_pipe))
        if args.input_wav:
            return listen_wav(spotter, Path(args.input_wav), pipe, word)
        try:
            capture = wait_for_capture(config)
        except KeyboardInterrupt:
            logger.info("interrompido")
            return 0
        logger.info("captura: %s", " ".join(capture))
        return listen(spotter, capture, pipe, word)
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
    started = time.monotonic()
    for offset in range(0, len(samples), CHUNK_SAMPLES):
        hit = spotter.feed(samples[offset:offset + CHUNK_SAMPLES])
        if hit:
            hits += 1
            logger.info("palavra detectada aos %.2f s (%r)",
                        offset / spotter.sample_rate, hit)
            publish(pipe, {"event": "wake_word", "word": word, "detected": hit,
                           "ts": round(time.time(), 3), "source": "sherpa-onnx"})
    elapsed = time.monotonic() - started
    duration = len(samples) / spotter.sample_rate if spotter.sample_rate else 0
    logger.info("%s: %.2f s de audio, %d deteccao(oes), %.2f s de CPU, RTF %.3f",
                path, duration, hits, elapsed, (elapsed / duration) if duration else 0)
    return 0 if hits else 3


def listen(spotter: "KeywordSpotter", capture: list[str], pipe: Path,
           word: str) -> int:
    """Le o microfone continuamente e publica um evento a cada deteccao.

    O ``arecord`` e' reiniciado quando morre (microfone ocupado no boot, placa
    que reaparece no meio da noite) em vez de derrubar o servico.
    """
    bytes_per_chunk = CHUNK_SAMPLES * 2
    while True:
        process = subprocess.Popen(capture, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
        logger.info("captura: pid %d", process.pid)
        try:
            assert process.stdout is not None
            while True:
                chunk = process.stdout.read(bytes_per_chunk)
                if not chunk:
                    break
                hit = spotter.feed(pcm_to_floats(chunk))
                if hit:
                    publish(pipe, {"event": "wake_word", "word": word,
                                   "detected": hit,
                                   "ts": round(time.time(), 3),
                                   "source": "sherpa-onnx"})
                    logger.info("palavra-gatilho detectada (%r)", hit)
        except KeyboardInterrupt:
            logger.info("interrompido")
            return 0
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
            if process.stderr is not None:
                detail = process.stderr.read().decode("utf-8", "replace").strip()
                if detail:
                    logger.error("captura terminou: %s", detail.splitlines()[-1])
        logger.warning("a captura parou; reiniciando em %.0f s", CAPTURE_RETRY_S)
        time.sleep(CAPTURE_RETRY_S)


if __name__ == "__main__":
    sys.exit(main())
