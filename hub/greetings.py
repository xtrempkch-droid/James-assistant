"""Selecao de saudacoes pre-renderizadas com anti-repeticao (GDS secao 11).

Nao sintetiza audio: escolhe qual WAV ja cacheado tocar, aplicando a categoria
adequada (return, first_today, playful, horario) e evitando repetir as ultimas
saudacoes do mesmo device. Sem WAV no cache devolve ``None`` -- o caller toca
so o chime.

O YAML vem de um parser minimo proprio: PyYAML nao faz parte da stdlib e o Hub
nao aceita dependencias externas.
"""

from __future__ import annotations

import datetime
import json
import logging
import random
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

_STATE_VERSION = 1
_GENERIC = "generic"
_STAMP = "%Y-%m-%dT%H:%M:%SZ"

# Serializa a gravacao do state entre TODAS as instancias do processo: com um
# lock por instancia, dois GreetingSelector no mesmo arquivo intercalavam os
# bytes do tmp e corrompiam o JSON.
_PERSIST_LOCK = threading.Lock()

_TRUE = ("true", "yes", "on")
_FALSE = ("false", "no", "off")
_NULL = ("null", "~")


# ------------------------------- parser YAML ------------------------------
# Subconjunto de greetings.yaml: mappings por indentacao, listas com "- ",
# escalares simples e flow {k: v}/[a, b]. Sem block scalars, anchors ou tags.


def _strip_comments(line: str) -> str:
    """Remove comentario de linha inteira e comentario final fora de aspas."""
    if line.strip().startswith("#"):
        return ""
    quote = ""
    for index, char in enumerate(line):
        if quote:
            quote = "" if char == quote else quote
        elif char in ('"', "'"):
            quote = char
        elif char == "#" and index and line[index - 1] in " \t":
            return line[:index]
    return line


def _find_unquoted(text: str, needle: str) -> int:
    """Indice do primeiro ``needle`` fora de aspas, ou -1."""
    quote = ""
    for index, char in enumerate(text):
        if quote:
            quote = "" if char == quote else quote
        elif char in ('"', "'"):
            quote = char
        elif char == needle:
            return index
    return -1


def _split_top_level(text: str, separator: str = ",") -> list[str]:
    """Divide por ``separator`` respeitando aspas e chaves/colchetes."""
    parts, current, quote, depth = [], [], "", 0
    for char in text:
        if quote:
            current.append(char)
            quote = "" if char == quote else quote
            continue
        if char in ('"', "'"):
            quote = char
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        elif char == separator and depth == 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    tail = "".join(current).strip()
    return parts + ([tail] if tail else [])


def _parse_scalar(text: str):
    """Converte escalar YAML: string, int, float, bool, null ou flow simples."""
    value = text.strip()
    if not value:
        return None
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        inner = value[1:-1]
        return inner.replace('\\"', '"') if value[0] == '"' else inner.replace("''", "'")
    lowered = value.lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    if lowered in _NULL:
        return None
    if value[0] == "{" and value[-1] == "}":
        flow = {}
        for part in _split_top_level(value[1:-1]):
            split = _find_unquoted(part, ":")
            flow[part[:split].strip()] = _parse_scalar(part[split + 1:]) if split != -1 else None
        return flow
    if value[0] == "[" and value[-1] == "]":
        return [_parse_scalar(item) for item in _split_top_level(value[1:-1])]
    for convert in (int, float):
        try:
            return convert(value)
        except ValueError:
            continue
    return value


def _parse_mapping(lines: list[tuple[int, str, int]], index: int, indent: int):
    """Parseia ``chave: valor`` e devolve ``(dict, proximo_indice)``."""
    result: dict = {}
    while index < len(lines) and lines[index][0] >= indent:
        line_indent, text, lineno = lines[index]
        if line_indent > indent:
            raise ValueError(f"linha {lineno}: indentacao inesperada")
        if text.startswith("- "):
            break
        split = _find_unquoted(text, ":")
        if split == -1:
            raise ValueError(f"linha {lineno}: esperado 'chave: valor', veio {text!r}")
        key, raw = text[:split].strip(), text[split + 1:].strip()
        index += 1
        if raw:
            result[key] = _parse_scalar(raw)
        elif index < len(lines) and lines[index][0] > indent:
            result[key], index = (
                _parse_list if lines[index][1].startswith("- ")
                else _parse_mapping
            )(lines, index, lines[index][0])
        else:
            result[key] = None
    return result, index


