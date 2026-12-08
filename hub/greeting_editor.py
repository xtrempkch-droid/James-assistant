"""Edicao do ``greetings.yaml`` pelo painel.

``hub/greetings.py`` so' **le** o arquivo; o painel precisa escrever. Escrever
YAML a mao e' arriscado: uma aspa esquecida deixaria o Hub sem saudacoes (ele
desabilita o recurso quando o arquivo nao parseia). Por isso a gravacao aqui e'
verificada:

  1. monta o texto YAML a partir da estrutura;
  2. re-parseia o texto com o MESMO parser do Hub (``_parse_yaml_minimal``);
  3. compara com o que se queria gravar;
  4. so' entao grava, via ``tmp`` + ``os.replace``.

Se qualquer passo falhar, o arquivo original fica intacto. E' a unica forma de
garantir que um texto com aspas, ``#``, ``:`` ou acento nao quebre o boot.

O formato editavel exposto ao painel e' mais simples que o YAML::

    {"categories": [{"name": "morning", "window": "05:00-12:00",
                     "items": [{"id": "bom_dia_1", "text": "Bom dia!"}]}],
     "preserved": ["version", "selection", "chime"]}

``preserved`` sao as chaves de topo que o painel nao edita (selecao
probabilistica, chime) e que precisam sobreviver a uma gravacao.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from hub.greetings import _parse_yaml_minimal

logger = logging.getLogger(__name__)

MAX_CATEGORIES = 32
MAX_ITEMS_PER_CATEGORY = 60
MAX_TEXT_LENGTH = 300
MAX_WINDOW_LENGTH = 32

# Chaves de topo do arquivo que o painel nao edita e deve preservar.
PRESERVED_KEYS = ("version", "selection", "chime")


# ------------------------------ escrita YAML ------------------------------


def _quote(text: str) -> str:
    """Escala ``text`` como string YAML entre aspas simples, sempre.

    Duas razoes para citar **sempre**:

    1. ``_parse_scalar`` do Hub converte ``true``, ``null`` e ``12`` em
       bool/None/int. Um texto de saudacao "12" viraria numero e o TTS
       receberia um inteiro.
    2. Aspas simples nao tem escape de barra invertida -- o parser do Hub so'
       desfaz ``\\"`` dentro de aspas duplas, entao um texto com ``\\`` se
       corromperia. Dentro de aspas simples a unica regra e' dobrar a propria
       aspa (``''``), que o parser desfaz corretamente.
    """
    return "'" + text.replace("'", "''") + "'"


def _emit_scalar(value: object) -> str:
    """Representa um escalar sem ambiguidade na volta."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return _quote(value)
    raise ValueError(f"tipo nao suportado em greetings.yaml: {type(value).__name__}")


def _emit(value: object, indent: int, out: list[str]) -> None:
    """Serializa ``value`` (dict ou list) em ``out``."""
    pad = " " * indent
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and (":" in key or "#" in key or not key.strip()):
                raise ValueError(f"chave invalida para o YAML do Hub: {key!r}")
            if isinstance(item, (dict, list)) and item:
                out.append(f"{pad}{key}:")
                _emit(item, indent + 2, out)
            elif isinstance(item, (dict, list)):
                # Vazio explicito: o parser so' aceita "chave:" sem filhos como
                # None, entao `{}`/`[]` sao emitidos em flow (suportado).
                out.append(f"{pad}{key}: " + ("{}" if isinstance(item, dict) else "[]"))
            else:
                out.append(f"{pad}{key}: {_emit_scalar(item)}")
        return

    if isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)) and item:
                if isinstance(item, dict):
                    first, rest = next(iter(item.items())), dict(list(item.items())[1:])
                    key, val = first
                    if isinstance(val, (dict, list)) and val:
                        out.append(f"{pad}- {key}:")
                        _emit(val, indent + 4, out)
                        if rest:
                            _emit(rest, indent + 2, out)
                    else:
                        out.append(f"{pad}- {key}: {_emit_scalar(val)}")
                        if rest:
                            _emit(rest, indent + 2, out)
                else:
                    out.append(f"{pad}-")
                    _emit(item, indent + 2, out)
            elif isinstance(item, (dict, list)):
                out.append(f"{pad}- " + ("{}" if isinstance(item, dict) else "[]"))
            else:
                out.append(f"{pad}- {_emit_scalar(item)}")
        return

    raise ValueError(f"nao e' mapping nem lista: {type(value).__name__}")


def dump_yaml(payload: dict) -> str:
    """Serializa ``payload`` no subconjunto que ``_parse_yaml_minimal`` entende."""
    if not isinstance(payload, dict):
        raise ValueError("a raiz do greetings.yaml deve ser um mapping")
    out = ["# Gerado pelo painel do James-assistant. Editar aqui e' permitido,",
           "# mas comentarios nao sobrevivem a uma gravacao pelo painel.", ""]
    _emit(payload, 0, out)
    return "\n".join(out) + "\n"


# ------------------------------ editor -----------------------------------


