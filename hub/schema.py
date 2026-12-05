"""Validador de JSON Schema (subset draft-07) usado em runtime pelo Hub.

Este e o validador autoritativo do projeto: le os schemas em ``doc/schemas/*.json``
e as configuracoes em ``/config``, aceitando apenas o subconjunto de keywords que
os contratos usam (``type``, ``required``, ``properties``, ``items``, ``enum``,
``const``, ``minItems``/``maxItems``, ``minimum``/``maximum``, ``pattern``,
``oneOf``, ``allOf``, ``if``/``then`` e ``additionalProperties: false``).

``$ref``/``definitions`` nao sao suportados (nao aparecem nos schemas do projeto)
e ``format`` e tratado como no-op. Python stdlib puro, sem dependencias externas.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _json_type_name(value: Any) -> str:
    """Retorna o nome do tipo JSON de ``value`` (bool nunca vira integer/number)."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _matches_type(value: Any, type_name: str) -> bool:
    """Verifica ``value`` contra um nome de tipo JSON Schema.

    ``bool`` e explicitamente excluido de ``integer``/``number``: em JSON Schema
    ``true`` nao e numero, embora ``isinstance(True, int)`` seja ``True``.
    """
    if type_name == "object":
        return isinstance(value, dict)
    if type_name == "array":
        return isinstance(value, list)
    if type_name == "string":
        return isinstance(value, str)
    if type_name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if type_name == "boolean":
        return isinstance(value, bool)
    if type_name == "null":
        return value is None
    return True


def _json_equal(left: Any, right: Any) -> bool:
    """Igualdade com semantica JSON: ``True`` != ``1``, mas ``1`` == ``1.0``."""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return float(left) == float(right)
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _json_equal(left[key], right[key]) for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right)
        )
    return type(left) is type(right) and left == right


def validate_json_schema(instance: Any, schema: dict, path: str = "$") -> list[str]:
    """Valida ``instance`` contra ``schema`` e retorna a lista de erros legiveis.

    Lista vazia significa que a instancia e valida. ``path`` acompanha a posicao
    corrente no documento para montar mensagens como ``$.cpu.tts_cores``.
    ``format`` e ignorado (no-op) e ``additionalProperties: false`` rejeita
    qualquer chave nao declarada em ``properties``.
    """
    errors: list[str] = []

    if not isinstance(schema, dict):
        return errors

    declared_type = schema.get("type")
    if declared_type is not None:
        type_names = [declared_type] if isinstance(declared_type, str) else list(declared_type)
        if not any(_matches_type(instance, name) for name in type_names):
            expected = type_names[0] if len(type_names) == 1 else type_names
            errors.append(
                f"{path}: esperado type {expected!r} (veio {_json_type_name(instance)!r})"
            )
            return errors

    if "const" in schema and not _json_equal(instance, schema["const"]):
        errors.append(
            f"{path}: esperado const {schema['const']!r} (veio {instance!r})"
        )

    if "enum" in schema:
        allowed = schema["enum"]
        if not any(_json_equal(instance, candidate) for candidate in allowed):
            errors.append(f"{path}: valor {instance!r} nao esta em enum {allowed!r}")

    if isinstance(instance, dict):
        errors.extend(_validate_object(instance, schema, path))

    if isinstance(instance, list):
        errors.extend(_validate_array(instance, schema, path))

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        errors.extend(_validate_number(instance, schema, path))

    if isinstance(instance, str) and "pattern" in schema:
        if re.search(schema["pattern"], instance) is None:
            errors.append(f"{path}: pattern {schema['pattern']!r} nao bateu")

    for subschema in schema.get("allOf", []) or []:
        errors.extend(validate_json_schema(instance, subschema, path))

    if "oneOf" in schema:
        errors.extend(_validate_one_of(instance, schema["oneOf"], path))

    if "if" in schema:
        condition_errors = validate_json_schema(instance, schema["if"], path)
        if not condition_errors and "then" in schema:
            errors.extend(validate_json_schema(instance, schema["then"], path))

    return errors


