"""Model registry e filas por modelo (GDS secao 4 e secao 7).

``ModelRegistry`` carrega ``/config/models.json``, valida contra
``doc/schemas/models.schema.json`` e responde consultas por nome e por
capacidade. ``Queue`` implementa a fila FCFS de cada modelo com aging dinamico
e um slot reservado para pedidos de prioridade ``low``.

Tudo em stdlib pura e protegido por um ``threading.Lock`` simples por fila
(o Hub v1 atende poucos devices; fila concorrente sofisticada nao se paga).
"""

from __future__ import annotations

import heapq
import json
import logging
import threading
import time
from pathlib import Path

from hub.schema import load_and_validate

logger = logging.getLogger(__name__)

#: Relogio injetavel para os testes de aging.
_clock = time.monotonic

_PRIORITY_WEIGHTS: dict[str, int] = {"low": 0, "normal": 10, "high": 20}
_AGING_FACTOR_S = 10

#: Ordem de prioridade, do mais baixo para o mais alto.
PRIORITY_RANK: dict[str, int] = {"low": 0, "normal": 1, "high": 2}
DEFAULT_PRIORITY = "normal"


def clamp_priority(configured: str, requested: str | None) -> str:
    """Prioridade efetiva de um pedido: a pedida, mas nunca ACIMA da do aparelho.

    Um cliente pode se rebaixar (o chat do navegador faz isso: quer ceder para a
    voz) mas nao pode se promover -- senao qualquer aparelho com a chave na mao
    furaria a fila dos outros quartos. Valor desconhecido e' ignorado, nunca
    vira erro: `priority` e' dica de escalonamento, nao dado critico.
    """
    base = configured if configured in PRIORITY_RANK else DEFAULT_PRIORITY
    if requested is None or requested not in PRIORITY_RANK:
        return base
    if PRIORITY_RANK[requested] < PRIORITY_RANK[base]:
        return requested
    return base

_SCHEMA_PATH = Path(__file__).resolve().parents[1] / "doc" / "schemas" / "models.schema.json"