def _parse_list(lines: list[tuple[int, str, int]], index: int, indent: int):
    """Parseia ``- item`` e devolve ``(list, proximo_indice)``."""
    result: list = []
    while index < len(lines) and lines[index][0] == indent and lines[index][1].startswith("- "):
        rest = lines[index][1][2:].strip()
        index += 1
        if not rest:
            nested = None
            if index < len(lines) and lines[index][0] > indent:
                nested, index = (
                    _parse_list if lines[index][1].startswith("- ")
                    else _parse_mapping
                )(lines, index, lines[index][0])
            result.append(nested)
            continue
        split = _find_unquoted(rest, ":")
        if split == -1 or rest[0] in "{[":
            result.append(_parse_scalar(rest))
            continue
        # "- chave: valor" abre um mapping que continua 2 espacos a frente.
        tail = rest[split + 1:].strip()
        item = {rest[:split].strip(): _parse_scalar(tail) if tail else None}
        if index < len(lines) and lines[index][0] >= indent + 2:
            extra, index = _parse_mapping(lines, index, lines[index][0])
            item.update(extra)
        result.append(item)
    return result, index


def _parse_yaml_minimal(text: str) -> dict:
    """Parseia o subconjunto de YAML usado por ``greetings.yaml``.

    Levanta ``ValueError`` para tabulacao na indentacao, linha residual ou raiz
    que nao seja mapping.
    """
    lines: list[tuple[int, str, int]] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = _strip_comments(raw)
        if not line.strip():
            continue
        lead = line[: len(line) - len(line.lstrip(" \t"))]
        if "\t" in lead:
            raise ValueError(f"linha {lineno}: tabulacao na indentacao")
        lines.append((len(lead), line.strip(), lineno))
    if not lines:
        return {}
    parsed, index = (
        _parse_list if lines[0][1].startswith("- ") else _parse_mapping
    )(lines, 0, lines[0][0])
    if index != len(lines):
        raise ValueError(f"linha {lines[index][2]}: conteudo nao consumido pelo parser")
    if not isinstance(parsed, dict):
        raise ValueError("greetings.yaml deve ter um mapping na raiz")
    return parsed


# -------------------------------- selecao ---------------------------------


def _utcnow() -> datetime.datetime:
    """Agora em UTC naive; substituivel via ``now_fn``."""
    return datetime.datetime.utcnow()


