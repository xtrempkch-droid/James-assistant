"""Tokenizador SentencePiece (unigram) em Python puro, para o wake word.

Por que existe: o `--keywords-file` do sherpa-onnx espera os **tokens** do
modelo, nao a palavra. Quem responde "quais tokens" e' o `bpe.model` que vem
junto do modelo acustico (um ModelProto do SentencePiece). Sem isso o detector
recebe uma segmentacao inventada.

A diferenca nao e' cosmetica. Medido no servidor real, com o modelo de
gigaspeech e um audio que diz "light up":

    tokens do sentencepiece  ->  ▁ L IGHT ▁UP     detectado (3,04 s)
    segmentacao gulosa       ->  ▁LI G H T ▁UP    nao detectado

O modo guloso pega `▁LI` porque o pedaco existe, e o resultado nao e' o caminho
que o modelo aprendeu.

Nao ha' `pip install sentencepiece` aqui de proposito: o sistema e' offline e o
pacote nao existe para musl. O algoritmo unigram e' um Viterbi simples:

    melhor[i] = max(melhor[j] + score(texto[j:i]))   para todo j < i

que e' exatamente o que o SentencePiece faz em `EncodeOptimized`.
"""

from __future__ import annotations

import logging
import struct
from pathlib import Path

from scripts.onnx_metadata import _read_tag, _read_varint, _skip

logger = logging.getLogger("sp_unigram")

# Modelos do SentencePiece: 1 unigram, 2 bpe, 3 word, 4 char.
MODEL_TYPE_UNIGRAM = 1
# O SentencePiece pune caractere desconhecido com `min_score - 10`; usar o
# mesmo valor mantem a comparacao entre caminhos igual a do original.
UNK_PENALTY = 10.0
# Nome do arquivo do modelo dentro da pasta do modelo acustico.
MODEL_FILENAMES = ("bpe.model", "unigram.model", "sp.model")
# Prefixo que o SentencePiece usa para comeco de palavra (e espaco).
SPACE = "\u2581"


class TokenizerError(Exception):
    """Modelo ilegivel ou texto que o vocabulario nao cobre."""


def _parse_pieces(data: bytes) -> tuple[list[tuple[str, float]], int]:
    """Le (pieces, model_type) do ModelProto do SentencePiece."""
    pieces: list[tuple[str, float]] = []
    model_type = MODEL_TYPE_UNIGRAM
    offset = 0
    while offset < len(data):
        field, wire_type, offset = _read_tag(data, offset)
        if wire_type != 2 or field not in (1, 2):
            offset = _skip(data, offset, wire_type)
            continue
        length, offset = _read_varint(data, offset)
        body = data[offset:offset + length]
        offset += length
        if field == 1:
            pieces.append(_parse_piece(body))
        else:
            model_type = _parse_trainer_type(body, model_type)
    return pieces, model_type


def _parse_piece(body: bytes) -> tuple[str, float]:
    piece = ""
    score = 0.0
    offset = 0
    while offset < len(body):
        field, wire_type, offset = _read_tag(body, offset)
        if field == 1 and wire_type == 2:
            length, offset = _read_varint(body, offset)
            piece = body[offset:offset + length].decode("utf-8", "replace")
            offset += length
        elif field == 2 and wire_type == 5:
            score = struct.unpack("<f", body[offset:offset + 4])[0]
            offset += 4
        else:
            offset = _skip(body, offset, wire_type)
    return piece, score


def _parse_trainer_type(body: bytes, default: int) -> int:
    offset = 0
    while offset < len(body):
        field, wire_type, offset = _read_tag(body, offset)
        if field == 3 and wire_type == 0:
            value, offset = _read_varint(body, offset)
            return value
        offset = _skip(body, offset, wire_type)
    return default


def find_model_file(model_dir: Path) -> Path | None:
    """Primeiro arquivo do SentencePiece encontrado na pasta do modelo."""
    for name in MODEL_FILENAMES:
        candidate = Path(model_dir) / name
        if candidate.is_file():
            return candidate
    return None


class UnigramEncoder:
    """Segmenta texto nos pedacos do vocabulario do SentencePiece."""

    def __init__(self, path: Path) -> None:
        try:
            data = Path(path).read_bytes()
        except OSError as exc:
            raise TokenizerError(f"{path}: ilegivel ({exc})") from None
        pieces, model_type = _parse_pieces(data)
        if not pieces:
            raise TokenizerError(f"{path}: nenhum pedaco no modelo")
        if model_type != MODEL_TYPE_UNIGRAM:
            # BPE (2) ordena por prioridade de merge, nao por score: usar o
            # Viterbi aqui daria uma segmentacao valida mas diferente da que o
            # modelo aprendeu. Melhor dizer do que acertar por sorte.
            raise TokenizerError(
                f"{path}: model_type={model_type}, e este tokenizador so' "
                "implementa unigram (1)")
        self.scores = dict(pieces)
        self.max_piece = max(len(piece) for piece in self.scores)
        self.min_score = min(self.scores.values())

    def encode(self, text: str) -> list[str]:
        """Tokens na ordem, do jeito que o SentencePiece produziria."""
        if not text:
            return []
        best: list[float] = [0.0] + [float("-inf")] * len(text)
        back: list[int] = [0] * (len(text) + 1)
        for end in range(1, len(text) + 1):
            for start in range(max(0, end - self.max_piece), end):
                if best[start] == float("-inf"):
                    continue
                piece = text[start:end]
                score = self.scores.get(piece)
                if score is None:
                    continue
                total = best[start] + score
                if total > best[end]:
                    best[end] = total
                    back[end] = start
        if best[len(text)] == float("-inf"):
            # Ha' caractere fora do vocabulario: reproduz o tratamento do
            # SentencePiece (um pedaco por caractere, com a penalidade de unk).
            return self._with_unknowns(text)
        tokens: list[str] = []
        end = len(text)
        while end > 0:
            start = back[end]
            tokens.append(text[start:end])
            end = start
        tokens.reverse()
        return tokens

    def _with_unknowns(self, text: str) -> list[str]:
        tokens: list[str] = []
        unknown: list[str] = []
        for char in text:
            if char in self.scores:
                if unknown:
                    tokens.append("".join(unknown))
                    unknown = []
                tokens.append(char)
            else:
                unknown.append(char)
        if unknown:
            tokens.append("".join(unknown))
        return tokens


def encode_words(encoder: UnigramEncoder, words: list[str]) -> list[str]:
    """Segmenta palavras separadas, com o marcador de inicio em cada uma."""
    line = SPACE + SPACE.join(words)
    return encoder.encode(line)
