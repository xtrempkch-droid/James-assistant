"""Baixador de arquivos grandes usado pelo painel (`.gguf`, modelos do Kokoro).

**Por que existe:** o Hub nao tem servico de download; os binarios e modelos
vinham por pendrive ou `scp`. O painel passa a oferecer "colar o link" e
"baixar o recomendado", o que exige um cliente HTTP com retomada, progresso e
verificacao -- e, acima de tudo, com controle de destino.

**Onde baixa:** em ``/var/lib/hub/downloads/<id>/``, que o painel (usuario
``hub``) ja' pode escrever. O arquivo **nao** vai direto para ``/models``: essa
pasta e' ``root:hub`` e quem move para la' e' o instalador privilegiado. Assim o
grosso do trabalho (os gigabytes) nao precisa de root.

**Seguranca (SSRF).** O link vem do usuario, e o servidor esta' numa rede com o
proprio Hub, o painel, o roteador e talvez outras maquinas. Sem checagem, um
link como ``http://127.0.0.1:8080/v1/ask`` seria uma requisicao feita *de
dentro* da rede. Por isso:

  - so' ``https://`` e' aceito para rede (``http://`` e ``file://``, nao);
  - o host e' resolvido e **todos** os IPs precisam ser publicos (nada de
    loopback, RFC1918, link-local, CGNAT, multicast ou reservado);
  - cada salto de redirecionamento passa pela mesma checagem (um ``302`` para
    ``http://192.168.0.1`` seria o mesmo ataque);
  - um caminho absoluto local (``/media/pendrive/x.gguf``) e' aceito como
    *copia*, sem rede -- e' o caminho offline de quem traz o arquivo no pendrive.

O download e' retomavel (``Range``) e verifica SHA-256 quando o manifesto
informa o hash.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)

BLOCK_SIZE = 1 << 20  # 1 MiB: progresso suave sem inundar o status
USER_AGENT = "James-assistant/1.0 (+offline home hub)"
SOCKET_TIMEOUT_S = 30.0
PERSIST_INTERVAL_S = 1.0
# Folga sobre o tamanho esperado: o disco precisa caber o arquivo e o sistema
# continuar respirando.
DISK_MARGIN = 1.15

STATE_QUEUED = "queued"
STATE_RUNNING = "running"
STATE_DONE = "done"
STATE_FAILED = "failed"
STATE_CANCELLED = "cancelled"

_FILENAME_SAFE = re.compile(r"^[A-Za-z0-9._+-]{1,120}$")


class DownloadError(Exception):
    """Falha de download com mensagem pronta para o usuario."""


# ------------------------------ validacao ---------------------------------


def _public_address(address: str) -> bool:
    """``True`` quando ``address`` e' um IP publicamente roteavel.

    Recusa tudo o que daria acesso a rede local ou a propria maquina:
    loopback, privado (RFC1918), link-local (inclui metadata de nuvem),
    CGNAT, multicast, reservado e nao especificado.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def validate_url(url: str) -> str:
    """Normaliza e valida ``url``; ``ValueError`` quando nao e' aceitavel.

    Devolve a URL pronta para uso. Caminho absoluto local e' aceito como
    *copia* (sem rede) e volta inalterado.
    """
    text = (url or "").strip()
    if not text:
        raise ValueError("informe um link https:// ou o caminho de um arquivo")

    if text.startswith("/"):
        path = Path(text)
        if not path.is_file():
            raise ValueError(f"{text}: arquivo nao encontrado")
        return text

    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in ("https",):
        raise ValueError(
            "apenas links https:// sao aceitos (nem http://, nem file://). "
            "Para um arquivo que ja' esta' na maquina, informe o caminho "
            "comecando com / (ex.: /media/pendrive/modelo.gguf)")
    if not parts.hostname:
        raise ValueError("o link nao tem host")
    if parts.port is not None and not 1 <= parts.port <= 65535:
        raise ValueError("porta invalida no link")

    host = parts.hostname
    try:
        infos = socket.getaddrinfo(host, parts.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise ValueError(
            f"nao consegui resolver {host!r} ({exc}). Esta maquina parece estar "
            "sem saida para a internet. Use o botao \"Enviar um arquivo do seu "
            "computador\": o arquivo vai pela rede local e nao precisa de "
            "internet em nenhum dos dois lados.") from None
    addresses = {info[4][0] for info in infos}
    if not addresses:
        raise ValueError(f"{host!r} nao resolveu para nenhum endereco")
    blocked = [addr for addr in addresses if not _public_address(addr)]
    if blocked:
        raise ValueError(
            f"{host!r} aponta para um endereco da rede local ({', '.join(sorted(blocked))}); "
            "por seguranca o painel so' baixa de enderecos publicos")
    return text


def safe_filename(name: str) -> str:
    """Valida o nome do arquivo de destino (sem diretorio, sem ``..``)."""
    candidate = (name or "").strip()
    if not candidate or not _FILENAME_SAFE.match(candidate):
        raise ValueError(
            "nome de arquivo invalido: use letras, numeros, ponto, hifen e "
            "sublinhado (ex.: modelo.gguf)")
    return candidate


def filename_from_url(url: str) -> str:
    """Extrai um nome de arquivo aceitavel da URL, ou levanta ``ValueError``."""
    if url.startswith("/"):
        return safe_filename(Path(url).name)
    tail = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
    tail = urllib.parse.unquote(tail)
    try:
        return safe_filename(tail)
    except ValueError:
        raise ValueError(
            "nao consegui deduzir o nome do arquivo a partir do link; "
            "informe o nome desejado (ex.: modelo.gguf)") from None


class _ValidatingRedirect(urllib.request.HTTPRedirectHandler):
    """Segue redirecionamentos apenas para destinos que passariam na validacao."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        try:
            validate_url(newurl)
        except ValueError as exc:
            raise DownloadError(f"redirecionamento recusado: {exc}") from None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener() -> urllib.request.OpenerDirector:
    """Opener com o handler de redirecionamento validante."""
    return urllib.request.build_opener(_ValidatingRedirect)


# ------------------------------- progresso --------------------------------


def _now() -> float:
    return time.time()


class DownloadManager:
    """Gerencia os downloads do painel; um diretorio por trabalho.

    Cada trabalho vive em ``<dir>/<job_id>/``::

        <job_id>/<arquivo>          destino final (so' existe quando terminou)
        <job_id>/<arquivo>.part     download em andamento (retomavel)
        <job_id>/_state.json        estado para o painel ler

    O estado tambem fica em memoria; o JSON existe para sobreviver a um
    restart do painel no meio de um download (o ``.part`` permite retomar).
    """

    def __init__(self, base_dir: str | Path) -> None:
        """Guarda o diretorio base; nao cria nada ate' o primeiro download."""
        self._base = Path(base_dir)
        self._lock = threading.Lock()
        self._jobs: dict[str, dict] = {}
        self._cancel: dict[str, threading.Event] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._load_existing()

    # -- persistencia ------------------------------------------------------

    @property
    def base_dir(self) -> Path:
        """Diretorio onde os downloads ficam."""
        return self._base

    def job_dir(self, job_id: str) -> Path:
        """Diretorio de um trabalho."""
        return self._base / safe_filename(job_id)

    def _ensure_job_dir(self, job_id: str) -> Path:
        """Cria o diretorio do trabalho com uma mensagem util se nao puder.

        ``mkdir`` sem tratamento estoura ``PermissionError`` e o navegador so'
        ve' um "erro 500". A causa e' de instalacao (``downloads/`` nao existe ou
        nao pertence ao usuario ``hub``), e quem le' precisa saber disso.
        """
        directory = self.job_dir(job_id)
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            raise DownloadError(
                f"sem permissao para escrever em {self._base}. Rode como root: "
                "install.sh --services-only  (recria downloads/ com o dono "
                "correto)") from None
        except OSError as exc:
            raise DownloadError(f"nao consegui criar {directory}: {exc}") from None
        return directory

    def _state_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "_state.json"

    def _load_existing(self) -> None:
        """Recupera o estado de downloads anteriores e interrompidos."""
        try:
            entries = sorted(self._base.iterdir())
        except OSError:
            return
        for entry in entries:
            if not entry.is_dir():
                continue
            try:
                payload = json.loads(self._state_path(entry.name).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            if payload.get("state") == STATE_RUNNING:
                # O processo morreu no meio; o .part continua valido.
                payload["state"] = STATE_QUEUED
                payload["message"] = "interrompido; sera' retomado ao reiniciar"
            self._jobs[entry.name] = payload

    def _persist(self, job_id: str, payload: dict) -> None:
        """Grava o estado de forma atomica (best-effort)."""
        try:
            self.job_dir(job_id).mkdir(parents=True, exist_ok=True)
            path = self._state_path(job_id)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            logger.debug("nao consegui gravar o estado de %s: %s", job_id, exc)

    # -- consulta ----------------------------------------------------------

    def status(self, job_id: str) -> dict | None:
        """Copia do estado de um trabalho, ou ``None``."""
        with self._lock:
            found = self._jobs.get(job_id)
            return None if found is None else dict(found)

    def all(self) -> list[dict]:
        """Estado de todos os trabalhos conhecidos."""
        with self._lock:
            return [dict(job) for job in self._jobs.values()]

    def file_path(self, job_id: str) -> Path | None:
        """Caminho do primeiro arquivo concluido, quando o download terminou."""
        job = self.status(job_id)
        if job is None or job.get("state") != STATE_DONE:
            return None
        for item in job.get("files") or []:
            path = self.job_dir(job_id) / str(item.get("filename"))
            if path.is_file():
                return path
        return None

    def completed_files(self, job_id: str) -> list[Path]:
        """Todos os arquivos concluidos de um trabalho."""
        job = self.status(job_id)
        if job is None:
            return []
        found: list[Path] = []
        for item in job.get("files") or []:
            if item.get("state") != STATE_DONE:
                continue
            path = self.job_dir(job_id) / str(item.get("filename"))
            if path.is_file():
                found.append(path)
        return found

    def files_on_disk(self, job_id: str) -> list[Path]:
        """Arquivos realmente presentes no diretorio do trabalho.

        Usado quando varios envios chegam em momentos diferentes (o usuario manda
        o .onnx agora e o .bin depois): o estado registrado pode estar
        incompleto, mas o disco e' a verdade.
        """
        directory = self.job_dir(job_id)
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            return []
        return [path for path in entries
                if path.is_file() and not path.name.startswith("_")
                and not path.name.endswith(".part")]

    def all_done(self, job_id: str) -> bool:
        """``True`` quando todos os arquivos do trabalho terminaram."""
        job = self.status(job_id)
        if job is None:
            return False
        files = job.get("files") or []
        return bool(files) and all(f.get("state") == STATE_DONE for f in files)

    def file_sha256(self, job_id: str) -> str | None:
        """SHA-256 recalculado do arquivo baixado (``None`` se ausente)."""
        path = self.file_path(job_id)
        if path is None:
            return None
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(BLOCK_SIZE), b""):
                digest.update(chunk)
        return digest.hexdigest()

    # -- controle ----------------------------------------------------------

    def cancel(self, job_id: str) -> bool:
        """Pede o cancelamento; ``False`` quando o trabalho nao existe."""
        with self._lock:
            event = self._cancel.get(job_id)
            job = self._jobs.get(job_id)
        if job is None:
            return False
        if event is not None:
            event.set()
        return True

    def remove(self, job_id: str) -> bool:
        """Cancela e apaga os arquivos de um trabalho."""
        self.cancel(job_id)
        with self._lock:
            self._jobs.pop(job_id, None)
            self._cancel.pop(job_id, None)
            self._threads.pop(job_id, None)
        shutil.rmtree(self.job_dir(job_id), ignore_errors=True)
        return True

    def start(self, job_id: str, items: list[dict],
              label: str = "") -> dict:
        """Inicia (ou reinicia) o download de um **conjunto** de arquivos.

        ``items`` e uma lista de ``{"url", "filename", "sha256", "size_bytes"}``.
        Vários arquivos num trabalho só porque a voz precisa de dois (.onnx e
        .bin) e a barra de progresso deve refletir o conjunto, não cada um
        separado -- e porque a instalação só pode começar quando todos chegaram.

        ``ValueError`` para entrada inválida; ``DownloadError`` quando um
        trabalho com o mesmo ``job_id`` já está rodando.
        """
        job_id = safe_filename(job_id)
        if not items:
            raise ValueError("nenhum arquivo para baixar")

        prepared: list[dict] = []
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise ValueError(f"item {index}: esperado um objeto")
            clean_url = validate_url(str(item.get("url") or ""))
            raw_name = item.get("filename") or item.get("save_as")
            name = (safe_filename(Path(str(raw_name)).name) if raw_name
                    else filename_from_url(clean_url))
            prepared.append({"url": clean_url, "filename": name,
                             "sha256": str(item.get("sha256") or ""),
                             "size_bytes": int(item.get("size_bytes") or 0),
                             "state": STATE_QUEUED, "done_bytes": 0,
                             "total_bytes": int(item.get("size_bytes") or 0),
                             "sha256_actual": "", "error": ""})

        self._ensure_job_dir(job_id)
        with self._lock:
            running = self._jobs.get(job_id)
            if running is not None and running.get("state") in (STATE_QUEUED,
                                                                STATE_RUNNING):
                raise DownloadError(f"ja' existe um download em andamento ({job_id})")
            event = threading.Event()
            self._cancel[job_id] = event
            total = sum(item["size_bytes"] for item in prepared)
            payload = {"job_id": job_id, "url": prepared[0]["url"],
                       "filename": prepared[0]["filename"],
                       "label": label or prepared[0]["filename"],
                       "state": STATE_QUEUED,
                       "total_bytes": total, "done_bytes": 0,
                       "speed_bps": 0.0, "eta_s": None,
                       "sha256_expected": prepared[0]["sha256"],
                       "sha256_actual": "", "message": "na fila",
                       "error": "", "files": prepared,
                       "current": 0, "install_queued": False,
                       "started_ts": _now(), "finished_ts": 0.0}
            self._jobs[job_id] = payload

        self._persist(job_id, payload)
        thread = threading.Thread(target=self._run_set, args=(job_id, event),
                                  name=f"download-{job_id}", daemon=True)
        with self._lock:
            self._threads[job_id] = thread
        thread.start()
        return dict(payload)

    def receive_upload(self, job_id: str, filename: str, reader, length: int,
                       label: str = "") -> dict:
        """Recebe um arquivo enviado pelo navegador e grava em disco.

        Existe porque o servidor normalmente **nao tem internet** (e' o caso
        real desta instalacao: o DNS da rede nao resolve nada). O arquivo esta'
        no computador do usuario, que ja' esta' com o painel aberto -- enviar
        pelo navegador evita pendrive e `scp` e nao exige saida para a internet
        em nenhum dos dois lados, so' a rede local.

        ``reader`` e' um callable que devolve blocos de bytes (o ``rfile`` do
        handler). O corpo nao e' carregado na memoria: um `.gguf` de 5 GB
        passaria por ela.

        Levanta ``DownloadError`` quando o corpo nao chega inteiro.
        """
        job_id = safe_filename(job_id)
        name = safe_filename(Path(filename).name)
        if length <= 0:
            raise DownloadError("arquivo vazio")
        self._ensure_job_dir(job_id)
        with self._lock:
            running = self._jobs.get(job_id)
            if running is not None and running.get("state") in (STATE_QUEUED,
                                                                STATE_RUNNING):
                raise DownloadError(f"ja' existe um envio em andamento ({job_id})")
            self._cancel[job_id] = threading.Event()
            # ACUMULA: um componente pode precisar de varios arquivos (.onnx +
            # .bin) enviados em momentos diferentes. Substituir a lista fazia o
            # instalador receber so' o ultimo e falhar por falta do outro.
            previous = (self._jobs.get(job_id) or {}).get("files") or []
            files = [item for item in previous
                     if item.get("state") == STATE_DONE
                     and (self.job_dir(job_id) / str(item.get("filename"))).is_file()
                     and item.get("filename") != name]
            files.append({"url": "", "filename": name, "sha256": "",
                          "size_bytes": int(length), "state": STATE_RUNNING,
                          "done_bytes": 0, "total_bytes": int(length),
                          "sha256_actual": "", "error": ""})
            payload = {"job_id": job_id, "url": "", "filename": name,
                       "label": label or name, "state": STATE_RUNNING,
                       "total_bytes": sum(int(f.get("size_bytes") or 0)
                                          for f in files),
                       "done_bytes": sum(int(f.get("done_bytes") or 0)
                                         for f in files),
                       "speed_bps": 0.0, "eta_s": None,
                       "sha256_expected": "", "sha256_actual": "",
                       "message": "recebendo", "error": "", "files": files,
                       "current": len(files) - 1,
                       # Um arquivo novo reabre a chance de instalar: sem isso,
                       # depois de uma falha por arquivo faltando o reenvio nao
                       # dispararia nada.
                       "install_queued": False,
                       "started_ts": _now(), "finished_ts": 0.0}
            self._jobs[job_id] = payload

        final = self.job_dir(job_id) / name
        part = final.with_name(final.name + ".part")
        self._check_disk(final.parent, length)
        done = 0
        started = _now()
        event = self._cancel[job_id]
        try:
            with part.open("wb") as handle:
                while done < length:
                    if event.is_set():
                        raise DownloadError("cancelado")
                    chunk = reader(min(BLOCK_SIZE, length - done))
                    if not chunk:
                        break
                    handle.write(chunk)
                    done += len(chunk)
                    self._report(job_id, self._current_index(job_id), done,
                                 length, started)
        except (OSError, ValueError) as exc:
            part.unlink(missing_ok=True)
            self._update(job_id, state=STATE_FAILED, message=str(exc),
                         error=str(exc), finished_ts=_now())
            raise DownloadError(f"falha ao receber: {exc}") from None

        if done != length:
            part.unlink(missing_ok=True)
            message = (f"o envio parou em {done} de {length} bytes; "
                       "verifique a conexao e tente de novo")
            self._update(job_id, state=STATE_FAILED, message=message,
                         error=message, finished_ts=_now())
            raise DownloadError(message)

        os.replace(part, final)
        index = max(len((self.status(job_id) or {}).get("files") or []) - 1, 0)
        self._update_set(job_id, index, state=STATE_DONE, done_bytes=done,
                         total_bytes=done, message="concluido")
        snapshot = self._update(job_id, state=STATE_DONE, message="concluido",
                                finished_ts=_now(), speed_bps=0.0, eta_s=None)
        logger.info("envio %s concluido (%d bytes)", job_id, done)
        return snapshot

    def mark_install_queued(self, job_id: str) -> None:
        """Marca que a instalacao deste download ja' foi pedida.

        Evita pedir de novo a cada ciclo do vigia: o pedido vira um arquivo em
        ``requests/`` e, sem esta marca, o mesmo componente seria enfileirado
        varias vezes enquanto o instalador nao o consumisse.
        """
        self._update(job_id, install_queued=True)

    def resume_pending(self) -> list[str]:
        """Reinicia os trabalhos que ficaram parados (chamado no boot do painel)."""
        restarted = []
        for job in self.all():
            if job.get("state") != STATE_QUEUED:
                continue
            items = [{"url": item.get("url"), "filename": item.get("filename"),
                      "sha256": item.get("sha256"), "size_bytes": item.get("size_bytes")}
                     for item in job.get("files") or []]
            if not items:
                continue
            try:
                self.start(job["job_id"], items, job.get("label", ""))
                restarted.append(job["job_id"])
            except (ValueError, DownloadError) as exc:
                logger.warning("nao consegui retomar %s: %s", job["job_id"], exc)
        return restarted

    # -- implementacao -----------------------------------------------------

    def _update(self, job_id: str, **changes: object) -> dict:
        """Aplica mudancas ao estado e persiste."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return {}
            job.update(changes)
            snapshot = dict(job)
        self._persist(job_id, snapshot)
        return snapshot

    def _check_disk(self, job_dir: Path, expected: int) -> None:
        """Recusa o download quando o disco nao cabe o arquivo."""
        if expected <= 0:
            return
        try:
            free = shutil.disk_usage(job_dir).free
        except OSError as exc:
            logger.debug("disco de %s ilegivel: %s", job_dir, exc)
            return
        needed = int(expected * DISK_MARGIN)
        if needed > free:
            raise DownloadError(
                "espaco insuficiente: precisa de %s e ha' %s livres"
                % (_human(needed), _human(free)))

    def _run_set(self, job_id: str, event: threading.Event) -> None:
        """Corpo do download: percorre todos os arquivos do trabalho."""
        state = self.status(job_id) or {}
        files = list(state.get("files") or [])
        directory = self.job_dir(job_id)
        try:
            for index, item in enumerate(files):
                if event.is_set():
                    raise _Cancelled()
                filename = str(item["filename"])
                final = directory / filename
                part = directory / f"{filename}.part"
                self._update_set(job_id, index, **{"state": STATE_RUNNING,
                                                  "done_bytes": 0})
                self._update(job_id, current=index,
                             message=f"baixando {filename} "
                                     f"({index + 1} de {len(files)})")
                if final.is_file() and (
                        not item.get("sha256")
                        or _sha256_file(final).lower() == str(item["sha256"]).lower()):
                    # Ja' estava baixado e confere (retomada apos restart).
                    logger.info("%s ja' presente e verificado; pulando", filename)
                    self._update_set(job_id, index, state=STATE_DONE,
                                     done_bytes=final.stat().st_size,
                                     total_bytes=final.stat().st_size,
                                     sha256_actual=str(item.get("sha256") or ""))
                    continue

                if str(item["url"]).startswith("/"):
                    self._copy_local(job_id, event, Path(str(item["url"])), final,
                                     str(item.get("sha256") or ""), index)
                else:
                    self._download_http(job_id, event, str(item["url"]), final, part,
                                        str(item.get("sha256") or ""), index)

            totals = self._totals(job_id)
            self._update(job_id, state=STATE_DONE, message="concluido",
                         finished_ts=_now(), speed_bps=0.0, eta_s=None, **totals)
            logger.info("download %s concluido (%d arquivo(s))", job_id, len(files))
        except _Cancelled:
            self._update(job_id, state=STATE_CANCELLED, message="cancelado",
                         finished_ts=_now(), speed_bps=0.0, eta_s=None)
            logger.info("download %s cancelado", job_id)
        except (DownloadError, ValueError) as exc:
            self._fail(job_id, str(exc))
        except (urllib.error.URLError, OSError, socket.timeout) as exc:
            self._fail(job_id, _describe_network_error(exc))
        except Exception as exc:  # pragma: no cover - defensivo
            logger.exception("download %s estourou", job_id)
            self._fail(job_id, f"erro inesperado: {exc}")

    def _fail(self, job_id: str, message: str) -> None:
        """Marca o trabalho como falho e registra o motivo."""
        self._update(job_id, state=STATE_FAILED, message=message, error=message,
                     finished_ts=_now(), speed_bps=0.0, eta_s=None)
        logger.warning("download %s falhou: %s", job_id, message)

    def _update_set(self, job_id: str, index: int, **changes: object) -> None:
        """Atualiza o estado de um arquivo dentro do trabalho."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            files = job.get("files") or []
            if 0 <= index < len(files):
                files[index].update(changes)
            job.update(self._aggregate(files))
            snapshot = dict(job)
        self._persist(job_id, snapshot)

    def _current_index(self, job_id: str) -> int:
        """Indice do arquivo que esta' sendo recebido/baixado agora."""
        job = self.status(job_id) or {}
        return int(job.get("current") or 0)

    @staticmethod
    def _aggregate(files: list[dict]) -> dict:
        """Progresso somado de todos os arquivos."""
        return {"done_bytes": sum(int(f.get("done_bytes") or 0) for f in files),
                "total_bytes": sum(int(f.get("total_bytes") or 0) for f in files)}

    def _totals(self, job_id: str) -> dict:
        """Totais agregados atuais."""
        with self._lock:
            job = self._jobs.get(job_id) or {}
            return self._aggregate(list(job.get("files") or []))

    def _copy_local(self, job_id: str, event: threading.Event, source: Path,
                    final: Path, expected_sha: str, index: int) -> None:
        """Copia um arquivo que ja' esta' na maquina (pendrive, /tmp)."""
        total = source.stat().st_size
        self._check_disk(final.parent, total)
        self._update_set(job_id, index, state=STATE_RUNNING,
                         message="copiando do disco", total_bytes=total,
                         done_bytes=0)
        tmp = final.with_name(final.name + ".part")
        done = 0
        started = _now()
        with source.open("rb") as src, tmp.open("wb") as dst:
            while True:
                if event.is_set():
                    raise _Cancelled()
                chunk = src.read(BLOCK_SIZE)
                if not chunk:
                    break
                dst.write(chunk)
                done += len(chunk)
                self._report(job_id, index, done, total, started)
        os.replace(tmp, final)
        self._finish_item(job_id, index, final, expected_sha, done)

    def _download_http(self, job_id: str, event: threading.Event, url: str,
                       final: Path, part: Path, expected_sha: str,
                       index: int) -> None:
        """Baixa um arquivo por HTTPS, com retomada."""
        offset = part.stat().st_size if part.is_file() else 0
        headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
            logger.info("retomando %s em %s a partir de %d bytes", job_id,
                        final.name, offset)

        request = urllib.request.Request(url, headers=headers)
        opener = _opener()
        try:
            response = opener.open(request, timeout=SOCKET_TIMEOUT_S)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and offset:
                # O .part ja' esta' completo; segue para a verificacao.
                self._finish_item(job_id, index, part, expected_sha, offset)
                return
            raise DownloadError(_describe_http_error(exc, url)) from None

        with response:
            declared = response.headers.get("Content-Length")
            total = int(declared) + offset if declared and declared.isdigit() else 0
            resumed = offset and response.status == 206
            if offset and not resumed:
                logger.info("%s/%s: servidor sem suporte a Range; recomecando",
                            job_id, final.name)
                offset = 0
                part.unlink(missing_ok=True)

            self._check_disk(final.parent, total or offset)
            self._update_set(job_id, index, state=STATE_RUNNING, total_bytes=total,
                             done_bytes=offset, message="baixando")

            done = offset
            started = _now()
            mode = "ab" if offset else "wb"
            with part.open(mode) as handle:
                while True:
                    if event.is_set():
                        raise _Cancelled()
                    chunk = response.read(BLOCK_SIZE)
                    if not chunk:
                        break
                    handle.write(chunk)
                    done += len(chunk)
                    self._report(job_id, index, done, total, started)

        os.replace(part, final)
        self._finish_item(job_id, index, final, expected_sha, done)

    def _finish_item(self, job_id: str, index: int, final: Path,
                     expected_sha: str, size: int) -> None:
        """Valida o hash de um arquivo e o marca como concluido."""
        actual = ""
        if expected_sha:
            actual = _sha256_file(final)
            if actual.lower() != expected_sha.lower():
                final.unlink(missing_ok=True)
                raise DownloadError(
                    f"{final.name}: o arquivo baixado nao confere com o esperado "
                    f"(sha256 {actual[:16]}... != {expected_sha[:16]}...); "
                    "foi descartado. Tente de novo.")
        self._update_set(job_id, index, state=STATE_DONE, done_bytes=size,
                         total_bytes=size, sha256_actual=actual,
                         message="concluido")
        logger.info("download %s: %s concluido (%d bytes)", job_id, final.name, size)

    def _report(self, job_id: str, index: int, done: int, total: int,
                started: float) -> None:
        """Atualiza progresso/velocidade/ETA (sem gravar a cada bloco)."""
        snapshot = self.status(job_id) or {}
        last_ts = float(snapshot.get("_last_report") or 0.0)
        now = _now()
        # Persistir a cada bloco seria 1 escrita por MiB; 1 por segundo basta
        # para a barra de progresso parecer instantanea.
        if now - last_ts < PERSIST_INTERVAL_S and done < total:
            with self._lock:
                job = self._jobs.get(job_id)
                if job is not None:
                    files = job.get("files") or []
                    if 0 <= index < len(files):
                        files[index]["done_bytes"] = done
                    job.update(self._aggregate(files))
            return
        elapsed = max(now - started, 1e-6)
        speed = done / elapsed
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            files = job.get("files") or []
            if 0 <= index < len(files):
                files[index]["done_bytes"] = done
                if total:
                    files[index]["total_bytes"] = total
            job.update(self._aggregate(files))
            total_all = int(job.get("total_bytes") or 0)
            done_all = int(job.get("done_bytes") or 0)
            job["speed_bps"] = speed
            job["eta_s"] = (int((total_all - done_all) / speed)
                            if total_all and speed > 0 else None)
            job["_last_report"] = now
            snapshot = dict(job)
        self._persist(job_id, snapshot)


class _Cancelled(Exception):
    """Sinal interno de cancelamento."""


def _sha256_file(path: Path) -> str:
    """SHA-256 de um arquivo, em blocos."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(BLOCK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _human(size: float) -> str:
    """Bytes em unidade legivel."""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _describe_network_error(exc: Exception) -> str:
    """Traduz o erro de rede para algo acionavel pelo morador."""
    text = str(exc)
    if isinstance(exc, socket.timeout) or "timed out" in text:
        return ("o servidor demorou demais para responder; verifique a "
                "conexao e tente de novo")
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", exc)
        text = str(reason)
    if "Name or service not known" in text or "Temporary failure in name" in text \
            or "gaierror" in text:
        return ("nao consegui resolver o nome do servidor; esta maquina tem "
                "saida para a internet? use o caminho local do arquivo se "
                "preferir")
    return f"falha de rede: {text}"


def _describe_http_error(exc: urllib.error.HTTPError, url: str) -> str:
    """Traduz o codigo HTTP para algo acionavel."""
    host = urllib.parse.urlsplit(url).hostname or "?"
    if exc.code == 404:
        return f"{host}: arquivo nao encontrado (404); o link esta' correto?"
    if exc.code == 401:
        return f"{host} exige autenticacao (401); o link precisa ser publico"
    if exc.code == 403:
        return (f"{host} recusou o acesso (403); alguns repositorios exigem "
                "login e o link nao serve")
    if exc.code == 429:
        return f"{host} pediu para desacelerar (429); tente mais tarde"
    if 500 <= exc.code < 600:
        return f"{host} esta' com problema (HTTP {exc.code}); tente mais tarde"
    return f"{host} respondeu HTTP {exc.code}"
