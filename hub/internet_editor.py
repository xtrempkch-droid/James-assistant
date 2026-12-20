"""Liga e desliga a busca externa pelo painel (``/config/internet.yaml``).

O Hub le' ``internet.yaml`` a cada requisicao (``hub.web.WebLookup``), entao
trocar ``enabled`` aqui tem efeito imediato -- sem reiniciar o Hub. O painel e'
o outro processo com escrita em ``/config`` (ver ``admin.service``).

A edicao preserva o resto do arquivo (``default_city``, ``timeout_s``,
``providers`` e comentarios): so' a linha ``enabled:`` e' trocada. Antes de
gravar, o texto novo passa pelo MESMO parser do Hub (``_parse_yaml_minimal``) e
precisa devolver o conteudo anterior com apenas ``enabled`` alterado. Se nao
devolver -- ou se o arquivo atual estiver invalido -- grava-se uma configuracao
minima valida (o Hub ja' tratava o arquivo invalido como desligado, entao nada
util se perde).

Por que nao um YAML arbitrario: um arquivo quebrado desliga a busca em
silencio (o Hub registra "internet.yaml ilegivel" e segue sem consultas). O
botao do painel e' justamente a forma de o usuario corrigir isso sem terminal.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

from hub.greetings import _parse_yaml_minimal

logger = logging.getLogger(__name__)

# `enabled: valor` no inicio da linha (indentacao capturada) com comentario
# opcional no fim. O `_strip_comments` do parser do Hub so' aceita `#` depois
# de espaco/tab, entao o grupo de comentario exige o mesmo.
_ENABLED_KEY_RE = re.compile(r"^(\s*)enabled\s*:\s*([^#]*?)\s*(#.*)?$")


def _value_text(enabled: bool) -> str:
    """Representacao YAML do booleano."""
    return "true" if enabled else "false"


def _minimal_config(enabled: bool) -> str:
    """Arquivo minimo valido; sem ``providers`` todos ficam ligados (padrao)."""
    return (
        "# Consultas externas (internet) — controlado pelo painel do "
        "James-assistant.\n"
        "# Desligado: nenhuma consulta sai da casa. Ligado: o assistente pode\n"
        "# consultar clima, câmbio, Wikipédia e obras literárias em fontes\n"
        "# públicas (veja config/internet.example.yaml para default_city,\n"
        "# timeout_s e providers).\n"
        f"enabled: {_value_text(enabled)}\n"
    )


def _edit_enabled_line(text: str, enabled: bool) -> str | None:
    """Troca o valor da chave ``enabled:`` de topo, preservando o resto.

    Devolve ``None`` quando a linha existe mas nao tem o formato
    ``chave: valor [comentario]`` -- nesse caso quem chamou reescreve o arquivo
    minimo em vez de tentar adivinhar.
    """
    value = _value_text(enabled)
    lines = text.splitlines()
    root_indent: int | None = None
    target: int | None = None
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        line_indent = len(line) - len(line.lstrip(" \t"))
        if root_indent is None:
            root_indent = line_indent
        if (target is None and line_indent == root_indent
                and re.match(r"^\s*enabled\s*:", line)):
            target = index
    if target is not None:
        match = _ENABLED_KEY_RE.match(lines[target])
        if match is None:
            return None
        indent, _old, comment = match.groups()
        suffix = f"  {comment}" if comment else ""
        lines[target] = f"{indent}enabled: {value}{suffix}"
        return "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    prefix = " " * (root_indent or 0)
    if text and not text.endswith("\n"):
        text += "\n"
    return text + f"{prefix}enabled: {value}\n"


class InternetEditor:
    """Estado e troca do ``enabled`` de ``internet.yaml`` para o painel."""

    def __init__(self, path: str | Path) -> None:
        """Guarda o caminho; nada e' lido ate' o primeiro uso."""
        self._path = Path(path)

    @property
    def path(self) -> Path:
        """Caminho do arquivo editado."""
        return self._path

    def read(self) -> dict:
        """Estado do arquivo no formato que o painel usa.

        ``valid: False`` quando o YAML nao parseia (o Hub o trata como
        desligado); ``exists: False`` quando nao ha' arquivo nenhum. Em ambos
        os casos ``enabled`` e' ``False``, igual ao que o Hub faria.
        """
        result: dict = {"enabled": False, "exists": False, "valid": True,
                        "providers": {}, "error": ""}
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return result
        except OSError as exc:
            result.update(exists=True, valid=False, error=str(exc))
            return result
        result["exists"] = True
        try:
            payload = _parse_yaml_minimal(text)
        except ValueError as exc:
            result.update(valid=False, error=str(exc))
            return result
        enabled_raw = payload.get("enabled", False)
        result["enabled"] = enabled_raw if isinstance(enabled_raw, bool) else False
        providers = payload.get("providers")
        if isinstance(providers, dict):
            result["providers"] = {str(key): value is not False
                                   for key, value in providers.items()}
        return result

    def _build_text(self, enabled: bool) -> str:
        """Texto novo do arquivo: preserva o atual quando da' para validar."""
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return _minimal_config(enabled)
        except OSError as exc:
            raise ValueError(f"{self._path}: nao foi possivel ler ({exc})") from None
        edited = _edit_enabled_line(text, enabled)
        if edited is not None:
            try:
                before = _parse_yaml_minimal(text)
                after = _parse_yaml_minimal(edited)
            except ValueError:
                before = after = None
            if before is not None and after is not None:
                expected = dict(before)
                expected["enabled"] = enabled
                if after == expected:
                    return edited
        logger.warning("%s nao pode ser editado sem perder o conteudo; "
                       "gravando configuracao minima", self._path)
        return _minimal_config(enabled)

    def set_enabled(self, enabled: bool) -> dict:
        """Liga/desliga a busca externa; devolve o estado resultante.

        ``ValueError`` se ``enabled`` nao for booleano -- o arquivo fica
        intacto nesse caso.
        """
        if not isinstance(enabled, bool):
            raise ValueError("enabled deve ser booleano (true ou false)")
        text = self._build_text(enabled)
        try:
            parsed = _parse_yaml_minimal(text)
        except ValueError as exc:
            raise ValueError(
                f"o YAML gerado nao e' aceito pelo Hub ({exc})") from None
        if parsed.get("enabled") is not enabled:
            raise ValueError(
                "o YAML gerado nao devolveu o valor pedido para enabled")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.chmod(tmp, 0o640)
        os.replace(tmp, self._path)
        logger.info("internet.yaml gravado: enabled=%s", _value_text(enabled))
        return self.read()
