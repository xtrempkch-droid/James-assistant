"""Edicao do ``devices.json`` pelo painel.

O Hub le' esse arquivo no boot (``hub.auth.DeviceStore``) e nunca o reescreve.
O painel e' o unico escritor. Duas responsabilidades:

``morador`` ajusta o que e' do dia a dia -- nome de exibicao, ligar/desligar,
saudacao, modo brincalhao e para onde o audio vai. **Nao** ve' nem troca chave.

``admin`` cria e remove aparelho e troca a ``api_key`` (o segredo que autoriza
o aparelho a falar com o Hub).

Toda gravacao valida o arquivo resultante construindo um ``DeviceStore`` sobre
um arquivo temporario **antes** de substituir o original. Assim o painel nunca
deixa ``devices.json`` num estado que impediria o Hub de subir.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
from pathlib import Path

from hub.auth import DeviceStore, _validate_device

logger = logging.getLogger(__name__)

# Valores aceitos hoje. ``alsa`` e' o PCM direto do ALSA (``plughw:0,0``),
# usado pelo aparelho ``local`` / ``voice-loop`` em maquinas sem PipeWire e em
# placas-mae diferentes (o indice C,D muda por maquina e se descobre com
# ``aplay -l``). ``pipewire_sink`` e' o nome de um sink do PipeWire
# (``alsa_output.pci-...analog-stereo``), usado quando ha' PipeWire.
# ``none`` e' para aparelho que so' consome texto (o chat no navegador). Sem
# ele, um canal de texto teria que mentir dizendo que toca audio em algum lugar
# -- e o painel mostraria um seletor de saida que nao significa nada.
OUTPUT_TYPES = ("alsa", "pipewire_sink", "tcp_socket", "none")

DEVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,31}$")
MAX_DISPLAY_NAME = 60
MAX_OUTPUT_TARGET = 120
# Campos que so' o admin mexe. O morador nao os ve' no formulario.
ADMIN_ONLY_FIELDS = ("api_key", "device_id")

# Campos editaveis pelo morador, com o tipo esperado.
USER_FIELDS = {
    "display_name": str,
    "enabled": bool,
    "greeting_enabled": bool,
    "playful_enabled": bool,
    "output_type": str,
    "output_target": str,
}


class DeviceEditor:
    """Le', valida e grava ``devices.json`` de forma atomica."""

    def __init__(self, path: str | Path) -> None:
        """Guarda o caminho; nada e' lido ate' o primeiro uso."""
        self._path = Path(path)

    @property
    def path(self) -> Path:
        """Caminho do arquivo editado."""
        return self._path

    # -- leitura -----------------------------------------------------------

    def _load(self) -> dict:
        """Payload cru do disco, validado por ``DeviceStore``.

        ``ValueError`` com a mensagem do ``DeviceStore`` quando o arquivo esta'
        quebrado -- o painel precisa mostrar o erro em vez de sobrescrever as
        cegas um cadastro que ele nao entende.
        """
        if not self._path.is_file():
            return {"devices": []}
        DeviceStore(str(self._path))  # valida o arquivo inteiro
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"{self._path}: nao foi possivel ler ({exc})") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("devices"), list):
            raise ValueError(f"{self._path}: esperado objeto com a lista 'devices'")
        return payload

    def read(self, include_keys: bool = False) -> dict:
        """Aparelhos para a interface.

        Com ``include_keys=False`` a ``api_key`` sai mascarada: o morador
        precisa saber que existe, nao qual e'.
        """
        payload = self._load()
        devices = []
        for device in payload["devices"]:
            item = {key: device.get(key) for key in
                    ("device_id", "display_name", "enabled", "greeting_enabled",
                     "playful_enabled", "output_type", "output_target")}
            if include_keys:
                item["api_key"] = device.get("api_key")
            else:
                raw_key = str(device.get("api_key") or "")
                item["api_key_masked"] = _mask_key(raw_key)
            devices.append(item)
        return {"devices": devices}

    def get(self, device_id: str) -> dict | None:
        """Aparelho pelo ``device_id`` (com ``api_key``), ou ``None``."""
        for device in self._load()["devices"]:
            if device.get("device_id") == device_id:
                return device
        return None

    # -- escrita -----------------------------------------------------------

    def _save(self, payload: dict) -> None:
        """Valida num arquivo temporario e so' entao substitui o original."""
        tmp = self._path.with_name(self._path.name + ".tmp")
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        tmp.write_text(text, encoding="utf-8")
        os.chmod(tmp, 0o644)
        try:
            DeviceStore(str(tmp))  # o Hub aceitaria este arquivo?
        except ValueError as exc:
            tmp.unlink(missing_ok=True)
            raise ValueError(f"cadastro resultante seria rejeitado pelo Hub: {exc}") \
                from None
        os.replace(tmp, self._path)

    def update(self, device_id: str, changes: dict) -> dict:
        """Aplica ``changes`` a um aparelho.

        Aceita apenas os campos de ``USER_FIELDS``; qualquer outro (``api_key``,
        ``device_id``) e' recusado aqui, nao na camada de HTML. E' essa
        checagem que impede o morador de trocar o segredo por um PUT forjado.
        """
        payload = self._load()
        for device in payload["devices"]:
            if device.get("device_id") != device_id:
                continue
            unknown = set(changes) - set(USER_FIELDS)
            if unknown:
                raise ValueError("campo(s) nao editavel(is): " + ", ".join(sorted(unknown)))
            errors = _validate_changes(changes, device)
            if errors:
                raise ValueError("; ".join(errors))
            device.update(changes)
            _validate_device(device, payload["devices"].index(device))
            self._save(payload)
            logger.info("device %s atualizado por: %s", device_id,
                        ", ".join(sorted(changes)))
            return dict(device)
        raise ValueError(f"aparelho {device_id!r} nao existe")

    def add(self, device_id: str, display_name: str, output_type: str,
            output_target: str, api_key: str | None = None,
            greeting_enabled: bool = True, playful_enabled: bool = False) -> str:
        """Cria um aparelho e devolve a ``api_key`` (a unica vez que ela aparece)."""
        name = (device_id or "").strip()
        if not DEVICE_ID_RE.match(name):
            raise ValueError(
                "id do aparelho: ate' 32 caracteres, so' minusculas, numeros e '_', "
                "comecando por letra ou numero (ex.: sala, quarto_2)")
        payload = self._load()
        if any(d.get("device_id") == name for d in payload["devices"]):
            raise ValueError(f"ja' existe um aparelho com o id {name!r}")

        key = api_key or generate_api_key(name)
        if any(d.get("api_key") == key for d in payload["devices"]):
            raise ValueError("a chave gerada colidiu com outra; tente de novo")

        device = {"device_id": name,
                  "display_name": (display_name or "").strip() or name,
                  "api_key": key,
                  "enabled": True,
                  "greeting_enabled": bool(greeting_enabled),
                  "playful_enabled": bool(playful_enabled),
                  "output_type": output_type,
                  "output_target": (output_target or "").strip()}
        errors = _validate_changes({key: device[key] for key in USER_FIELDS}, device)
        if errors:
            raise ValueError("; ".join(errors))
        _validate_device(device, len(payload["devices"]))
        payload["devices"].append(device)
        self._save(payload)
        logger.info("device %s criado", name)
        return key

    def remove(self, device_id: str) -> None:
        """Remove um aparelho; ``ValueError`` quando nao existe."""
        payload = self._load()
        remaining = [d for d in payload["devices"] if d.get("device_id") != device_id]
        if len(remaining) == len(payload["devices"]):
            raise ValueError(f"aparelho {device_id!r} nao existe")
        payload["devices"] = remaining
        self._save(payload)
        logger.info("device %s removido", device_id)

    def rotate_key(self, device_id: str) -> str:
        """Troca a ``api_key`` e devolve a nova (o aparelho antigo para de funcionar)."""
        payload = self._load()
        for device in payload["devices"]:
            if device.get("device_id") != device_id:
                continue
            key = generate_api_key(device_id)
            if any(d.get("api_key") == key for d in payload["devices"]):
                raise ValueError("a chave gerada colidiu com outra; tente de novo")
            device["api_key"] = key
            self._save(payload)
            logger.info("api_key do device %s trocada", device_id)
            return key
        raise ValueError(f"aparelho {device_id!r} nao existe")


