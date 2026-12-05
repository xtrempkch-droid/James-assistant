"""Identificacao de falante plugavel (GDS secao 12).

Na v1.0.0 so existe o provider ``none``: todo pedido pertence a ``__anon__``,
sem custo de latencia. ``voice_embedding`` e ``pin`` sao stubs deliberados --
levantam ``NotImplementedError`` para que a ativacao acidental falhe alto, em
vez de entregar um ``user_id`` inventado e corromper a chave da janela e do
log de memoria. Ativacao prevista para a v1.1, apos teste com hardware real.

O ``user_id`` devolvido entra na chave ``(device_id, user_id)`` da janela e no
schema de memoria, entao o contrato do provider e parte do formato persistido.
"""

from __future__ import annotations

import logging
from typing import Protocol

logger = logging.getLogger(__name__)

#: Identidade default do schema de memoria (GDS secao 20). Todos os providers
#: v1 devolvem este valor; trocar o literal quebra compatibilidade com o log
#: bruto e com o ``sessions.db`` ja gravados.
ANONYMOUS_USER_ID = "__anon__"

_PROVIDER_NONE = "none"
_PROVIDER_VOICE_EMBEDDING = "voice_embedding"
_PROVIDER_PIN = "pin"

_VALID_PROVIDERS = (_PROVIDER_NONE, _PROVIDER_VOICE_EMBEDDING, _PROVIDER_PIN)


class IdentityProvider(Protocol):
    """Contrato de identificacao de falante.

    ``identify`` recebe o PCM do comando (somente o audio pos-wake-word) e o
    device de origem; devolve ``user_id`` ou ``None`` quando nao ha como
    identificar. ``name`` existe para logs e metricas, nao para logica.
    """

    def identify(self, audio_pcm: bytes, device_id: str) -> str | None:
        """Devolve o ``user_id`` do falante, ou ``None`` se nao identificado."""
        ...

    def name(self) -> str:
        """Nome curto do provider, usado em logs e metricas."""
        ...


class NoIdentityProvider:
    """Provider default da v1.0.0: ninguem e identificado, custo zero.

    Toda entrada vira ``__anon__``. Nao olha o audio, entao nao ha latencia nem
    dependencia de modelo.
    """

    def identify(self, audio_pcm: bytes, device_id: str) -> str:
        """Retorna sempre ``__anon__`` (nunca ``None``).

        ``__anon__`` e o default do schema de memoria (GDS secao 20). Mudar
        isso quebra compatibilidade com o log bruto e com o ``sessions.db``.
        """
        logger.debug("identify: device=%s -> anonimo", device_id)
        return ANONYMOUS_USER_ID

    def name(self) -> str:
        """Nome do provider para logs e metricas."""
        return _PROVIDER_NONE


class VoiceEmbeddingProvider:
    """Stub de identificacao por embedding de voz (SpeechBrain/Resemblyzer).

    O modelo nao e carregado: guardar o caminho so serve para a factory aceitar
    a configuracao completa da v1.1. Qualquer tentativa de identificar falha.
    """

    def __init__(self, model_path: str | None = None) -> None:
        self._model_path = model_path

    @property
    def model_path(self) -> str | None:
        """Caminho do modelo configurado (nao carregado nesta versao)."""
        return self._model_path

    def identify(self, audio_pcm: bytes, device_id: str) -> str | None:
        """Nao implementado na v1.0.0; levanta ``NotImplementedError``."""
        raise NotImplementedError(
            "v1.1: VoiceEmbeddingProvider requer speechbrain/resemblyzer "
            "(~500ms latencia por turno). Ativar apenas apos teste com "
            "hardware real. Ver GDS secao 12 e secao 16 item 7."
        )

    def name(self) -> str:
        """Nome do provider para logs e metricas."""
        return _PROVIDER_VOICE_EMBEDDING


class PinProvider:
    """Stub de identificacao por PIN falado ("sou o Joao").

    Depende de STT antes da identificacao, o que ainda nao existe neste lote.
    """

    def identify(self, audio_pcm: bytes, device_id: str) -> str | None:
        """Nao implementado na v1.0.0; levanta ``NotImplementedError``."""
        raise NotImplementedError(
            "v1.1: PinProvider requer STT antes da identificacao. "
            "Ativar apenas apos teste."
        )

    def name(self) -> str:
        """Nome do provider para logs e metricas."""
        return _PROVIDER_PIN


def make_identity_provider(config: dict | None = None) -> IdentityProvider:
    """Cria o provider de identidade descrito em ``config``.

    Formato aceito::

        {"identity": {"provider": "none" | "voice_embedding" | "pin",
                      "model_path": "...opcional, so voice_embedding..."}}

    Sem config, sem ``identity`` ou com ``provider`` ausente, devolve
    ``NoIdentityProvider``. Provider desconhecido levanta ``ValueError``
    listando os validos, porque cair silenciosamente no anonimo esconderia
    um erro de configuracao que muda a identidade das janelas gravadas.
    """
    if not isinstance(config, dict):
        logger.info("identity provider: %s", _PROVIDER_NONE)
        return NoIdentityProvider()

    section = config.get("identity")
    if not isinstance(section, dict):
        logger.info("identity provider: %s", _PROVIDER_NONE)
        return NoIdentityProvider()

    provider = section.get("provider", _PROVIDER_NONE)
    if not isinstance(provider, str):
        raise ValueError(
            f"identity.provider deve ser string, veio {type(provider).__name__}; "
            f"valores validos: {', '.join(_VALID_PROVIDERS)}"
        )

    normalized = provider.strip().lower()

    if normalized == _PROVIDER_NONE:
        logger.info("identity provider: %s", _PROVIDER_NONE)
        return NoIdentityProvider()

    if normalized == _PROVIDER_VOICE_EMBEDDING:
        model_path = section.get("model_path")
        if model_path is not None and not isinstance(model_path, str):
            raise ValueError("identity.model_path deve ser string ou ausente")
        logger.info("identity provider: %s (stub, model_path=%s)",
                    _PROVIDER_VOICE_EMBEDDING, model_path or "nao definido")
        return VoiceEmbeddingProvider(model_path)

    if normalized == _PROVIDER_PIN:
        logger.info("identity provider: %s (stub)", _PROVIDER_PIN)
        return PinProvider()

    raise ValueError(
        f"identity.provider desconhecido: {provider!r}; "
        f"valores validos: {', '.join(_VALID_PROVIDERS)}"
    )