def _parse_timestamp(value: object) -> datetime.datetime | None:
    """Le ``2026-12-05T08:14:22Z`` (ou ISO com offset); ``None`` se invalido."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.datetime.strptime(value, _STAMP)
    except ValueError:
        pass
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


class GreetingSelector:
    """Escolhe o WAV de saudacao de um device sem gerar audio.

    Estado por device (ultimas saudacoes e ``last_seen``) persistido em JSON com
    escrita atomica, para a anti-repeticao sobreviver a reinicios. ``pick`` e
    ``reload`` usam lock porque o estado e compartilhado entre threads.
    """

    def __init__(self, config_path: str, cache_dir: str, state_path: str, now_fn=None) -> None:
        """Carrega config e state; ``ValueError`` se o config for invalido."""
        self._config_path = Path(config_path)
        self._cache_dir = Path(cache_dir)
        self._state_path = Path(state_path)
        self._now_fn = now_fn or _utcnow
        self._rng = random.Random()
        self._lock = threading.Lock()
        self._config: dict = {}
        self._categories: dict[str, list[str]] = {}
        self._texts: dict[str, str] = {}
        self._chime: dict = {}
        self._state: dict = {}
        self._return_min, self._playful_p, self._history = 5.0, 0.5, 3
        self._load_config()
        self._state = self._load_state()

    def _load_config(self) -> None:
        """Le ``greetings.yaml``, indexa as categorias e valida o essencial."""
        try:
            text = self._config_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"{self._config_path}: nao foi possivel ler ({exc})") from None
        try:
            config = _parse_yaml_minimal(text)
        except ValueError as exc:
            raise ValueError(f"{self._config_path}: {exc}") from None

        categories = config.get("categories")
        if not isinstance(categories, dict) or not categories:
            raise ValueError(f"{self._config_path}: campo 'categories' ausente ou vazio")

        seen: dict[str, str] = {}
        parsed: dict[str, list[str]] = {}
        # id -> texto. Guardado porque o chat por texto precisa da FRASE, nao do
        # WAV: `pick` devolve caminho de audio, que nao existe antes do
        # prerender e nao serve para escrever na tela.
        texts: dict[str, str] = {}
        for category, body in categories.items():
            ids: list[str] = []
            items = body.get("items") if isinstance(body, dict) else None
            if not isinstance(items, list):
                logger.warning("categoria %r sem 'items'; tratada como vazia", category)
                parsed[category] = ids
                continue
            for item in items:
                item_id = item.get("id") if isinstance(item, dict) else None
                if not isinstance(item_id, str) or not item_id:
                    logger.warning("categoria %r: item sem 'id' ignorado", category)
                    continue
                if item_id in seen and seen[item_id] != category:
                    logger.warning("id %r repetido em %r e %r; ultimo indice prevalece",
                                   item_id, seen[item_id], category)
                seen[item_id] = category
                ids.append(item_id)
                item_text = item.get("text")
                if isinstance(item_text, str) and item_text.strip():
                    texts[item_id] = item_text.strip()
            parsed[category] = ids

        selection = config.get("selection")
        selection = selection if isinstance(selection, dict) else {}

        def number(key: str, default):
            value = selection.get(key, default)
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            return float(value) if ok else default

        self._config = config
        self._categories = parsed
        self._texts = texts
        self._chime = config.get("chime") if isinstance(config.get("chime"), dict) else {}
        self._return_min = number("return_threshold_min", 5.0)
        self._playful_p = number("playful_probability", 0.5)
        self._history = max(int(number("anti_repetition_history", 3)), 1)
        logger.info("greetings: %d categoria(s), %d saudacao(oes) de %s", len(parsed),
                    sum(len(ids) for ids in parsed.values()), self._config_path)

    def _load_state(self) -> dict:
        """Le o state; ausente, ilegivel ou corrompido vira estado vazio."""
        state = {"version": _STATE_VERSION, "recent": {}, "last_seen": {}}
        if not self._state_path.is_file():
            return state
        try:
            payload = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("state %s ilegivel (%s); comecando vazio", self._state_path, exc)
            return state
        if not isinstance(payload, dict):
            logger.warning("state %s invalido; comecando vazio", self._state_path)
            return state
        for key in ("recent", "last_seen"):
            if isinstance(payload.get(key), dict):
                state[key] = {str(k): v for k, v in payload[key].items()}
        return state

    def _persist_state(self) -> None:
        """Grava o state atomicamente (tmp por thread + replace)."""
        payload = json.dumps(self._state, ensure_ascii=False, indent=2) + "\n"
        tmp_path = self._state_path.parent / f"{self._state_path.name}.{threading.get_ident()}.tmp"
        with _PERSIST_LOCK:
            try:
                self._state_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path.write_text(payload, encoding="utf-8")
                tmp_path.replace(self._state_path)
            except OSError as exc:
                logger.warning("nao foi possivel gravar o state %s: %s", self._state_path, exc)

    def _recent_for(self, device_id: str) -> list[str]:
        """Ultimas saudacoes do device, da mais antiga para a mais nova."""
        recent = self._state.get("recent", {}).get(device_id)
        if not isinstance(recent, list):
            return []
        return [item for item in recent if isinstance(item, str)]

    def _remember(self, device_id: str, greeting_id: str) -> None:
        """Registra a saudacao usada, mantendo as N mais recentes em FIFO."""
        history = self._recent_for(device_id) + [greeting_id]
        self._state.setdefault("recent", {})[device_id] = history[-self._history:]

    def _choose_category(self, previous, now, playful_enabled, had_two_failures_in_a_row) -> str:
        """Cascata de categorias: return, first_today, playful e horario."""
        if previous is not None and (now - previous).total_seconds() / 60.0 < self._return_min:
            return "return"
        if previous is None or previous.date() != now.date():
            return "first_today"
        if (playful_enabled and not had_two_failures_in_a_row
                and self._rng.random() < self._playful_p):
            return "playful"
        if 5 <= now.hour < 12:
            return "morning"
        if 12 <= now.hour < 18:
            return "afternoon"
        return "evening"

    def _pick_from(self, category: str, ids: list[str], device_id: str) -> str | None:
        """Filtra a anti-repeticao e devolve o primeiro WAV existente."""
        if not ids:
            return None
        recent = self._recent_for(device_id)
        filtered = [item for item in ids if item not in recent]
        if not filtered:
            logger.debug("anti-repeticao: todas as %d de %r ja usadas; repetindo",
                         len(ids), category)
            filtered = list(ids)
        order = list(filtered)
        self._rng.shuffle(order)
        for greeting_id in order:
            path = self._cache_dir / f"{greeting_id}.wav"
            if path.is_file():
                return str(path)
            logger.debug("saudacao %r sem WAV em %s", greeting_id, self._cache_dir)
        return None

    def pick(self, device_id: str, playful_enabled: bool = False,
             had_two_failures_in_a_row: bool = False) -> str | None:
        """Escolhe a saudacao e devolve o caminho do WAV, ou ``None``.

        Sem WAV em nenhuma categoria devolve ``None`` (o caller toca so o
        chime). ``last_seen`` e persistido mesmo nesse caso.
        """
        with self._lock:
            now = self._now_fn()
            previous = _parse_timestamp(self._state.get("last_seen", {}).get(device_id))
            if previous is not None and previous > now:
                logger.warning("last_seen de %s no futuro (%s); tratando como agora",
                               device_id, previous.strftime(_STAMP))
                previous = now
            self._state.setdefault("last_seen", {})[device_id] = now.strftime(_STAMP)

            category = self._choose_category(previous, now, playful_enabled,
                                             had_two_failures_in_a_row)
            ids = list(self._categories.get(category) or [])
            if not ids:
                logger.debug("categoria %r vazia; usando %r", category, _GENERIC)
                ids = list(self._categories.get(_GENERIC) or [])

            path = self._pick_from(category, ids, device_id)
            if path is None:
                path = self._pick_from(
                    _GENERIC, list(self._categories.get(_GENERIC) or []), device_id)

            if path is not None:
                self._remember(device_id, Path(path).stem)
                logger.debug("saudacao %r para %s", Path(path).stem, device_id)
            else:
                logger.debug("nenhum WAV disponivel para %s", device_id)

            self._persist_state()
            return path

    def pick_text(self, device_id: str, playful_enabled: bool = False,
                  had_two_failures_in_a_row: bool = False) -> str | None:
        """Escolhe a saudacao e devolve o TEXTO, ou ``None``.

        Mesma cascata de categorias e a mesma anti-repeticao de :meth:`pick`,
        mas sem exigir WAV em cache: o chat por texto mostra a frase, nao toca
        audio. Sem WAV nenhum o Hub continua funcionando por voz como antes
        (``None``), enquanto o chat ainda consegue cumprimentar.

        Atualiza ``last_seen`` e o historico do device, de proposito: assim a
        saudacao do chat tambem varia e nao repete as tres ultimas.
        """
        with self._lock:
            now = self._now_fn()
            previous = _parse_timestamp(self._state.get("last_seen", {}).get(device_id))
            if previous is not None and previous > now:
                previous = now
            self._state.setdefault("last_seen", {})[device_id] = now.strftime(_STAMP)

            category = self._choose_category(previous, now, playful_enabled,
                                             had_two_failures_in_a_row)
            text = self._text_from(category, device_id)
            if text is None:
                text = self._text_from(_GENERIC, device_id)
            self._persist_state()
            return text

    def _text_from(self, category: str, device_id: str) -> str | None:
        """Primeiro texto da categoria que respeite a anti-repeticao."""
        ids = [item for item in (self._categories.get(category) or [])
               if item in self._texts]
        if not ids:
            return None
        recent = self._recent_for(device_id)
        filtered = [item for item in ids if item not in recent]
        if not filtered:
            logger.debug("anti-repeticao: todas as %d de %r ja usadas; repetindo",
                         len(ids), category)
            filtered = list(ids)
        order = list(filtered)
        self._rng.shuffle(order)
        chosen = order[0]
        self._remember(device_id, chosen)
        logger.debug("saudacao de texto %r para %s", chosen, device_id)
        return self._texts[chosen]

    def get_chime(self) -> str | None:
        """Caminho do chime se habilitado e presente no disco; senao ``None``."""
        if not self._chime.get("enabled"):
            return None
        raw = self._chime.get("file")
        if not isinstance(raw, str) or not raw:
            logger.warning("chime habilitado sem 'file' configurado")
            return None
        path = Path(raw)
        if not path.is_file():
            logger.debug("chime ausente no disco: %s", path)
            return None
        return str(path)

    def reload(self) -> None:
        """Recarrega config e state (greetings.yaml mudou em runtime)."""
        with self._lock:
            self._load_config()
            self._state = self._load_state()
            logger.info("greetings recarregado de %s", self._config_path)

    def stats(self) -> dict:
        """Resumo para a interface web: categorias, cache, chime e devices."""
        with self._lock:
            tracked = set(self._state.get("recent", {})) | set(self._state.get("last_seen", {}))
            return {
                "categories": {name: len(ids) for name, ids in sorted(self._categories.items())},
                "cache_dir": str(self._cache_dir),
                "chime_available": self.get_chime() is not None,
                "devices_tracked": len({str(key) for key in tracked}),
            }