def generate_api_key(device_id: str) -> str:
    """Gera ``<id>_<32 hex>``: longo o bastante e reconhecivel pelo prefixo."""
    prefix = re.sub(r"[^a-z0-9]", "", (device_id or "dev").lower())[:16] or "dev"
    return f"{prefix}_{secrets.token_hex(16)}"


def _mask_key(api_key: str) -> str:
    """Mostra apenas o suficiente para o morador reconhecer a chave."""
    if len(api_key) <= 8:
        return "*" * len(api_key)
    return f"{api_key[:4]}{'*' * 8}{api_key[-4:]}"


def _validate_changes(changes: dict, entry: dict | None = None) -> list[str]:
    """Confere tipos e limites dos campos editaveis.

    ``entry`` e' o aparelho ja' existente (``None`` ao criar). Serve para os
    campos que so' fazem sentido em conjunto: ``output_target`` vazio e' valido
    quando o tipo e' ``none``, e o tipo pode estar no proprio ``changes`` ou no
    aparelho que esta' sendo editado.
    """
    errors: list[str] = []
    for field, value in changes.items():
        expected = USER_FIELDS.get(field)
        if expected is None:
            errors.append(f"{field}: campo desconhecido")
            continue
        if expected is bool and not isinstance(value, bool):
            errors.append(f"{field}: esperado verdadeiro/falso")
            continue
        if expected is str and not isinstance(value, str):
            errors.append(f"{field}: esperado texto")
            continue
        if field == "display_name":
            if not value.strip():
                errors.append("display_name: obrigatorio")
            elif len(value) > MAX_DISPLAY_NAME:
                errors.append(f"display_name: no maximo {MAX_DISPLAY_NAME} caracteres")
        elif field == "output_type" and value not in OUTPUT_TYPES:
            errors.append(f"output_type: use {', '.join(OUTPUT_TYPES)}")
        elif field == "output_target":
            # O "obrigatorio" e' decidido no fim, sobre o aparelho MESCLADO:
            # trocar so' o output_type para pipewire_sink deixaria o destino
            # vazio, e validar campo a campo nao enxerga isso. Um aparelho
            # ``none`` (o chat) legitimamente nao tem destino.
            if len(value) > MAX_OUTPUT_TARGET:
                errors.append(f"output_target: no maximo {MAX_OUTPUT_TARGET} caracteres")

    # Regra conjunta, sobre o resultado final da edicao.
    merged = dict(entry or {})
    merged.update(changes)
    output_type = str(merged.get("output_type") or "")
    if output_type and output_type != "none" \
            and not str(merged.get("output_target") or "").strip():
        if not any(e.startswith("output_target:") for e in errors):
            errors.append("output_target: obrigatorio quando ha' saida de audio")
    return errors
