"""Catalogo de downloads do painel: modelos do Kokoro e o `.gguf` recomendado.

Duas origens:

``model-sources.json``
    Manifesto que ja' existia no repositorio (usado pelo build de imagem). Tem a
    URL, o ``sha256`` e o ``save_as`` do `.gguf` recomendado. O painel reusa esse
    arquivo em vez de manter uma segunda lista para divergir.

``component-sources.json``
    Manifesto novo, dos arquivos que nao sao `.gguf`. Para o Kokoro ele aponta
    para as releases do `thewh1teagle/kokoro-onnx`, e a versao e' resolvida em
    tempo de execucao (a mais recente que tenha os arquivos necessarios).

**Por que resolver a versao em vez de fixar a URL.** O pedido e' "sempre a
versao mais atual". Fixar o link faria o painel baixar um modelo velho para
sempre. A resolucao consulta a API de releases e escolhe a mais nova.

**Por que cachear.** A API do GitHub sem autenticacao permite 60 requisicoes por
hora por IP. O painel carrega a lista a cada abertura de aba; sem cache, tres
pessoas olhando o painel esgotariam a cota. O resultado fica em disco por 6
horas, e um ``403`` (cota esgotada) cai para a versao fixa do manifesto em vez
de quebrar a tela.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
CACHE_TTL_S = 6 * 3600
# Quando a consulta falha (maquina sem internet, cota da API esgotada) guardamos
# a falha por menos tempo. Sem isso cada abertura do painel pagava o timeout
# inteiro: medido no servidor real, GET /admin levava 5011 ms -- 5 s de tela em
# branco por nao ter internet. Com o cache negativo volta a ser instantaneo.
FAILURE_TTL_S = 300
HTTP_TIMEOUT_S = 15.0
USER_AGENT = "James-assistant/1.0"
COMPONENT_SOURCES_FILE = "component-sources.json"
MODEL_SOURCES_FILE = "model-sources.json"


@dataclass
class DownloadItem:
    """Um arquivo a baixar."""

    name: str
    url: str
    save_as: str
    size_bytes: int = 0
    sha256: str = ""
    required: bool = True

    def as_dict(self) -> dict:
        """Forma serializavel para o painel."""
        return {"name": self.name, "url": self.url, "save_as": self.save_as,
                "size_bytes": self.size_bytes, "sha256": self.sha256,
                "required": self.required}


@dataclass
class ReleaseResolution:
    """Resultado da resolucao: qual versao e quais arquivos."""

    component_id: str
    tag: str
    source: str          # "github" (consulta agora) | "cache" | "fallback"
    items: list[DownloadItem] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        """Soma dos tamanhos conhecidos."""
        return sum(item.size_bytes for item in self.items)

    def as_dict(self) -> dict:
        """Forma serializavel para o painel."""
        return {"component_id": self.component_id, "tag": self.tag,
                "source": self.source, "notes": self.notes,
                "total_bytes": self.total_bytes,
                "items": [item.as_dict() for item in self.items]}


def _read_json(path: Path) -> dict:
    """Le um JSON; ``{}`` quando ausente ou invalido."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("%s ilegivel (%s)", path, exc)
        return {}
    return payload if isinstance(payload, dict) else {}


