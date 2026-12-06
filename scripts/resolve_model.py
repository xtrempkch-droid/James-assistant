"""Resolve qual .gguf embutir na imagem, a partir do manifesto do repositorio.

O workflow de CI nao deve exigir que o operador descubra uma URL de modelo:
``config/model-sources.json`` declara o modelo recomendado (o mesmo que
``config/models.json`` espera em ``/models``) e este script traduz isso em
URL, nome de arquivo, tamanho e sha256.

Uso::

    python3 scripts/resolve_model.py --list
    python3 scripts/resolve_model.py --model recommended --print url
    python3 scripts/resolve_model.py --model assistente-principal --json
    python3 scripts/resolve_model.py --model recommended --github-output /tmp/out

Exit codes: 0 ok | 1 uso invalido | 2 modelo/manifesto invalido.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_SOURCES = _REPO_ROOT / "config" / "model-sources.json"
DEFAULT_MODELS = _REPO_ROOT / "config" / "models.json"

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_INVALID = 2

REQUIRED_FIELDS = ("url", "save_as")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class InvalidManifest(Exception):
    """Manifesto ausente, ilegivel ou com campos obrigatorios faltando."""


def _load_json(path: Path, what: str) -> dict[str, Any]:
    """Le um JSON; qualquer problema vira ``InvalidManifest``."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise InvalidManifest(f"{what} ilegivel ({path}): {exc}") from None
    except json.JSONDecodeError as exc:
        raise InvalidManifest(f"{what} invalido ({path}): {exc}") from None
    if not isinstance(payload, dict):
        raise InvalidManifest(f"{what} deve ser um objeto JSON ({path})")
    return payload


def _resolve_name(manifest: dict[str, Any], requested: str | None) -> str:
    """Traduz ``None``/``recommended`` para um nome concreto do manifesto."""
    sources = manifest.get("sources")
    if not isinstance(sources, dict) or not sources:
        raise InvalidManifest("manifesto sem 'sources'")

    if not requested or requested in ("recommended", "auto"):
        name = manifest.get("recommended")
        if not isinstance(name, str) or name not in sources:
            raise InvalidManifest("'recommended' ausente ou nao existe em 'sources'")
        return name

    if requested not in sources:
        raise InvalidManifest(
            "modelo '%s' nao esta' no manifesto (disponiveis: %s)"
            % (requested, ", ".join(sorted(sources)))
        )
    return requested


def _validate_entry(name: str, entry: Any) -> dict[str, Any]:
    """Confere os campos que o workflow consome antes de devolver a entrada."""
    if not isinstance(entry, dict):
        raise InvalidManifest("entrada '%s' deve ser um objeto" % name)

    for field in REQUIRED_FIELDS:
        value = entry.get(field)
        if not isinstance(value, str) or not value.strip():
            raise InvalidManifest("entrada '%s' sem o campo '%s'" % (name, field))

    url = entry["url"]
    if not url.startswith(("https://", "http://")):
        raise InvalidManifest("entrada '%s': url deve ser http(s)" % name)

    save_as = entry["save_as"]
    if "/" in save_as or save_as in (".", ".."):
        raise InvalidManifest("entrada '%s': save_as deve ser um nome de arquivo" % name)
    if not save_as.endswith(".gguf"):
        raise InvalidManifest("entrada '%s': save_as deve terminar em .gguf" % name)

    sha = entry.get("sha256")
    if sha is not None and (not isinstance(sha, str) or not SHA256_RE.match(sha)):
        raise InvalidManifest("entrada '%s': sha256 deve ter 64 hexadecimais" % name)

    size = entry.get("size_bytes")
    if size is not None:
        if not isinstance(size, int) or size <= 0:
            raise InvalidManifest("entrada '%s': size_bytes deve ser inteiro positivo" % name)

    return entry


def _models_json_expectation(models_path: Path, model_name: str) -> str | None:
    """Basename de ``model_file`` da entrada correspondente em models.json."""
    try:
        payload = _load_json(models_path, "models.json")
    except InvalidManifest:
        return None

    for model in payload.get("models") or []:
        if not isinstance(model, dict):
            continue
        if model.get("name") != model_name:
            continue
        model_file = model.get("model_file")
        if isinstance(model_file, str) and model_file:
            return Path(model_file).name
    return None


def _human(size: int | None) -> str:
    """Tamanho legivel (GB decimal, como os anuncios de modelo usam)."""
    if not size:
        return "?"
    return "%.1f GB" % (size / 1_000_000_000)