class ModelRegistry:
    """Registro de modelos lido de ``models.json`` e validado por schema.

    Erros de schema nao impedem o carregamento: ficam em ``schema_errors`` e o
    Hub sobe em modo degradado (o GDS manda falhar explicito, nunca fingir).
    Erros semanticos (portas repetidas, fallback quebrado) vem de ``validate``.
    """

    def __init__(self, path: str) -> None:
        self._path = path
        self._models: list[dict] = []
        self._by_name: dict[str, dict] = {}
        self._schema_errors: list[str] = []
        self._load_errors: list[str] = []
        self._load()

    @property
    def schema_errors(self) -> list[str]:
        """Erros de schema vistos no carga (vazio quando o arquivo e valido)."""
        return list(self._schema_errors)

    @property
    def load_errors(self) -> list[str]:
        """Erros de leitura/decodificacao do arquivo (vazio quando deu certo)."""
        return list(self._load_errors)

    def _load(self) -> None:
        """Valida contra o schema e carrega os modelos em memoria."""
        if _SCHEMA_PATH.is_file():
            ok, errors = load_and_validate(self._path, str(_SCHEMA_PATH))
            if not ok and not self._is_read_error(errors):
                self._schema_errors = list(errors)
                logger.warning(
                    "registry %s nao passou no schema (%d erro(s)): %s",
                    self._path,
                    len(errors),
                    "; ".join(errors[:3]),
                )
        else:
            logger.warning("schema ausente em %s; registry carregado sem validacao", _SCHEMA_PATH)

        try:
            payload = json.loads(Path(self._path).read_text(encoding="utf-8"))
        except OSError as exc:
            self._load_errors.append(f"{self._path}: nao foi possivel ler ({exc})")
            logger.warning("falha ao ler %s: %s", self._path, exc)
            return
        except json.JSONDecodeError as exc:
            self._load_errors.append(f"{self._path}: JSON invalido ({exc})")
            logger.warning("JSON invalido em %s: %s", self._path, exc)
            return

        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            self._load_errors.append(f"{self._path}: campo 'models' ausente ou invalido")
            logger.warning("%s: campo 'models' ausente ou invalido", self._path)
            return

        self._models = [item for item in models if isinstance(item, dict)]
        for model in self._models:
            name = model.get("name")
            if isinstance(name, str) and name not in self._by_name:
                self._by_name[name] = model

        logger.info("registry %s: %d modelo(s) carregado(s)", self._path, len(self._models))

    @staticmethod
    def _is_read_error(errors: list[str]) -> bool:
        """Distingue falha de leitura/JSON de violacao de schema."""
        return any("nao foi possivel ler" in item or "JSON invalido" in item for item in errors)

    def get(self, name: str) -> dict | None:
        """Retorna o modelo de nome ``name`` ou ``None``."""
        return self._by_name.get(name)

    def find_by_capability(self, cap: str) -> list[dict]:
        """Retorna todos os modelos que declaram ``cap`` em ``capabilities``."""
        return [
            model
            for model in self._models
            if cap in (model.get("capabilities") or [])
        ]

    def all(self) -> list[dict]:
        """Retorna a lista de modelos na ordem do arquivo."""
        return list(self._models)

    def validate(self) -> list[str]:
        """Retorna erros semanticos que o schema JSON nao consegue expressar.

        Cobre: ``name`` duplicado, porta repetida na mesma GPU,
        ``fallback_model`` apontando para modelo inexistente e
        ``overflow_policy: "fallback"`` sem ``fallback_model`` preenchido.
        """
        errors: list[str] = []

        seen: dict[str, dict] = {}
        for model in self._models:
            name = model.get("name")
            if name in seen:
                errors.append(f"name duplicado: {name!r}")
                continue
            seen[name] = model

        ports: dict[tuple[object, object], list[str]] = {}
        for model in self._models:
            if "port" not in model:
                continue
            key = (model.get("gpu"), model.get("port"))
            ports.setdefault(key, []).append(str(model.get("name")))

        for (gpu, port), names in ports.items():
            if len(names) > 1:
                gpu_label = "sem GPU" if gpu is None else f"GPU {gpu}"
                errors.append(
                    f"porta {port} duplicada na {gpu_label}: {', '.join(sorted(names))}"
                )

        known_names = set(seen)
        for model in self._models:
            name = model.get("name")
            fallback = model.get("fallback_model")
            if fallback:
                if fallback not in known_names:
                    errors.append(
                        f"fallback_model {fallback!r} de {name!r} nao existe no registry"
                    )
            elif model.get("overflow_policy") == "fallback":
                errors.append(
                    f"overflow_policy='fallback' em {name!r} exige fallback_model preenchido"
                )

        return errors


