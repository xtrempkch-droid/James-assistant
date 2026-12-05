#!/usr/bin/env python3
"""
generate.py — Pipeline de geração de código a partir do GDS.

Lê manifest.yaml, monta prompt por template, chama API (ou imprime),
valida output, escreve com header de rastreio. Idempotente por hash
do prompt. Nunca sobrescreve arquivo válido com output inválido.

Uso:
  python generate.py --list
  python generate.py --all
  python generate.py --file hub/routing.py
  python generate.py --file hub/routing.py --mode=print
  python generate.py --all --dry-run
  python generate.py --all --force  # ignora hash, regenera tudo

Variáveis de ambiente:
  DEEPSEEK_API_KEY   — obrigatória em --mode=api (default)

Requer: Python 3.10+, stdlib only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

# Local imports
TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent.parent
sys.path.insert(0, str(TOOLS_DIR))
from validate import validate_json_schema  # noqa: E402

MANIFEST_PATH = TOOLS_DIR / "manifest.yaml"
PROMPTS_DIR = TOOLS_DIR / "prompts"
LOG_PATH = TOOLS_DIR / "generation.log"
GDS_PATH = REPO_ROOT / "doc" / "GDS.md"

API_URL = "https://api.deepseek.com/v1/chat/completions"
API_MODEL = "deepseek-coder"
API_TIMEOUT = 180
API_MAX_RETRIES = 5


# ---------------------------------------------------------------- YAML mínimo
# PyYAML não está na stdlib. Para o manifest (subset simples de YAML), parseamos
# um formato restrito: chave: valor, listas com "- ", dicts aninhados por indent.
# Se precisar de YAML completo, escreva um parser separado — o manifest não exige.

def _parse_yaml_minimal(text: str) -> dict | list:
    """Parser de subset YAML usado no manifest. Sem âncoras, sem tags, sem multi-line.

    Suporta: mapas, listas, strings, ints, bools, null, dicts e listas aninhados.
    Não suporta: |, >, &, *, multi-doc.
    """
    lines = [l for l in text.splitlines() if l.strip() and not l.strip().startswith("#")]

    def parse_block(lines: list[str], indent: int) -> dict | list:
        if not lines:
            return {}
        first = lines[0]
        is_list = first.lstrip().startswith("- ")
        out: dict | list = [] if is_list else {}
        i = 0
        while i < len(lines):
            line = lines[i]
            cur_indent = len(line) - len(line.lstrip())
            if cur_indent < indent:
                break
            if cur_indent > indent:
                i += 1
                continue
            content = line.strip()
            if is_list and content.startswith("- "):
                item_content = content[2:].strip()
                if not item_content:
                    # item é um bloco aninhado
                    nested = []
                    j = i + 1
                    while j < len(lines):
                        ni = len(lines[j]) - len(lines[j].lstrip())
                        if ni <= indent:
                            break
                        nested.append(lines[j])
                        j += 1
                    sub_indent = len(nested[0]) - len(nested[0].lstrip()) if nested else indent + 2
                    out.append(parse_block(nested, sub_indent))
                    i = j
                elif ":" in item_content and not item_content.startswith(("http", "'", '"')):
                    # item é um dict inline "k: v" ou início de dict
                    key, _, val = item_content.partition(":")
                    key = key.strip()
                    val = val.strip()
                    if val:
                        item = {key: _scalar(val)}
                        # continua lendo sub-chaves do mesmo item
                        j = i + 1
                        while j < len(lines):
                            ni = len(lines[j]) - len(lines[j].lstrip())
                            if ni <= indent:
                                break
                            sub = lines[j].strip()
                            if ":" in sub:
                                k2, _, v2 = sub.partition(":")
                                item[k2.strip()] = _scalar(v2.strip())
                            j += 1
                        out.append(item)
                        i = j
                    else:
                        # dict aninhado
                        nested = []
                        j = i + 1
                        while j < len(lines):
                            ni = len(lines[j]) - len(lines[j].lstrip())
                            if ni <= indent:
                                break
                            nested.append(lines[j])
                            j += 1
                        sub_indent = len(nested[0]) - len(nested[0].lstrip()) if nested else indent + 4
                        item = {key: parse_block(nested, sub_indent)}
                        # continua lendo chaves irmãs do mesmo item (mesmo indent do nested)
                        j2 = j
                        while j2 < len(lines):
                            ni = len(lines[j2]) - len(lines[j2].lstrip())
                            if ni <= indent:
                                break
                            # é uma chave irmã do dict aninhado? só se estiver no mesmo nível
                            break
                        out.append(item)
                        i = j2
                else:
                    out.append(_scalar(item_content))
                    i += 1
            else:
                key, _, val = content.partition(":")
                key = key.strip()
                val = val.strip()
                if val:
                    out[key] = _scalar(val)
                    i += 1
                else:
                    nested = []
                    j = i + 1
                    while j < len(lines):
                        ni = len(lines[j]) - len(lines[j].lstrip())
                        if ni <= indent:
                            break
                        nested.append(lines[j])
                        j += 1
                    sub_indent = len(nested[0]) - len(nested[0].lstrip()) if nested else indent + 2
                    out[key] = parse_block(nested, sub_indent)
                    i = j
        return out

    return parse_block(lines, 0)


def _scalar(s: str):
    if s.startswith('"') and s.endswith('"'):
        return s[1:-1]
    if s.startswith("'") and s.endswith("'"):
        return s[1:-1]
    if s in ("null", "~"):
        return None
    if s.lower() == "true":
        return True
    if s.lower() == "false":
        return False
    if s.startswith("[") and s.endswith("]"):
        return [_scalar(x.strip()) for x in s[1:-1].split(",") if x.strip()]
    if s.startswith("{") and s.endswith("}"):
        # dict inline simples
        inner = s[1:-1]
        out = {}
        for pair in _split_top(inner, ","):
            k, _, v = pair.partition(":")
            out[_scalar(k.strip())] = _scalar(v.strip())
        return out
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        pass
    return s


def _split_top(s: str, sep: str) -> list[str]:
    """Split respeitando colchetes e chaves."""
    out, buf, depth = [], [], 0
    for ch in s:
        if ch in "[{(":
            depth += 1
        elif ch in "]})":
            depth -= 1
        if ch == sep and depth == 0:
            out.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        out.append("".join(buf))
    return out


def load_manifest(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    data = _parse_yaml_minimal(text)
    if not isinstance(data, list):
        raise ValueError(f"manifest {path} deve ser uma lista no topo")
    return data


# ---------------------------------------------------------------- GDS sections

def extract_gds_sections(gds_text: str, sections: list[int]) -> str:
    """Extrai seções '## N.' do GDS, preservando markdown."""
    if not sections:
        return ""
    wanted = set(sections)
    out_chunks: list[str] = []
    current: int | None = None
    buf: list[str] = []
    for line in gds_text.splitlines():
        m = re.match(r"^## (\d+)\.", line)
        if m:
            if current in wanted:
                out_chunks.append("\n".join(buf).strip())
            current = int(m.group(1))
            buf = [line] if current in wanted else []
        elif current in wanted:
            buf.append(line)
    if current in wanted:
        out_chunks.append("\n".join(buf).strip())
    return "\n\n".join(out_chunks)


# ---------------------------------------------------------------- Prompt

def build_prompt(entry: dict, gds_text: str) -> str:
    template_path = PROMPTS_DIR / f"{entry['type']}.md"
    if not template_path.exists():
        raise FileNotFoundError(f"template não encontrado: {template_path}")

    template = template_path.read_text(encoding="utf-8")
    gds_block = extract_gds_sections(gds_text, entry.get("gds_sections", []))

    schemas_block = ""
    for schema_rel in entry.get("schemas", []):
        schema_path = REPO_ROOT / schema_rel
        if schema_path.exists():
            schemas_block += f"\n\n### {schema_rel}\n\n```json\n{schema_path.read_text(encoding='utf-8')}\n```"

    contracts_block = ""
    if entry.get("contracts"):
        contracts_block = "\n".join(f"- `{c}`" for c in entry["contracts"])

    values_block = ""
    if entry.get("values"):
        values_block = json.dumps(entry["values"], ensure_ascii=False, indent=2)

    prompt = template
    replacements = {
        "{{output_path}}": entry["output"],
        "{{gds_sections}}": gds_block,
        "{{schemas}}": schemas_block,
        "{{contracts}}": contracts_block,
        "{{values}}": values_block,
        "{{extra}}": entry.get("extra", ""),
        "{{gds_version}}": "1.0.0",
    }
    for k, v in replacements.items():
        prompt = prompt.replace(k, v)
    return prompt


# ---------------------------------------------------------------- API

def call_api(prompt: str, model: str = API_MODEL, max_tokens: int = 8000) -> str:
    api_key = os.environ.get("DEEPSEEK_API_KEY")
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY não definida no ambiente")
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.0,
        "max_tokens": max_tokens,
    }).encode("utf-8")
    req = urllib.request.Request(
        API_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    last_err: Exception | None = None
    for attempt in range(API_MAX_RETRIES):
        try:
            with urllib.request.urlopen(req, timeout=API_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (429, 500, 502, 503, 504):
                wait = min(60, 2 ** attempt * 5)
                print(f"  [retry] HTTP {e.code} — aguardando {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = e
            wait = min(60, 2 ** attempt * 5)
            print(f"  [retry] {type(e).__name__} — aguardando {wait}s", file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError(f"falha após {API_MAX_RETRIES} tentativas: {last_err}")


# ---------------------------------------------------------------- Pós-processamento

def strip_fences(content: str) -> str:
    content = content.strip()
    if content.startswith("```"):
        nl = content.find("\n")
        if nl > 0:
            content = content[nl + 1:]
    if content.endswith("```"):
        content = content[:-3].rstrip()
    return content


def add_header(content: str, ext: str, entry: dict) -> str:
    version = "1.0.0"
    sections = ",".join(str(s) for s in entry.get("gds_sections", []))
    marker = f"GENERATED from GDS v{version} §{sections} — review required"
    if ext == ".py":
        return f"# {marker}\n{content}\n"
    if ext == ".yaml" or ext == ".yml":
        return f"# {marker}\n{content}\n"
    if ext in (".json",):
        # JSON não suporta comentário. Adicionamos _generated como chave.
        try:
            data = json.loads(content)
            if isinstance(data, dict):
                data["_generated"] = marker
                return json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        except json.JSONDecodeError:
            pass
        return content
    if ext in (".service", ".timer"):
        return f"# {marker}\n{content}\n"
    return content


# ---------------------------------------------------------------- Validação

def validate_output(path: Path, entry: dict) -> tuple[bool, str]:
    ext = path.suffix
    content = path.read_text(encoding="utf-8")

    if ext == ".py":
        import py_compile
        try:
            with tempfile.NamedTemporaryFile(suffix=".pyc", delete=True) as tmp:
                py_compile.compile(str(path), cfile=tmp.name, doraise=True)
            return True, ""
        except py_compile.PyCompileError as e:
            return False, f"py_compile: {e}"

    if ext == ".json":
        try:
            data = json.loads(content)
        except json.JSONDecodeError as e:
            return False, f"json: {e}"
        for schema_rel in entry.get("schemas", []):
            schema_path = REPO_ROOT / schema_rel
            if schema_path.exists():
                schema = json.loads(schema_path.read_text(encoding="utf-8"))
                errors = validate_json_schema(data, schema)
                if errors:
                    return False, "schema: " + "; ".join(errors[:5])
        return True, ""

    if ext in (".yaml", ".yml"):
        try:
            _parse_yaml_minimal(content)
            return True, ""
        except Exception as e:
            return False, f"yaml: {e}"

    return True, ""  # .service/.timer: validação textual apenas


# ---------------------------------------------------------------- Log

def log_write(entry: dict, prompt_hash: str, status: str, detail: str = "") -> None:
    line = json.dumps({
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "output": entry["output"],
        "prompt_hash": prompt_hash,
        "status": status,
        "detail": detail,
    }, ensure_ascii=False)
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def log_lookup(entry: dict) -> str | None:
    """Retorna o prompt_hash da última entrada 'ok' para este output, ou None."""
    if not LOG_PATH.exists():
        return None
    for line in reversed(LOG_PATH.read_text(encoding="utf-8").splitlines()):
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("output") == entry["output"] and rec.get("status") == "ok":
            return rec.get("prompt_hash")
    return None


# ---------------------------------------------------------------- Comandos

def cmd_list(manifest: list[dict]) -> int:
    for e in manifest:
        review = " [REVIEW]" if e.get("review_required") else ""
        print(f"  {e['output']:50s}  type={e['type']:20s}{review}")
    return 0


def cmd_generate(entry: dict, gds_text: str, mode: str, force: bool, dry_run: bool) -> int:
    output_rel = entry["output"]
    output_abs = REPO_ROOT / output_rel
    ext = output_abs.suffix

    prompt = build_prompt(entry, gds_text)
    prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]

    if not force and output_abs.exists():
        last_hash = log_lookup(entry)
        if last_hash == prompt_hash:
            print(f"  [skip] {output_rel} (hash inalterado: {prompt_hash})")
            return 0
        else:
            print(f"  [regen] {output_rel} (hash mudou: {last_hash} -> {prompt_hash})")

    if dry_run:
        print(f"  [dry-run] {output_rel} (hash={prompt_hash})")
        return 0

    if mode == "print":
        print(f"\n{'='*70}\nPROMPT para {output_rel}  (hash={prompt_hash})\n{'='*70}\n")
        print(prompt)
        return 0

    # mode == "api"
    print(f"  [api] {output_rel} — chamando {API_MODEL}...")
    content = call_api(prompt, max_tokens=entry.get("max_tokens", 8000))
    content = strip_fences(content)
    content = add_header(content, ext, entry)

    # Escreve em arquivo temporário, valida, move se ok
    output_abs.parent.mkdir(parents=True, exist_ok=True)
    tmp = output_abs.with_suffix(output_abs.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")

    ok, err = validate_output(tmp, entry)
    if not ok:
        failed_path = output_abs.with_suffix(output_abs.suffix + ".failed")
        tmp.rename(failed_path)
        log_write(entry, prompt_hash, "failed", err)
        print(f"  [FAIL] {output_rel}: {err}\n        preservado em {failed_path.name}")
        return 1

    tmp.rename(output_abs)
    log_write(entry, prompt_hash, "ok")
    size = output_abs.stat().st_size
    marker = " [REVIEW]" if entry.get("review_required") else ""
    print(f"  [ok]  {output_rel} ({size} bytes){marker}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--file", help="output relativo ao repo, ex: hub/routing.py")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--mode", choices=["api", "print"], default="api")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="ignora hash, regenera")
    args = ap.parse_args()

    if not MANIFEST_PATH.exists():
        print(f"manifest não encontrado: {MANIFEST_PATH}", file=sys.stderr)
        return 2

    manifest = load_manifest(MANIFEST_PATH)

    if args.list:
        return cmd_list(manifest)

    if not GDS_PATH.exists():
        print(f"GDS não encontrado: {GDS_PATH}", file=sys.stderr)
        return 2
    gds_text = GDS_PATH.read_text(encoding="utf-8")

    if args.all:
        targets = manifest
    elif args.file:
        targets = [e for e in manifest if e["output"] == args.file]
        if not targets:
            print(f"arquivo não está no manifest: {args.file}", file=sys.stderr)
            return 2
    else:
        ap.print_help()
        return 0

    failed = 0
    for entry in targets:
        try:
            rc = cmd_generate(entry, gds_text, args.mode, args.force, args.dry_run)
            failed += rc
        except Exception as e:
            print(f"  [ERROR] {entry['output']}: {e}", file=sys.stderr)
            log_write(entry, "?", "error", str(e))
            failed += 1

    print(f"\n{len(targets) - failed}/{len(targets)} ok, {failed} falha(s)")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())