def _print_list(manifest: dict[str, Any], sources_path: Path) -> None:
    """Tabela simples; o operador le isso para escolher --model."""
    recommended = manifest.get("recommended")
    print("manifesto: %s" % sources_path)
    print("")
    print("%-28s %-34s %-9s %s" % ("modelo", "arquivo", "tamanho", "quant"))
    for name in sorted(manifest["sources"]):
        entry = manifest["sources"][name]
        marker = "*" if name == recommended else " "
        print("%s %-26s %-34s %-9s %s" % (
            marker,
            name,
            entry.get("save_as", "?"),
            _human(entry.get("size_bytes")),
            entry.get("quantization", "?"),
        ))
    print("")
    print("* = recomendado (padrao quando --model nao e' passado)")


def _write_github_output(path: Path, resolved: dict[str, Any]) -> None:
    """Escreve KEY=VALUE no formato que o GitHub Actions entende."""
    fields = ("model", "url", "save_as", "sha256", "size_bytes", "license", "vram_gb")
    lines = []
    for field in fields:
        value = resolved.get(field)
        if value is None:
            value = ""
        lines.append("%s=%s" % (field, value))
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = argparse.ArgumentParser(
        prog="resolve_model",
        description="Resolve o .gguf recomendado pelo repositorio.",
    )
    parser.add_argument("--model", default=None,
                        help="nome do modelo, ou 'recommended'/'auto' (default)")
    parser.add_argument("--list", action="store_true", help="lista os modelos do manifesto")
    parser.add_argument("--json", action="store_true", help="imprime a entrada em JSON")
    parser.add_argument("--print", dest="print_field", default=None,
                        choices=["model", "url", "save_as", "sha256", "size_bytes"],
                        help="imprime apenas um campo (uso em shell)")
    parser.add_argument("--sources", default=str(DEFAULT_SOURCES),
                        help=f"manifesto (default {DEFAULT_SOURCES})")
    parser.add_argument("--models", default=str(DEFAULT_MODELS),
                        help=f"registry (default {DEFAULT_MODELS})")
    parser.add_argument("--github-output", default=None,
                        help="arquivo $GITHUB_OUTPUT para exportar os campos")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; devolve o exit code do contrato."""
    args = _parse_args(argv)
    sources_path = Path(args.sources)

    try:
        manifest = _load_json(sources_path, "manifesto de modelos")

        if args.list:
            if not isinstance(manifest.get("sources"), dict):
                raise InvalidManifest("manifesto sem 'sources'")
            for name, entry in manifest["sources"].items():
                _validate_entry(name, entry)
            _print_list(manifest, sources_path)
            return EXIT_OK

        name = _resolve_name(manifest, args.model)
        entry = _validate_entry(name, manifest["sources"][name])
    except InvalidManifest as exc:
        print("erro: %s" % exc, file=sys.stderr)
        return EXIT_INVALID

    expected = _models_json_expectation(Path(args.models), name)
    match = None
    if expected is not None:
        match = expected == entry["save_as"]
        if not match:
            # Nao e' fatal: o operador pode estar preparando um modelo novo e
            # ainda nao ter atualizado models.json. Mas embutir o arquivo com
            # outro nome deixa o llama-server sem achar o modelo no boot.
            print(
                "aviso: %s salva como '%s' mas config/models.json espera '%s'"
                % (name, entry["save_as"], expected),
                file=sys.stderr,
            )

    resolved: dict[str, Any] = {
        "model": name,
        "url": entry["url"],
        "save_as": entry["save_as"],
        "sha256": entry.get("sha256", ""),
        "size_bytes": entry.get("size_bytes", ""),
        "license": entry.get("license", ""),
        "vram_gb": entry.get("vram_gb", ""),
        "matches_models_json": match,
    }

    if args.github_output:
        _write_github_output(Path(args.github_output), resolved)

    if args.print_field:
        print(resolved[args.print_field])
        return EXIT_OK

    if args.json:
        print(json.dumps(resolved, indent=2, ensure_ascii=True))
        return EXIT_OK

    print("%s -> %s (%s, sha256=%s)" % (
        name,
        resolved["save_as"],
        _human(entry.get("size_bytes")),
        (resolved["sha256"] or "nao declarado")[:16],
    ))
    print("url: %s" % resolved["url"])
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