class Queue:
    """Fila de um modelo com aging e slot reservado para prioridade ``low``.

    O heap guarda ``(-peso_base, ts, req_id, prioridade, request)``; a
    prioridade efetiva e recalculada no ``pop`` (aging dinamico), por isso a
    selecao varre os itens e reordena o heap, com custo O(n log n) limitado por
    ``max_queue`` (no schema, no maximo 64).
    """

    def __init__(self, max_queue: int, ttl_s: int, reserved_low_slots: int = 1) -> None:
        self._max_queue = max(int(max_queue), 0)
        self._ttl_s = int(ttl_s)
        self._reserved_low_slots = max(int(reserved_low_slots), 0)
        self._heap: list[tuple[int, float, str, str, dict]] = []
        self._by_id: dict[str, dict] = {}
        self._next_id = 0
        self._lock = threading.Lock()

    def push(self, request: dict, priority: str = "normal") -> str | None:
        """Enfileira ``request`` e devolve o ``req_id``, ou ``None`` no transbordo.

        ``priority`` e ``low``, ``normal`` ou ``high`` (pesos 0, 10 e 20).
        A capacidade e checada depois de descartar pedidos expirados pelo TTL.
        """
        base = _PRIORITY_WEIGHTS.get(priority)
        if base is None:
            logger.warning("prioridade %r desconhecida; usando 'normal'", priority)
            priority = "normal"
            base = _PRIORITY_WEIGHTS[priority]

        with self._lock:
            self._drop_expired_locked(_clock())
            if len(self._heap) >= self._max_queue:
                logger.info(
                    "fila cheia (%d/%d); pedido de %s rejeitado",
                    len(self._heap),
                    self._max_queue,
                    request.get("device_id", "?"),
                )
                return None

            req_id = f"req_{self._next_id:06d}"
            self._next_id += 1
            heapq.heappush(self._heap, (-base, _clock(), req_id, priority, request))
            self._by_id[req_id] = request
            logger.debug(
                "push %s prioridade=%s device=%s (size=%d)",
                req_id,
                priority,
                request.get("device_id", "?"),
                len(self._heap),
            )
            return req_id

    def pop(self) -> dict | None:
        """Remove e retorna o pedido de maior prioridade efetiva, ou ``None``.

        ``prioridade_efetiva = peso_base + (agora - ts) // 10``. Um pedido
        ``low`` e pulado quando ha ``high``/``normal`` esperando e a fila tem
        mais que ``reserved_low_slots`` itens, a menos que existam mais de
        ``reserved_low_slots`` pedidos ``low`` (slot reservado).
        """
        with self._lock:
            now = _clock()
            self._drop_expired_locked(now)
            if not self._heap:
                return None

            entries = [heapq.heappop(self._heap) for _ in range(len(self._heap))]
            count_low = sum(1 for entry in entries if entry[3] == "low")
            has_higher = any(entry[3] != "low" for entry in entries)

            scored: list[tuple[float, float, str, tuple[int, float, str, str, dict]]] = []
            for entry in entries:
                neg_base, ts, req_id = entry[0], entry[1], entry[2]
                scored.append((self._effective_priority(neg_base, ts, now), ts, req_id, entry))
            scored.sort(key=lambda item: (-item[0], item[1], item[2]))

            chosen_id: str | None = None
            for _effective, _ts, req_id, entry in scored:
                if (
                    entry[3] == "low"
                    and len(entries) > self._reserved_low_slots
                    and has_higher
                    and count_low <= self._reserved_low_slots
                ):
                    logger.debug("pop pulou %s: slot reservado para low", req_id)
                    continue
                chosen_id = req_id
                break

            if chosen_id is None:
                chosen_id = scored[0][2]

            chosen: dict | None = None
            for entry in entries:
                if entry[2] == chosen_id:
                    chosen = entry[4]
                    continue
                heapq.heappush(self._heap, entry)

            if chosen is None:
                logger.warning("pop nao encontrou o pedido %s; estado interno inconsistente", chosen_id)
                return None

            self._by_id.pop(chosen_id, None)
            logger.debug(
                "pop %s device=%s (size=%d)",
                chosen_id,
                chosen.get("device_id", "?"),
                len(self._heap),
            )
            return chosen

    def cancel(self, req_id: str) -> bool:
        """Remove um pedido ainda na fila; ``True`` se ele existia."""
        with self._lock:
            if req_id not in self._by_id:
                return False
            self._heap = [entry for entry in self._heap if entry[2] != req_id]
            heapq.heapify(self._heap)
            self._by_id.pop(req_id, None)
            logger.debug("cancel %s", req_id)
            return True

    def __len__(self) -> int:
        """Quantidade de pedidos validos (expirados sao descartados antes)."""
        with self._lock:
            self._drop_expired_locked(_clock())
            return len(self._heap)

    def size(self) -> int:
        """Alias de ``len(queue)``, util para chamadas explicitas."""
        return len(self)

    def get_status(self) -> dict:
        """Snapshot da fila: tamanho total e contagem por prioridade."""
        with self._lock:
            self._drop_expired_locked(_clock())
            by_priority = {"low": 0, "normal": 0, "high": 0}
            for entry in self._heap:
                priority = entry[3]
                if priority in by_priority:
                    by_priority[priority] += 1
            return {"size": len(self._heap), "by_priority": by_priority}

    @staticmethod
    def _effective_priority(neg_base: int, ts: float, now: float) -> float:
        """Peso base do pedido mais um nivel a cada 10 s de espera."""
        return -neg_base + (now - ts) // _AGING_FACTOR_S

    def _drop_expired_locked(self, now: float) -> None:
        """Descarta pedidos que passaram do ``ttl_s`` (exige lock adquirido)."""
        if self._ttl_s <= 0 or not self._heap:
            return

        kept = [entry for entry in self._heap if now - entry[1] <= self._ttl_s]
        if len(kept) == len(self._heap):
            return

        for entry in self._heap:
            if now - entry[1] > self._ttl_s:
                self._by_id.pop(entry[2], None)
                logger.debug("pedido %s expirou na fila", entry[2])

        self._heap = kept
        heapq.heapify(self._heap)