def _validate_object(instance: dict, schema: dict, path: str) -> list[str]:
    """Aplica ``required``, ``properties`` e ``additionalProperties: false``."""
    errors: list[str] = []

    for key in schema.get("required", []) or []:
        if key not in instance:
            errors.append(f"{path}: campo obrigatorio faltando: {key!r}")

    properties = schema.get("properties") or {}

    if schema.get("additionalProperties") is False:
        for key in instance:
            if key not in properties:
                errors.append(f"{path}: chave nao permitida: {key!r}")

    for key, subschema in properties.items():
        if key in instance:
            errors.extend(validate_json_schema(instance[key], subschema, f"{path}.{key}"))

    return errors


def _validate_array(instance: list, schema: dict, path: str) -> list[str]:
    """Aplica ``minItems``, ``maxItems`` e valida cada item contra ``items``."""
    errors: list[str] = []

    if "minItems" in schema and len(instance) < schema["minItems"]:
        errors.append(f"{path}: minItems {schema['minItems']} (tem {len(instance)})")

    if "maxItems" in schema and len(instance) > schema["maxItems"]:
        errors.append(f"{path}: maxItems {schema['maxItems']} (tem {len(instance)})")

    items = schema.get("items")
    if isinstance(items, dict):
        for index, item in enumerate(instance):
            errors.extend(validate_json_schema(item, items, f"{path}[{index}]"))

    return errors


def _validate_number(instance: int | float, schema: dict, path: str) -> list[str]:
    """Aplica ``minimum`` e ``maximum`` (nunca a booleanos)."""
    errors: list[str] = []

    if "minimum" in schema and instance < schema["minimum"]:
        errors.append(f"{path}: minimo {schema['minimum']} (tem {instance})")

    if "maximum" in schema and instance > schema["maximum"]:
        errors.append(f"{path}: maximo {schema['maximum']} (tem {instance})")

    return errors


def _validate_one_of(instance: Any, branches: list, path: str) -> list[str]:
    """Exige que exatamente um dos sub-schemas de ``oneOf`` aceite a instancia."""
    matches = 0
    branch_errors: list[list[str]] = []

    for subschema in branches:
        sub_errors = validate_json_schema(instance, subschema, path)
        if sub_errors:
            branch_errors.append(sub_errors)
        else:
            matches += 1

    if matches == 1:
        return []

    if matches > 1:
        return [f"{path}: oneOf esperava exatamente 1 match (casou {matches})"]

    detail = "; ".join(
        sub[0].removeprefix(f"{path}: ") for sub in branch_errors if sub
    )
    message = f"{path}: oneOf esperava exatamente 1 match (casou 0)"
    if detail:
        message = f"{message}: {detail}"
    return [message]


def _load_json(file_path: str) -> tuple[Any, list[str]]:
    """Le e decodifica um JSON; retorna ``(valor, erros)``."""
    path = Path(file_path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.debug("falha ao ler %s: %s", file_path, exc)
        return None, [f"{file_path}: nao foi possivel ler o arquivo ({exc})"]

    try:
        return json.loads(text), []
    except json.JSONDecodeError as exc:
        logger.debug("JSON invalido em %s: %s", file_path, exc)
        return None, [
            f"{file_path}: JSON invalido (linha {exc.lineno}, coluna {exc.colno}): {exc.msg}"
        ]


def load_and_validate(file_path: str, schema_path: str) -> tuple[bool, list[str]]:
    """Carrega ``file_path`` e valida contra o schema em ``schema_path``.

    Retorna ``(ok, erros)``. Falhas de leitura ou JSON malformado contam como
    invalido e vem descritas na lista. Lista vazia + ``True`` significa valido.
    """
    instance, instance_errors = _load_json(file_path)
    if instance_errors:
        return False, instance_errors

    schema, schema_errors = _load_json(schema_path)
    if schema_errors:
        return False, schema_errors

    if not isinstance(schema, dict):
        return False, [f"{schema_path}: schema deve ser um objeto JSON"]

    errors = validate_json_schema(instance, schema)
    if errors:
        logger.debug("%s: %d erro(s) de schema", file_path, len(errors))
        return False, errors

    return True, []