class Catalog:
    """Resolve o que baixar, com cache em disco e queda para o manifesto."""

    def __init__(self, config_dir: str | Path, cache_dir: str | Path,
                 timeout: float = HTTP_TIMEOUT_S) -> None:
        """Guarda os caminhos; nada e' lido ate' o primeiro uso."""
        self._config_dir = Path(config_dir)
        self._cache_path = Path(cache_dir) / "catalog-cache.json"
        self._timeout = timeout

    # -- manifestos --------------------------------------------------------

    def component_sources(self) -> dict:
        """Conteudo de ``component-sources.json``."""
        return _read_json(self._config_dir / COMPONENT_SOURCES_FILE)

    def model_sources(self) -> dict:
        """Conteudo de ``model-sources.json``."""
        sources = _read_json(self._config_dir / MODEL_SOURCES_FILE)
        if not sources:
            # O build de imagem tem o arquivo no repositorio; numa instalacao
            # antiga ele pode nao ter sido copiado para /config.
            sources = _read_json(Path(__file__).resolve().parent.parent
                                 / "config" / MODEL_SOURCES_FILE)
        return sources

    # -- modelos de linguagem ---------------------------------------------

    def recommended_model(self) -> DownloadItem | None:
        """O `.gguf` marcado como recomendado, ou ``None``."""
        manifest = self.model_sources()
        sources = manifest.get("sources")
        if not isinstance(sources, dict):
            return None
        name = manifest.get("recommended")
        entry = sources.get(name) if isinstance(name, str) else None
        if not isinstance(entry, dict):
            # Sem "recommended": usa a primeira entrada valida.
            for candidate in sources.values():
                if isinstance(candidate, dict) and candidate.get("url"):
                    entry = candidate
                    break
        if not isinstance(entry, dict) or not entry.get("url"):
            return None
        save_as = str(entry.get("save_as") or "")
        if not save_as:
            save_as = str(entry["url"]).rsplit("/", 1)[-1].split("?")[0]
        return DownloadItem(name=str(name or save_as), url=str(entry["url"]),
                            save_as=save_as,
                            size_bytes=int(entry.get("size_bytes") or 0),
                            sha256=str(entry.get("sha256") or ""))

    def model_catalog(self) -> list[dict]:
        """Todos os `.gguf` do manifesto, para o seletor do painel."""
        manifest = self.model_sources()
        sources = manifest.get("sources")
        if not isinstance(sources, dict):
            return []
        recommended = manifest.get("recommended")
        items = []
        for name, entry in sources.items():
            if not isinstance(entry, dict) or not entry.get("url"):
                continue
            items.append({"name": str(name),
                          "description": str(entry.get("description") or ""),
                          "save_as": str(entry.get("save_as") or ""),
                          "size_bytes": int(entry.get("size_bytes") or 0),
                          "quantization": str(entry.get("quantization") or ""),
                          "vram_gb": entry.get("vram_gb"),
                          "recommended": name == recommended})
        return items

    def model_by_name(self, name: str) -> DownloadItem | None:
        """Um `.gguf` especifico do manifesto pelo nome da entrada."""
        manifest = self.model_sources()
        sources = manifest.get("sources")
        entry = sources.get(name) if isinstance(sources, dict) else None
        if not isinstance(entry, dict) or not entry.get("url"):
            return None
        save_as = str(entry.get("save_as") or "") or \
            str(entry["url"]).rsplit("/", 1)[-1].split("?")[0]
        return DownloadItem(name=name, url=str(entry["url"]), save_as=save_as,
                            size_bytes=int(entry.get("size_bytes") or 0),
                            sha256=str(entry.get("sha256") or ""))

    # -- componentes (Kokoro) ---------------------------------------------

    def _component_config(self, component_id: str) -> dict:
        """Bloco do componente em ``component-sources.json``."""
        components = self.component_sources().get("components")
        if not isinstance(components, dict):
            return {}
        block = components.get(component_id)
        return block if isinstance(block, dict) else {}

    def _read_cache(self, component_id: str) -> dict:
        """Entrada de cache ainda valida, ou ``{}``.

        Uma falha registrada vale ``FAILURE_TTL_S``; um sucesso vale
        ``CACHE_TTL_S``.
        """
        cache = _read_json(self._cache_path)
        entry = cache.get(component_id)
        if not isinstance(entry, dict):
            return {}
        ttl = FAILURE_TTL_S if entry.get("_failed") else CACHE_TTL_S
        if time.time() - float(entry.get("_cached_ts") or 0) > ttl:
            return {}
        return entry

    def _write_cache(self, component_id: str, payload: dict) -> None:
        """Grava a resolucao em cache (best-effort)."""
        cache = _read_json(self._cache_path)
        payload = dict(payload)
        payload["_cached_ts"] = time.time()
        cache[component_id] = payload
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._cache_path.with_name(self._cache_path.name + ".tmp")
            tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
            tmp.replace(self._cache_path)
        except OSError as exc:
            # Nao e' detalhe: sem o cache o painel pagina em 5 s (o timeout da
            # API). Ja' passou despercebido uma vez por estar em debug.
            logger.warning("%s: nao consegui gravar o cache do catalogo: %s",
                           self._cache_path, exc)

    def _github_releases(self, repo: str) -> list[dict]:
        """Lista de releases do repositorio (pode levantar ``DownloadError``)."""
        request = urllib.request.Request(
            f"{GITHUB_API}/repos/{repo}/releases?per_page=30",
            headers={"User-Agent": USER_AGENT,
                     "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(request, timeout=self._timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return payload if isinstance(payload, list) else []

    def resolve_component(self, component_id: str, refresh: bool = False
                          ) -> ReleaseResolution:
        """Resolve quais arquivos baixar para ``component_id``.

        Ordem: cache valido -> consulta a API -> versao fixa do manifesto. Nunca
        levanta: uma falha de rede vira ``notes`` e a versao fixa e' usada, para
        o painel continuar mostrando o botao em vez de uma tela vazia.
        """
        block = self._component_config(component_id)
        release = block.get("release") if isinstance(block.get("release"), dict) else {}
        repo = str(release.get("repo") or "")
        pattern = str(release.get("tag_pattern") or "")
        fallback_tag = str(release.get("fallback_tag") or "")
        assets = release.get("assets") if isinstance(release.get("assets"), list) else []

        if not repo or not assets:
            return ReleaseResolution(component_id, "", "fallback", [],
                                     ["manifesto sem 'release.repo'/'assets'"])

        if not refresh:
            cached = self._read_cache(component_id)
            if cached.get("_failed"):
                return ReleaseResolution(
                    component_id, fallback_tag, "fallback",
                    _items_from_fallback(repo, fallback_tag, assets),
                    [str(cached.get("_note") or "sem acesso a internet")])
            if cached and cached.get("tag"):
                return ReleaseResolution(component_id, str(cached["tag"]), "cache",
                                         _items_from_assets(cached.get("assets"), assets),
                                         ["versao em cache (6 h)"])

        notes: list[str] = []
        try:
            releases = self._github_releases(repo)
            chosen = _pick_release(releases, pattern, assets)
            if chosen is None:
                notes.append("nenhuma release publica com os arquivos esperados; "
                             f"usando a versao fixa {fallback_tag}")
            else:
                tag = str(chosen.get("tag_name") or "")
                items = _items_from_release(chosen, assets)
                if all(item.url for item in items):
                    self._write_cache(component_id, {
                        "tag": tag,
                        "assets": [item.as_dict() for item in items]})
                    notes.append("versao mais recente encontrada na API")
                    return ReleaseResolution(component_id, tag, "github", items, notes)
                notes.append("release sem os arquivos completos; usando a versao fixa")
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                notes.append("cota da API do GitHub esgotada; usando a versao fixa")
            else:
                notes.append(f"API do GitHub respondeu HTTP {exc.code}; "
                             "usando a versao fixa")
            logger.warning("resolucao de %s falhou: HTTP %s", component_id, exc.code)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            notes.append("sem acesso a internet para checar a versao nova; "
                         "usando a versao fixa")
            logger.warning("resolucao de %s falhou: %s", component_id, exc)

        self._write_cache(component_id, {"_failed": True,
                                         "_note": notes[-1] if notes else ""})
        items = _items_from_fallback(repo, fallback_tag, assets)
        return ReleaseResolution(component_id, fallback_tag, "fallback", items, notes)


def _pick_release(releases: list[dict], pattern: str,
                  assets: list) -> dict | None:
    """A release mais recente, publica e completa, cujo tag casa com ``pattern``."""
    required = [str(a.get("name")) for a in assets
                if isinstance(a, dict) and a.get("required", True)]
    regex = re.compile(pattern) if pattern else None
    for release in releases:
        if not isinstance(release, dict):
            continue
        if release.get("draft") or release.get("prerelease"):
            continue
        tag = str(release.get("tag_name") or "")
        if regex is not None and not regex.match(tag):
            continue
        names = {str(asset.get("name")) for asset in release.get("assets") or []
                 if isinstance(asset, dict)}
        if all(name in names for name in required):
            return release
    return None


def _items_from_release(release: dict, assets: list) -> list[DownloadItem]:
    """Converte os assets da release em ``DownloadItem``."""
    by_name = {str(asset.get("name")): asset
               for asset in release.get("assets") or []
               if isinstance(asset, dict)}
    items: list[DownloadItem] = []
    for spec in assets:
        if not isinstance(spec, dict):
            continue
        name = str(spec.get("name") or "")
        asset = by_name.get(name)
        if asset is None:
            continue
        digest = str(asset.get("digest") or "")
        sha256 = digest.split(":", 1)[1] if digest.startswith("sha256:") else ""
        items.append(DownloadItem(
            name=name,
            url=str(asset.get("browser_download_url") or ""),
            save_as=str(spec.get("save_as") or name),
            size_bytes=int(asset.get("size") or 0),
            sha256=sha256,
            required=bool(spec.get("required", True))))
    return items


def _items_from_assets(cached_assets: object, assets: list) -> list[DownloadItem]:
    """Reconstroi ``DownloadItem`` a partir do cache."""
    items: list[DownloadItem] = []
    for entry in cached_assets if isinstance(cached_assets, list) else []:
        if not isinstance(entry, dict) or not entry.get("url"):
            continue
        items.append(DownloadItem(
            name=str(entry.get("name") or ""), url=str(entry["url"]),
            save_as=str(entry.get("save_as") or entry.get("name") or ""),
            size_bytes=int(entry.get("size_bytes") or 0),
            sha256=str(entry.get("sha256") or ""),
            required=bool(entry.get("required", True))))
    if not items:
        return []
    return items


def _items_from_fallback(repo: str, tag: str, assets: list) -> list[DownloadItem]:
    """Monta as URLs a partir do padrao de release fixo do manifesto."""
    items: list[DownloadItem] = []
    for spec in assets:
        if not isinstance(spec, dict):
            continue
        name = str(spec.get("name") or "")
        if not name:
            continue
        items.append(DownloadItem(
            name=name,
            url=f"https://github.com/{repo}/releases/download/{tag}/{name}"
            if repo and tag else "",
            save_as=str(spec.get("save_as") or name),
            size_bytes=0, sha256="",
            required=bool(spec.get("required", True))))
    return items