class GreetingEditor:
    """Le e grava ``greetings.yaml`` mantendo a estrutura aceita pelo Hub."""

    def __init__(self, path: str | Path) -> None:
        """Guarda o caminho; nada e' lido ate' o primeiro uso."""
        self._path = Path(path)

    @property
    def path(self) -> Path:
        """Caminho do arquivo editado."""
        return self._path

    def _load_raw(self) -> dict:
        """Config completa como esta' no disco (``{}`` se ausente)."""
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise ValueError(f"{self._path}: nao foi possivel ler ({exc})") from None
        try:
            return _parse_yaml_minimal(text)
        except ValueError as exc:
            raise ValueError(f"{self._path}: YAML invalido ({exc})") from None

    def read(self) -> dict:
        """Formato editavel: categorias em lista ordenada + chaves preservadas."""
        raw = self._load_raw()
        categories = raw.get("categories")
        editable: list[dict] = []
        if isinstance(categories, dict):
            for name, body in categories.items():
                body = body if isinstance(body, dict) else {}
                items: list[dict] = []
                raw_items = body.get("items")
                for item in raw_items if isinstance(raw_items, list) else []:
                    if not isinstance(item, dict):
                        continue
                    items.append({"id": str(item.get("id") or ""),
                                  "text": "" if item.get("text") is None
                                          else str(item.get("text"))})
                editable.append({"name": str(name),
                                 "window": "" if body.get("window") is None
                                           else str(body.get("window")),
                                 "items": items})
        return {"categories": editable,
                "preserved": [key for key in PRESERVED_KEYS if key in raw]}

    def validate(self, payload: dict) -> list[str]:
        """Confere o formato editavel; devolve a lista de erros."""
        if not isinstance(payload, dict):
            return ["$: esperado um objeto JSON"]
        categories = payload.get("categories")
        if not isinstance(categories, list):
            return ["$.categories: esperado uma lista"]
        if len(categories) > MAX_CATEGORIES:
            return [f"$.categories: no maximo {MAX_CATEGORIES} categorias"]

        errors: list[str] = []
        seen_names: set[str] = set()
        seen_ids: set[str] = set()
        for index, category in enumerate(categories):
            where = f"$.categories[{index}]"
            if not isinstance(category, dict):
                errors.append(f"{where}: esperado um objeto")
                continue
            name = category.get("name")
            if not isinstance(name, str) or not name.strip():
                errors.append(f"{where}.name: obrigatorio")
            elif name.strip() in seen_names:
                errors.append(f"{where}.name: categoria repetida ({name.strip()})")
            else:
                seen_names.add(name.strip())

            window = category.get("window", "")
            if not isinstance(window, str) or len(window) > MAX_WINDOW_LENGTH:
                errors.append(f"{where}.window: texto de no maximo "
                              f"{MAX_WINDOW_LENGTH} caracteres")
            elif "\n" in window or "\r" in window:
                errors.append(f"{where}.window: sem quebra de linha")

            items = category.get("items")
            if not isinstance(items, list):
                errors.append(f"{where}.items: esperado uma lista")
                continue
            if len(items) > MAX_ITEMS_PER_CATEGORY:
                errors.append(f"{where}.items: no maximo {MAX_ITEMS_PER_CATEGORY} itens")
            for item_index, item in enumerate(items):
                item_where = f"{where}.items[{item_index}]"
                if not isinstance(item, dict):
                    errors.append(f"{item_where}: esperado um objeto")
                    continue
                item_id = item.get("id")
                if not isinstance(item_id, str) or not item_id.strip():
                    errors.append(f"{item_where}.id: obrigatorio")
                elif not all(c.isalnum() or c in "_-" for c in item_id.strip()):
                    errors.append(f"{item_where}.id: use apenas letras, numeros, "
                                  "'-' e '_'")
                elif item_id.strip() in seen_ids:
                    errors.append(f"{item_where}.id: id repetido ({item_id.strip()})")
                else:
                    seen_ids.add(item_id.strip())
                text = item.get("text")
                if not isinstance(text, str) or not text.strip():
                    errors.append(f"{item_where}.text: obrigatorio")
                elif len(text) > MAX_TEXT_LENGTH:
                    errors.append(f"{item_where}.text: no maximo "
                                  f"{MAX_TEXT_LENGTH} caracteres")
                elif "\n" in text or "\r" in text:
                    # O parser do Hub le' linha a linha: uma quebra no meio do
                    # texto quebraria o arquivo inteiro.
                    errors.append(f"{item_where}.text: sem quebra de linha")
        return errors

    @staticmethod
    def _to_config(payload: dict, raw: dict) -> dict:
        """Converte o formato editavel na estrutura YAML, preservando o resto."""
        config: dict = {}
        for key in PRESERVED_KEYS:
            if key in raw:
                config[key] = raw[key]
        categories: dict = {}
        for category in payload["categories"]:
            body: dict = {}
            window = str(category.get("window") or "").strip()
            if window:
                body["window"] = window
            body["items"] = [{"id": str(item["id"]).strip(),
                              "text": str(item["text"]).strip()}
                             for item in category["items"]]
            categories[str(category["name"]).strip()] = body
        config["categories"] = categories
        return config

    def write(self, payload: dict) -> dict:
        """Valida, serializa, confere o round-trip e grava.

        Devolve um resumo (``categorias``/``itens``). ``ValueError`` em qualquer
        problema, sempre sem alterar o arquivo.
        """
        errors = self.validate(payload)
        if errors:
            raise ValueError("; ".join(errors))

        raw = self._load_raw()
        config = self._to_config(payload, raw)
        text = dump_yaml(config)

        # Round-trip: o texto que vamos gravar precisa voltar identico.
        try:
            reparsed = _parse_yaml_minimal(text)
        except ValueError as exc:
            raise ValueError(f"o YAML gerado nao e' aceito pelo Hub ({exc})") from None
        if reparsed != config:
            raise ValueError(
                "o YAML gerado nao voltou igual ao original (texto com caracteres "
                "que o parser do Hub nao preserva); nada foi gravado")

        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, self._path)

        total = sum(len(category["items"]) for category in payload["categories"])
        logger.info("greetings.yaml gravado: %d categoria(s), %d item(ns)",
                    len(payload["categories"]), total)
        return {"categories": len(payload["categories"]), "items": total}
