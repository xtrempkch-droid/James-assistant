"""Autenticacao por ``X-API-Key`` para endpoints de device (GDS secao 13).

Escopo estrito: valida a chave contra ``/config/devices.json`` e devolve o dict
do device. Nao cria sessao, nao emite cookie e nao trata login web -- isso vive
em ``hub/admin.py``. Tambem nao depende de framework HTTP: recebe os headers
como dict e devolve dados puros, que ``hub/api.py`` transforma em resposta.
"""

from __future__ import annotations

import hmac
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_REQUIRED_FIELDS = (
    "device_id",
    "display_name",
    "api_key",
    "enabled",
    "greeting_enabled",
    "playful_enabled",
    "output_type",
    "output_target",
)

_API_KEY_HEADER = "x-api-key"


class AuthError(Exception):
    """Erro de autenticacao com codigo HTTP e mensagem pronta para o cliente.

    ``code`` e 401 (chave ausente ou invalida) ou 403 (device desabilitado).
    A mensagem e segura para devolver ao device: nunca contem a chave.
    """

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def _normalize_headers(headers: dict[str, str]) -> dict[str, str]:
    """Devolve os headers com as chaves em lowercase.

    O HTTP nao garante a caixa do nome do cabecalho; normalizar aqui evita que
    ``X-API-Key``, ``x-api-key`` e ``X-Api-Key`` se comportem diferente.
    """
    return {str(key).lower(): value for key, value in headers.items()}


def _validate_device(device: object, index: int) -> dict:
    """Valida um item de ``devices`` e devolve o dict, ou ``ValueError``."""
    if not isinstance(device, dict):
        raise ValueError(f"devices[{index}]: item nao e um objeto")

    missing = [field for field in _REQUIRED_FIELDS if field not in device]
    if missing:
        raise ValueError(
            f"devices[{index}]: campo(s) obrigatorio(s) ausente(s): {', '.join(missing)}"
        )

    device_id = device["device_id"]
    if not isinstance(device_id, str) or not device_id.strip():
        raise ValueError(f"devices[{index}]: 'device_id' deve ser string nao vazia")

    api_key = device["api_key"]
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError(f"devices[{index}] ({device_id!r}): 'api_key' deve ser string nao vazia")

    if not isinstance(device["enabled"], bool):
        raise ValueError(f"devices[{index}] ({device_id!r}): 'enabled' deve ser booleano")

    return device


class DeviceStore:
    """Cadastro de devices lido de ``devices.json`` (GDS secao 13).

    Carrega e valida o arquivo no construtor: campos obrigatorios presentes,
    ``api_key`` string nao vazia, ``enabled`` booleano e ``device_id`` unico.
    Qualquer inconsistencia levanta ``ValueError`` -- o Hub prefere falhar no
    boot a subir aceitando um cadastro ambigeno.
    """

    def __init__(self, path: str) -> None:
        self._path = path
        self._by_api_key: dict[str, dict] = {}
        self._by_device_id: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        """Le ``path``, valida e indexa os devices por chave e por id."""
        path = Path(self._path)
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"{self._path}: nao foi possivel ler ({exc})") from None

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{self._path}: JSON invalido ({exc})") from None

        devices = payload.get("devices") if isinstance(payload, dict) else None
        if not isinstance(devices, list):
            raise ValueError(f"{self._path}: campo 'devices' ausente ou invalido")

        for index, device in enumerate(devices):
            valid = _validate_device(device, index)
            device_id = valid["device_id"]

            if device_id in self._by_device_id:
                raise ValueError(f"{self._path}: device_id duplicado: {device_id!r}")

            api_key = valid["api_key"]
            if api_key in self._by_api_key:
                # Duas entradas com a mesma chave tornam a identidade ambigua:
                # o pedido poderia vir de qualquer um dos dois devices.
                logger.debug("api_key duplicada descartada para %r", device_id)
                raise ValueError(f"{self._path}: api_key duplicada em {device_id!r}")

            self._by_device_id[device_id] = valid
            self._by_api_key[api_key] = valid

        logger.info("%s: %d device(s) carregado(s)", self._path, len(self._by_device_id))

    def get_by_api_key(self, api_key: str) -> dict | None:
        """Retorna o device dono de ``api_key``, ou ``None``.

        A comparacao usa ``hmac.compare_digest`` para nao vazar, pelo tempo de
        resposta, quantos caracteres iniciais estao corretos. Como o dict nao
        permite busca em tempo constante, percorremos todas as chaves (poucos
        devices) e comparamos cada uma.
        """
        if not isinstance(api_key, str) or not api_key:
            return None

        candidate = api_key.encode("utf-8", errors="replace")
        found: dict | None = None

        for stored_key, device in self._by_api_key.items():
            stored = stored_key.encode("utf-8", errors="replace")
            if hmac.compare_digest(candidate, stored) and found is None:
                found = device

        return found

    def get(self, device_id: str) -> dict | None:
        """Retorna o device de id ``device_id``, ou ``None``."""
        return self._by_device_id.get(device_id)

    def is_enabled(self, device_id: str) -> bool:
        """``True`` se o device existe e esta habilitado."""
        device = self._by_device_id.get(device_id)
        return bool(device) and bool(device.get("enabled"))

    def count(self) -> int:
        """Quantidade de devices cadastrados."""
        return len(self._by_device_id)


def authenticate(headers: dict[str, str], store: DeviceStore) -> dict:
    """Autentica um pedido de device pelo header ``X-API-Key``.

    Fluxo: chave ausente -> 401; chave desconhecida -> 401; device desabilitado
    -> 403; caso contrario devolve o dict do device.

    A API Key nunca entra em log, em nenhum nivel -- nem em mensagem de erro.
    """
    normalized = _normalize_headers(headers)
    api_key = normalized.get(_API_KEY_HEADER)

    if api_key is None or not str(api_key).strip():
        logger.debug("pedido sem X-API-Key")
        raise AuthError(401, "X-API-Key ausente")

    device = store.get_by_api_key(str(api_key))
    if device is None:
        logger.info("X-API-Key invalida recebida")
        raise AuthError(401, "X-API-Key invalida")

    if not device.get("enabled"):
        logger.warning("device %s autenticado mas desabilitado", device.get("device_id"))
        raise AuthError(403, "device desabilitado")

    logger.debug("device autenticado: %s", device.get("device_id"))
    return device
