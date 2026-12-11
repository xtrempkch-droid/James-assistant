"""Geracao das senhas que o operador precisa DIGITAR.

Existe um lugar so' para isso porque a regra e' facil de esquecer e o sintoma
e' cruel: a senha esta' correta no arquivo, o operador digita o que ve' na tela
e a maquina recusa. Foi o relato real ("as senhas do credentials.txt nao
funcionam") com a senha ``q7uaKlwxON1jftgZ``, que tem ``1`` (um) e ``l`` (ele)
-- o mesmo desenho numa fonte de console.

O alfabeto abaixo tira tudo o que se confunde numa fonte monoespacada:

- ``0`` (zero) x ``O`` (letra o) x ``o`` (o minusculo)
- ``1`` (um) x ``l`` (ele) x ``I`` (i maiusculo)
- ``_`` (sublinhado), que fica na linha de base e some em monitor ruim

Sobram 56 simbolos ``[A-HJ-NP-Za-km-z2-9]``. Com 16 posicoes isso da'
~92 bits, muito acima do que uma senha de painel local precisa.
"""

from __future__ import annotations

import secrets

# Sem 0/O/o, sem 1/l/I, sem sublinhado. Digits de 2 a 9.
ALPHABET = ("ABCDEFGHJKLMNPQRSTUVWXYZ"      # 24: sem I e sem O
            "abcdefghijkmnpqrstuvwxyz"      # 24: sem l e sem o
            "23456789")                     # 8:  sem 0 e sem 1

DEFAULT_LENGTH = 16


def generate_password(length: int = DEFAULT_LENGTH) -> str:
    """Senha aleatoria de ``length`` caracteres, sem glifos ambiguos."""
    if length < 1:
        raise ValueError("length precisa ser >= 1")
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def has_ambiguous_characters(password: str) -> bool:
    """``True`` se a senha tem algum caractere que se confunde no console.

    Usado para avisar (nao para recusar) uma senha digitada pelo operador com
    ``--password``: quem escolhe a propria senha pode querer ``1`` e ``l``, e
    o painel nao tem autoridade para proibir.
    """
    return bool(set(password) & set("0Oo1lI_"))
