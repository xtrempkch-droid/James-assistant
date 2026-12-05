"""
validate.py — Validador mínimo de JSON Schema (subset draft-07).

Cobre o que os schemas do projeto usam: type, required, properties, items,
enum, const, minItems, maxItems, minimum, maximum, pattern, oneOf, allOf,
if/then. Não cobre: $ref, dependencies, format, additionalProperties=false
verificado a fundo (só checa as chaves declaradas).

Se precisar de validação completa em runtime, escreva `hub/schema.py` à parte.
Este módulo é para o pipeline de geração (checagem rápida).
"""
from __future__ import annotations

import re


_TYPE_MAP = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "null": type(None),
}


def validate_json_schema(instance, schema: dict, path: str = "$") -> list[str]:
    errors: list[str] = []

    if not isinstance(schema, dict):
        return errors

    # type
    if "type" in schema:
        t = schema["type"]
        types = t if isinstance(t, list) else [t]
        ok = False
        for ty in types:
            if ty == "integer" and isinstance(instance, bool):
                continue  # bool não é int para JSON Schema
            if ty == "number" and isinstance(instance, bool):
                continue
            py_t = _TYPE_MAP.get(ty)
            if py_t and isinstance(instance, py_t):
                ok = True
                break
        if not ok:
            return [f"{path}: esperado type {types}, veio {type(instance).__name__}"]

    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: const esperado {schema['const']!r}")

    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: valor não está em enum {schema['enum']}")

    if isinstance(instance, dict):
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{path}: campo obrigatório faltando: '{key}'")
        for key, sub in schema.get("properties", {}).items():
            if key in instance:
                errors.extend(validate_json_schema(instance[key], sub, f"{path}.{key}"))

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(f"{path}: minItems {schema['minItems']} (tem {len(instance)})")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            errors.append(f"{path}: maxItems {schema['maxItems']} (tem {len(instance)})")
        if "items" in schema:
            for i, item in enumerate(instance):
                errors.extend(validate_json_schema(item, schema["items"], f"{path}[{i}]"))

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: mínimo {schema['minimum']} (tem {instance})")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: máximo {schema['maximum']} (tem {instance})")

    if isinstance(instance, str) and "pattern" in schema:
        if not re.search(schema["pattern"], instance):
            errors.append(f"{path}: pattern {schema['pattern']!r} não bateu")

    if "oneOf" in schema:
        matches = sum(1 for s in schema["oneOf"] if not validate_json_schema(instance, s, path))
        if matches != 1:
            errors.append(f"{path}: oneOf esperava 1 match, achou {matches}")

    if "allOf" in schema:
        for s in schema["allOf"]:
            errors.extend(validate_json_schema(instance, s, path))

    if "if" in schema and "then" in schema:
        if not validate_json_schema(instance, schema["if"], path):
            errors.extend(validate_json_schema(instance, schema["then"], path))

    return errors