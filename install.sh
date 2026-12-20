#!/usr/bin/env bash
# =============================================================================
# James-assistant - instalador offline
# =============================================================================
#
# Instala o Hub no sistema onde este script esta' sendo executado. Nao baixa
# nada: todo o conteudo vem do proprio repositorio (o diretorio deste script),
# dos modelos ja' presentes em /models e dos pacotes do sistema operacional.
#
# O que faz:
#   1. copia o repositorio para /opt/james-assistant
#   2. cria /config, /memoria, /models e os diretorios de estado dos servicos
#   3. copia configs de exemplo e perfis sem sobrescrever o que ja' existe
#   4. troca as chaves de API "CHANGE_ME_*" por chaves aleatorias
#   5. inicializa /memoria e sessions.db (scripts/init_db.py)
#   6. gera /etc/hub/secret e /config/admin.json (senha aleatoria)
#   7. habilita os servicos (systemd ou openrc, conforme a base)
#
# Contrato consumido por scripts/build-image.sh (imagens em massa):
#   install.sh --non-interactive --profile <perfil>
#   install.sh --non-interactive --profile <perfil> --base alpine
#
# Uso manual:
#   sudo ./install.sh --profile gpu-simples
#   sudo ./install.sh --help
#
# Exit codes: 0 ok | 1 uso invalido | 2 pre-requisito ausente | 3 falha
# =============================================================================

set -Eeuo pipefail

SCRIPT_VERSION="1.0.0"

# --- caminhos do contrato ---------------------------------------------------
# Os mesmos defaults de hub/main.py, scripts/run_api.py e das units systemd.
OPT_DIR="/opt/james-assistant"
CONFIG_DIR="/config"
MEMORIA_DIR="/memoria"
MODELS_DIR="/models"
SCHEMA_DIR="/usr/share/james-assistant/schemas"
ETC_HUB_DIR="/etc/hub"
STATE_DIR="/var/lib/hub"
# Componentes externos: onde o instalador grava o estado e onde o usuario deixa
# o pacote offline (pendrive copiado a mao ou por scp).
COMPONENTS_DIR="$STATE_DIR/components"
PACKAGES_DIR="$OPT_DIR/packages"
CACHE_DIRS=(
    "/var/cache/greetings"
    "/var/cache/chime"
    "/var/cache/kokoro"
    "/var/cache/llama"
    "/var/cache/wake-word"
)
RUN_DIRS=(
    "/run/llama"
)
CRED_FILE="/root/james-credentials.txt"

# Bind do painel admin. 0.0.0.0 = todas as interfaces locais, para o morador
# abrir http://<ip-da-maquina>:8090/admin/ do celular ou do PC da casa.
# Acesso de fora da LAN continua bloqueado pela validacao em hub.admin.
ADMIN_LISTEN_HOST="0.0.0.0"
ADMIN_LISTEN_PORT="8090"

# --- argumentos -------------------------------------------------------------
PROFILE="gpu-simples"
BASE=""
NON_INTERACTIVE=0
SKIP_SERVICES=0
SERVICES_ONLY=0

EXIT_OK=0
EXIT_USAGE=1
EXIT_PREREQ=2
EXIT_FAIL=3

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# --- logging ----------------------------------------------------------------
# stderr de proposito: stdout fica livre para quem capturar o script.
log()  { printf '%s [INFO]  %s\n'  "$(date +%H:%M:%S)" "$*" >&2; }
warn() { printf '%s [WARN]  %s\n'  "$(date +%H:%M:%S)" "$*" >&2; }
err()  { printf '%s [ERROR] %s\n'  "$(date +%H:%M:%S)" "$*" >&2; }

die() {
    local code="$1"
    shift
    err "$*"
    exit "$code"
}

# Senha para o operador DIGITAR: sem 0/O/o, 1/l/I nem sublinhado (ver
# hub/passwords.py). Usa o modulo do proprio projeto em vez de repetir o
# alfabeto aqui -- duas copias divergem, e a divergencia so' aparece quando
# alguem tenta digitar a senha no console e nao consegue.
#
# $OPT_DIR ainda pode nao existir quando esta funcao e' chamada (as senhas sao
# geradas antes do stage_repo em alguns fluxos), entao a busca cai para o
# diretorio do proprio install.sh.
james_generate_password() {
    local length="${1:-16}" root=""
    for root in "$OPT_DIR" "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; do
        if [ -f "$root/hub/passwords.py" ]; then
            python3 -c "import sys; sys.path.insert(0, '$root'); from hub.passwords import generate_password; print(generate_password($length))"
            return 0
        fi
    done
    # Ultimo recurso: o alfabeto sem ambiguos, inline. Nao e' duplicacao por
    # gosto -- e' o caso em que o repositorio nao esta' acessivel.
    python3 -c "import secrets; a='ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789'; print(''.join(secrets.choice(a) for _ in range($length)))"
}

# set -E (acima) e' o que faz este trap valer dentro de funcoes: sem errtrace,
# o ERR so' dispara no escopo principal e um `false` dentro de funcao matava o
# script sem mensagem nenhuma.
on_error() {
    local rc=$?
    err "falhou (rc=$rc) na linha $LINENO: $BASH_COMMAND"
    exit "$EXIT_FAIL"
}
trap on_error ERR

usage() {
    cat <<'USAGE'
James-assistant - instalador offline

Uso:
  sudo ./install.sh [opcoes]

Opcoes:
  --profile <nome>    perfil de hardware (default: gpu-simples)
                      nomes canonicos em profiles/: cpu-only, gpu-simples,
                      multi-gpu, gpu-fallback, experimental-offload
  --base <nome>       debian | alpine | ubuntu (default: detectado)
  --non-interactive   nao pergunta nada (usado pelo build de imagens)
  --skip-services     instala arquivos mas nao habilita servicos
  --services-only     so' reaplica unidades/init scripts (maquina ja'
                      instalada; nao toca em config nem em dados)
  --version           mostra a versao
  --help              esta ajuda

Instala em /opt/james-assistant e usa /config, /memoria, /models.
Nao acessa a rede. Exit codes: 0 ok, 1 uso, 2 pre-requisito, 3 falha.
USAGE
}

parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --profile)
                [ $# -ge 2 ] || die "$EXIT_USAGE" "--profile exige um valor"
                PROFILE="$2"; shift 2 ;;
            --profile=*)
                PROFILE="${1#*=}"; shift ;;
            --base)
                [ $# -ge 2 ] || die "$EXIT_USAGE" "--base exige um valor"
                BASE="$2"; shift 2 ;;
            --base=*)
                BASE="${1#*=}"; shift ;;
            --non-interactive|-y)
                NON_INTERACTIVE=1; shift ;;
            --skip-services)
                SKIP_SERVICES=1; shift ;;
            --services-only)
                # Reaplica SO' unidades/init scripts numa instalacao existente.
                # Necessario quando o repositorio ganha uma unit nova (foi o
                # caso de james-installer e dos init scripts do Kokoro) e
                # reinstalar tudo seria lento e arriscado.
                SERVICES_ONLY=1; shift ;;
            --version|-V)
                printf '%s\n' "$SCRIPT_VERSION"; exit "$EXIT_OK" ;;
            --help|-h)
                usage; exit "$EXIT_OK" ;;
            *)
                err "opcao desconhecida: $1"
                usage
                exit "$EXIT_USAGE" ;;
        esac
    done

    case "$PROFILE" in
        cpu-only|gpu-simples|multi-gpu|gpu-fallback|experimental-offload) ;;
        # O prompt original citava "P0-cpu-only"; os arquivos em profiles/ ja'
        # foram renomeados para o nome canonico. Mensagem util em vez de erro
        # obscuro la' na frente.
        P*)
            die "$EXIT_USAGE" "perfil '$PROFILE' usa o nome antigo com prefixo. Use '${PROFILE#P?-}' (arquivos em profiles/ nao tem mais o prefixo)." ;;
        *)
            die "$EXIT_USAGE" "perfil desconhecido: $PROFILE (veja profiles/)" ;;
    esac
}

detect_base() {
    if [ -n "$BASE" ]; then
        case "$BASE" in
            debian|alpine|ubuntu) return 0 ;;
            *) die "$EXIT_USAGE" "base invalida: $BASE (debian, alpine ou ubuntu)" ;;
        esac
    fi
    if [ -f /etc/alpine-release ]; then
        BASE="alpine"
    elif [ -r /etc/os-release ]; then
        # shellcheck disable=SC1091
        BASE="$( . /etc/os-release && printf '%s' "${ID:-debian}" )"
        case "$BASE" in
            debian|ubuntu) ;;
            *) BASE="debian" ;;
        esac
    else
        BASE="debian"
    fi
}

require_root() {
    [ "$(id -u)" -eq 0 ] || die "$EXIT_PREREQ" "precisa de root (use sudo)"
}

have() { command -v "$1" >/dev/null 2>&1; }

# python3 e' a unica dependencia realmente obrigatoria: o Hub inteiro e' Python
# stdlib. Tenta instalar pelo gerenciador da base e, se nao der, para' com
# instrucao clara em vez de falhar no meio.
ensure_python() {
    if have python3; then
        local ver
        ver="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
        log "python3 $ver encontrado"
        return 0
    fi

    warn "python3 ausente; tentando instalar pelo gerenciador de pacotes"
    case "$BASE" in
        alpine) apk add --no-cache python3 >/dev/null 2>&1 || true ;;
        *)      apt-get update -qq >/dev/null 2>&1 || true
                apt-get install -y --no-install-recommends python3 >/dev/null 2>&1 || true ;;
    esac

    have python3 || die "$EXIT_PREREQ" \
        "python3 nao encontrado. Instale-o (Debian/Ubuntu: apt install python3; Alpine: apk add python3) e rode de novo."
}

# ---------------------------------------------------------------------------
# usuario e diretorios
# ---------------------------------------------------------------------------
# O grupo tem que existir separado do usuario: as units usam User=hub e
# Group=hub, e `chown hub:hub` falha com "unknown user/group" se nao houver
# grupo chamado hub. No Alpine, `adduser -S` cria o usuario no grupo nogroup
# (gid 65533) - foi assim que a primeira versao quebrou ao dar chown em
# /memoria.
ensure_group() {
    grep -q '^hub:' /etc/group && return 0
    case "$BASE" in
        alpine) addgroup -S hub \
                    || die "$EXIT_FAIL" "nao consegui criar o grupo hub" ;;
        *)      groupadd --system hub \
                    || die "$EXIT_FAIL" "nao consegui criar o grupo hub" ;;
    esac
    log "grupo hub criado"
}

ensure_user() {
    ensure_group

    if id hub >/dev/null 2>&1; then
        # Instalacao anterior pode ter criado o usuario sem o grupo hub.
        if [ "$(id -gn hub 2>/dev/null || true)" != "hub" ]; then
            warn "usuario hub existe mas o grupo primario nao e' hub; ajustando"
            case "$BASE" in
                alpine) addgroup hub hub >/dev/null 2>&1 || true ;;
                *)      usermod -g hub hub >/dev/null 2>&1 || true ;;
            esac
        fi
        log "usuario hub ja' existe"
        return 0
    fi

    case "$BASE" in
        alpine)
            adduser -S -D -H -G hub -h "$STATE_DIR" -s /sbin/nologin hub \
                || die "$EXIT_FAIL" "nao consegui criar o usuario hub" ;;
        *)
            useradd --system --gid hub --home-dir "$STATE_DIR" --no-create-home \
                --shell /usr/sbin/nologin hub \
                || die "$EXIT_FAIL" "nao consegui criar o usuario hub" ;;
    esac
    log "usuario hub criado"
}

# /dev/snd/* e' root:audio 0660: o Hub (usuario hub) so' grava o microfone se
# estiver neste grupo. Feito na instalacao base e de novo ao instalar o pacote
# de audio, para maquinas que ja' estavam instaladas.
ensure_audio_group() {
    if ! grep -q "^audio:" /etc/group; then
        groupadd -r audio 2>/dev/null || addgroup -S audio 2>/dev/null || true
    fi
    if id -nG hub 2>/dev/null | tr ' ' '\n' | grep -qx audio; then
        return 0
    fi
    usermod -a -G audio hub 2>/dev/null || addgroup hub audio 2>/dev/null || true
    log "usuario hub adicionado ao grupo audio"
}

ensure_dirs() {
    local dirs=(
        "$CONFIG_DIR" "$CONFIG_DIR/profiles"
        "$MEMORIA_DIR" "$MEMORIA_DIR/raw" "$MEMORIA_DIR/windows"
        "$MEMORIA_DIR/daily" "$MEMORIA_DIR/weekly"
        "$MODELS_DIR" "$STATE_DIR" "$ETC_HUB_DIR" "$SCHEMA_DIR"
        # Estado e fila do instalador de componentes (botao "Instalar" do
        # painel). O admin.service escreve em requests/; james-installer.path
        # observa esse diretorio e dispara a unit privilegiada.
        "$COMPONENTS_DIR" "$COMPONENTS_DIR/requests" "$COMPONENTS_DIR/downloads"
        "$COMPONENTS_DIR/cache" "$PACKAGES_DIR"
        /usr/share/james-assistant
        /usr/local/bin
    )
    dirs+=("${CACHE_DIRS[@]}" "${RUN_DIRS[@]}")

    local d
    for d in "${dirs[@]}"; do
        mkdir -p "$d"
    done

    # Os servicos rodam como hub e precisam escrever em memoria, estado e
    # caches. /models e' somente leitura (montado read-only pelas units) e
    # fica com root para que um comprometimento do Hub nao troque o .gguf.
    chown -R hub:hub "$MEMORIA_DIR" "$STATE_DIR" "$CONFIG_DIR" "$ETC_HUB_DIR" \
        || die "$EXIT_FAIL" "chown hub:hub falhou (usuario/grupo hub ausente?)"
    # O painel (User=hub) precisa criar o pedido em requests/; a unit de
    # instalacao roda como root e le' o mesmo diretorio. 0750 no pai mantem
    # "outros" fora.
    chown root:hub "$COMPONENTS_DIR" 2>/dev/null || true
    chmod 0755 "$COMPONENTS_DIR" 2>/dev/null || true
    # requests/, downloads/ e cache/ sao escritos pelo painel (usuario hub); o
    # pai fica com root para o painel nao poder criar outros diretorios nem
    # trocar os arquivos de estado que o instalador grava. cache/ guarda a
    # ultima consulta ao catalogo (inclusive as falhas), para o painel nao pagar
    # o timeout de rede a cada carregamento de pagina.
    for sub in requests downloads cache; do
        chown hub:hub "$COMPONENTS_DIR/$sub" 2>/dev/null || true
        chmod 0750 "$COMPONENTS_DIR/$sub" 2>/dev/null || true
    done
    # O pacote offline pode vir do usuario; root:hub com leitura para o grupo
    # evita que o painel — que roda como hub — precise de root para ler.
    chown -R root:hub "$PACKAGES_DIR" 2>/dev/null || true
    chmod -R g+rX "$PACKAGES_DIR" 2>/dev/null || true
    for d in "${CACHE_DIRS[@]}" "${RUN_DIRS[@]}"; do
        chown hub:hub "$d" || die "$EXIT_FAIL" "chown hub:hub falhou em $d"
    done
    chown root:hub "$MODELS_DIR" || die "$EXIT_FAIL" "chown root:hub falhou em $MODELS_DIR"
    chmod 0755 "$MODELS_DIR"
    chmod 0750 "$STATE_DIR" "$ETC_HUB_DIR"
    # /config tem chave de API dentro; 0750 fecha para "outros" e deixa o
    # grupo hub (admin.service) escrever.
    chmod 0750 "$CONFIG_DIR"

    log "diretorios criados"
}

# /run e' tmpfs: /run/llama desaparece a cada boot e a unit do llama-server
# falha no namespacing se o caminho nao existir. O tmpfiles.d recria no boot.
write_tmpfiles() {
    [ "$BASE" = "alpine" ] && return 0

    local file="/etc/tmpfiles.d/james-assistant.conf"
    mkdir -p "$(dirname "$file")"
    {
        printf '# Gerado por install.sh - diretorios de estado do James-assistant.\n'
        printf '# /run e tmpfs: sem esta linha a unit do llama-server falha no\n'
        printf '# reboot com "Failed to set up mount namespacing".\n'
        printf 'd /var/lib/hub 0750 hub hub -\n'
        local d
        for d in "${CACHE_DIRS[@]}"; do
            printf 'd %s 0750 hub hub -\n' "$d"
        done
        for d in "${RUN_DIRS[@]}"; do
            printf 'd %s 0750 hub hub -\n' "$d"
        done
    } > "$file"
    chmod 0644 "$file"

    if have systemd-tmpfiles; then
        systemd-tmpfiles --create "$file" >/dev/null 2>&1 || \
            warn "systemd-tmpfiles falhou; os diretorios de /run serao criados no boot"
    fi
    log "tmpfiles.d escrito em $file"
}

# ---------------------------------------------------------------------------
# arquivos do projeto
# ---------------------------------------------------------------------------
stage_repo() {
    if [ "$REPO_DIR" = "$OPT_DIR" ]; then
        log "repositorio ja' esta' em $OPT_DIR"
        return 0
    fi

    log "copiando $REPO_DIR -> $OPT_DIR"
    local tmp="${OPT_DIR}.new"
    local old="${OPT_DIR}.old"

    rm -rf "$tmp"
    mkdir -p "$tmp"
    cp -a "$REPO_DIR/." "$tmp/"

    # Nada disso pertence a uma instalacao: historico git, CI, firmware dos
    # satelites (compilado em outra maquina), artefatos de build e modelos
    # (que vivem em /models, possivelmente em outro disco).
    rm -rf "$tmp/.git" "$tmp/out" "$tmp/build" "$tmp/models" \
           "$tmp/.github" "$tmp/firmware" 2>/dev/null || true
    find "$tmp" -type d -name '__pycache__' -prune -exec rm -rf {} + 2>/dev/null || true
    find "$tmp" -type f -name '*.pyc' -delete 2>/dev/null || true

    [ -f "$tmp/install.sh" ] || die "$EXIT_FAIL" "copia incompleta: $tmp/install.sh ausente"

    rm -rf "$old"
    if [ -d "$OPT_DIR" ]; then
        mv "$OPT_DIR" "$old"
    fi
    mv "$tmp" "$OPT_DIR"
    rm -rf "$old"

    chmod 0755 "$OPT_DIR/install.sh"
    find "$OPT_DIR/scripts" -name '*.sh' -exec chmod 0755 {} + 2>/dev/null || true
    log "repositorio instalado em $OPT_DIR"
}

# Copia sem sobrescrever: /config pode ter edicao do operador.
copy_if_absent() {
    local src="$1" dst="$2"
    if [ -e "$dst" ]; then
        return 0
    fi
    cp "$src" "$dst"
    log "config criada: $dst"
}

stage_config() {
    local src="$REPO_DIR/config"
    local f name

    [ -d "$src" ] || die "$EXIT_FAIL" "diretorio config/ ausente no repositorio"

    # Exemplos e configs reais: os .example ficam ao lado para o init_db
    # completar o que faltar. Nada e' sobrescrito.
    for f in "$src"/*.example.json "$src"/*.example.yaml "$src"/*.json "$src"/*.yaml; do
        [ -f "$f" ] || continue
        name="$(basename "$f")"
        copy_if_absent "$f" "$CONFIG_DIR/$name"
    done

    # greetings.yaml mora em doc/config/ no repositorio, mas o Hub e o
    # prerender procuram em /config/greetings.yaml. Sem esta copia o Hub
    # desabilita saudacoes ("saudacoes desabilitadas: /config/greetings.yaml")
    # e o prerender sai 2 (EXIT_CONFIG), deixando a unit em failed no boot.
    if [ -f "$REPO_DIR/doc/config/greetings.yaml" ]; then
        copy_if_absent "$REPO_DIR/doc/config/greetings.yaml" "$CONFIG_DIR/greetings.yaml"
    fi

    local p
    for p in "$REPO_DIR"/profiles/*.json; do
        [ -f "$p" ] || continue
        copy_if_absent "$p" "$CONFIG_DIR/profiles/$(basename "$p")"
    done

    [ -f "$CONFIG_DIR/profiles/$PROFILE.json" ] || \
        die "$EXIT_FAIL" "perfil $PROFILE nao encontrado em $CONFIG_DIR/profiles"

    chown -R hub:hub "$CONFIG_DIR" 2>/dev/null || true
    chmod 0640 "$CONFIG_DIR"/*.json 2>/dev/null || true
    log "configs e perfis prontos em $CONFIG_DIR"
}

stage_schemas() {
    local src="$REPO_DIR/doc/schemas"
    [ -d "$src" ] || die "$EXIT_FAIL" "doc/schemas/ ausente no repositorio"
    # Schemas acompanham a versao do codigo: sobrescrever e' correto.
    mkdir -p "$SCHEMA_DIR"
    cp -f "$src"/* "$SCHEMA_DIR/"
    chmod 0644 "$SCHEMA_DIR"/*
    log "schemas copiados para $SCHEMA_DIR"
}

# As chaves de exemplo (CHANGE_ME_*) sao publicas porque estao no repositorio.
# Gerar uma por device na instalacao e' o que impede que a chave de todas as
# imagens clonadas de um pendrive seja a mesma.
rotate_api_keys() {
    local devices="$CONFIG_DIR/devices.json"
    [ -f "$devices" ] || { warn "$devices ausente; pulando rotacao de chaves"; return 0; }

    python3 - "$devices" "$CRED_FILE" <<'PY'
import json
import os
import secrets
import sys

path, cred_path = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as handle:
    data = json.load(handle)

rotated = []
for device in data.get("devices") or []:
    key = device.get("api_key") or ""
    if key.startswith("CHANGE_ME") or not key:
        device["api_key"] = secrets.token_hex(24)
        rotated.append((device.get("device_id", "?"), device["api_key"]))

if rotated:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    os.replace(tmp, path)
    os.chmod(path, 0o640)

    with open(cred_path, "w", encoding="utf-8") as handle:
        handle.write("# James-assistant - chaves geradas nesta instalacao\n")
        handle.write("# O Hub espera o header X-API-Key em cada request.\n\n")
        for device_id, key in rotated:
            handle.write("%-12s %s\n" % (device_id, key))
    os.chmod(cred_path, 0o600)
    print("rotated=%d" % len(rotated))
else:
    print("rotated=0")
PY

    # O python acima roda como root e reescreve devices.json; sem este chown
    # o arquivo fica root:root 0640 e o Hub (User=hub) nao consegue ler a
    # chave que ele mesmo deveria aceitar.
    chown hub:hub "$devices" || die "$EXIT_FAIL" "chown de $devices falhou"
    chmod 0640 "$devices"
}

# Garante um aparelho dedicado ao chat por texto (id ``chat``).
#
# A janela de conversa e o historico sao POR APARELHO. Sem um id proprio, o
# chat do navegador cairia na conversa do primeiro comodo da lista -- e a
# pagina mostraria (e continuaria) o que foi falado na sala. Com ``chat``, o
# texto tem a propria janela, como se fosse mais um terminal da casa.
#
# Roda depois de rotate_api_keys (que reescreve $CRED_FILE) e antes de
# stage_admin_credentials (que ANEXA linhas). Aqui so' anexamos -- reescrever
# apagaria a senha do admin.
ensure_chat_device() {
    local devices="$CONFIG_DIR/devices.json"
    [ -f "$devices" ] || { warn "$devices ausente; pulando aparelho chat"; return 0; }

    local key
    key="$(python3 - "$devices" "$CRED_FILE" <<'PY'
import json
import os
import secrets
import sys

path, cred_path = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as handle:
    data = json.load(handle)

devices = data.setdefault("devices", [])
for device in devices:
    if device.get("device_id") == "chat":
        print("")            # ja' existe: nada a fazer
        raise SystemExit(0)

key = "chat_" + secrets.token_hex(16)
devices.append({
    "device_id": "chat",
    "display_name": "Chat no navegador",
    "api_key": key,
    "enabled": True,
    "greeting_enabled": False,
    "playful_enabled": False,
    # So' texto: nenhuma saida de audio a escolher.
    "output_type": "none",
    "output_target": "",
})

tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as handle:
    json.dump(data, handle, indent=2, ensure_ascii=False)
    handle.write("\n")
os.replace(tmp, path)
os.chmod(path, 0o640)

with open(cred_path, "a", encoding="utf-8") as handle:
    handle.write("%-12s %s\n" % ("chat", key))
os.chmod(cred_path, 0o600)
print(key)
PY
)" || { warn "nao consegui garantir o aparelho chat"; return 0; }

    if [ -n "$key" ]; then
        chown hub:hub "$devices" 2>/dev/null || true
        log "aparelho chat criado (chave em $CRED_FILE)"
    else
        log "aparelho chat ja' existia"
    fi
}

# Garante o aparelho ``local``: e' quem o voice-loop.service usa para falar
# com o Hub quando a maquina tem microfone e alto-falante na propria placa-mae
# (o Hub nao toca audio sozinho; cada aparelho/cliente toca o WAV devolvido).
#
# A saida padrao e' ALSA direto (``plughw:0,0``), que funciona sem PipeWire;
# se a placa estiver em outro indice C,D, o proprio voice-loop detecta por
# ``aplay -l`` como fallback. Painel: aba Aparelhos permite trocar para
# ``pipewire_sink`` + nome do sink quando houver PipeWire.
ensure_local_device() {
    local devices="$CONFIG_DIR/devices.json"
    [ -f "$devices" ] || { warn "$devices ausente; pulando aparelho local"; return 0; }

    local key
    key="$(python3 - "$devices" "$CRED_FILE" <<'PY'
import json
import os
import secrets
import sys

path, cred_path = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as handle:
    data = json.load(handle)

devices = data.setdefault("devices", [])
for device in devices:
    if device.get("device_id") == "local":
        print("")            # ja' existe: nada a fazer
        raise SystemExit(0)

key = "local_" + secrets.token_hex(16)
devices.append({
    "device_id": "local",
    "display_name": "Painel local (microfone e alto-falante)",
    "api_key": key,
    "enabled": True,
    "greeting_enabled": False,
    "playful_enabled": False,
    "output_type": "alsa",
    "output_target": "plughw:0,0",
})

tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as handle:
    json.dump(data, handle, indent=2, ensure_ascii=False)
    handle.write("\n")
os.replace(tmp, path)
os.chmod(path, 0o640)

with open(cred_path, "a", encoding="utf-8") as handle:
    handle.write("%-12s %s\n" % ("local", key))
os.chmod(cred_path, 0o600)
print(key)
PY
)" || { warn "nao consegui garantir o aparelho local"; return 0; }

    if [ -n "$key" ]; then
        chown hub:hub "$devices" 2>/dev/null || true
        log "aparelho local criado (chave em $CRED_FILE)"
    else
        log "aparelho local ja' existia"
    fi
}

# O admin.service recusa subir sem /etc/hub/secret (chave HMAC do cookie de
# sessao). Numa imagem em massa nao existe operador para rodar o passo do
# README, entao o segredo e' gerado aqui.
stage_admin_secret() {
    local secret="$ETC_HUB_DIR/secret"
    if [ -f "$secret" ]; then
        log "segredo HMAC do admin ja' existe; preservando"
        return 0
    fi
    python3 -c 'import secrets; print(secrets.token_bytes(64).hex())' > "$secret"
    chown hub:hub "$secret"
    chmod 0400 "$secret"
    log "segredo HMAC do admin criado em $secret"
}

# /config/admin.json precisa existir para o admin subir. Sem entrada do
# operador, a senha e' aleatoria e fica registrada em $CRED_FILE (0600).
stage_admin_credentials() {
    local path="$CONFIG_DIR/admin.json"
    if [ -f "$path" ]; then
        log "$path ja' existe; preservando"

        # O arquivo tem o HASH; a senha em claro so' existe no $CRED_FILE.
        # Se a linha do admin sumiu (ex.: alguem reescreveu as chaves e
        # perdeu o resto do arquivo), a senha do painel e' irrecuperavel --
        # e' preciso resetar. Avisar aqui evita o operador descobrir isso
        # so' quando tentar entrar no admin.
        if [ -f "$CRED_FILE" ] && ! grep -q '^admin ' "$CRED_FILE"; then
            warn "a senha do admin nao esta' em $CRED_FILE (so' o hash em $path)"
            warn "para definir uma nova senha, rode como root:"
            warn "  python3 $OPT_DIR/scripts/reset_admin_password.py"
        fi
        return 0
    fi

    local password
    # hub.passwords: alfabeto sem 0/O/o, 1/l/I e sem sublinhado. O token_urlsafe
    # que estava aqui sortea de base64url, que tem os tres pares confundiveis --
    # e o operador digita essa senha no console ou no celular.
    password="$(james_generate_password 24)"

    python3 - "$path" "$password" "$ADMIN_LISTEN_HOST" "$ADMIN_LISTEN_PORT" <<'PY'
import hashlib
import json
import secrets
import sys

path, password, listen_host, listen_port = sys.argv[1:5]
salt = secrets.token_bytes(16)
digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 600000)
payload = {
    "username": "admin",
    "password_hash": "pbkdf2_sha256$600000$%s$%s" % (salt.hex(), digest.hex()),
    # O painel existe para o morador ajustar o sistema sem terminal, entao por
    # padrao ele abre na rede da casa. `hub.admin` recusa qualquer endereco
    # fora de loopback/RFC1918 - um IP publico nao passa por aqui.
    "listen_host": listen_host,
    "listen_port": int(listen_port),
}
with open(path, "w", encoding="utf-8") as handle:
    json.dump(payload, handle, indent=2)
    handle.write("\n")
PY

    chown hub:hub "$path"
    chmod 0640 "$path"

    if [ ! -f "$CRED_FILE" ]; then
        printf '# James-assistant - credenciais geradas nesta instalacao\n' > "$CRED_FILE"
        chmod 0600 "$CRED_FILE"
    fi
    printf 'admin        usuario admin / senha %s\n' "$password" >> "$CRED_FILE"

    log "credencial do admin criada ($path); senha em $CRED_FILE"
}

# Garante que a conta `hub` (console e SSH) possa de fato entrar.
#
# Numa maquina instalada por este script -- e nao bootada pela imagem -- a
# conta era criada por `ensure_user` com `--shell /usr/sbin/nologin` e SEM
# senha. O operador recebe um credentials.txt dizendo "Usuario: hub / Senha: X"
# e nenhuma senha entra: o sshd recusa (nao ha senha para conferir) e o
# `nologin` bloquearia o console de qualquer forma. O sintoma reportado foi
# exatamente "a senha do credentials.txt nao funciona no ssh", repetido em
# varias imagens -- o problema nao estava nelas.
#
# Aqui: shell real + senha gerada (registrada em $CRED_FILE, como as outras).
# Senha ja' existente nao e' tocada: na imagem ela vem do build.
ensure_hub_login() {
    id hub >/dev/null 2>&1 || { warn "usuario hub ausente; pulando login"; return 0; }

    local hash shell novo
    hash=$(grep '^hub:' /etc/shadow 2>/dev/null | cut -d: -f2)
    shell=$(grep '^hub:' /etc/passwd 2>/dev/null | cut -d: -f7)

    # `nologin`/`false` recusam o login ANTES de olhar a senha: com a senha
    # certa o operador ve' "This account is currently not available".
    case "$shell" in
        ""|*/nologin|*/false)
            case "$BASE" in
                alpine) novo="/bin/sh" ;;
                *)      novo="/bin/bash" ;;
            esac
            [ -x "$novo" ] || novo="/bin/sh"
            if usermod -s "$novo" hub 2>/dev/null \
               || sed -i "/^hub:/s|:[^:]*\$|:${novo}|" /etc/passwd 2>/dev/null; then
                log "shell de login do usuario hub: $novo"
            else
                warn "nao consegui trocar o shell do usuario hub por $novo"
            fi
            ;;
    esac

    # Vazio, `!`, `*` e `!*` sao "conta sem senha" -- nenhuma senha confere.
    case "$hash" in
        ""|"!"|"*"|"!*") ;;
        *)  log "usuario hub ja' tem senha; preservando"; return 0 ;;
    esac

    local password
    password="$(james_generate_password 16)"
    if ! printf 'hub:%s\n' "$password" | chpasswd 2>/dev/null; then
        warn "nao consegui definir a senha do usuario hub"
        warn "defina manualmente, como root: passwd hub"
        return 0
    fi

    if [ ! -f "$CRED_FILE" ]; then
        printf '# James-assistant - credenciais geradas nesta instalacao\n' > "$CRED_FILE"
        chmod 0600 "$CRED_FILE"
    fi
    # Mesmo formato da linha do admin: o build-image.sh le' este arquivo com
    # `sed -n 's/^admin[[:space:]]\+usuario .../'`; manter o padrao evita um
    # segundo jeito de escrever a mesma coisa.
    printf 'hub          usuario hub / senha %s\n' "$password" >> "$CRED_FILE"

    log "senha do usuario hub definida (console e SSH); esta' em $CRED_FILE"
}

# Conta do morador. O painel tem dois papeis: `admin` (a conta raiz acima, que
# mexe em modelos, contas e rede) e `user` (o morador, que ajusta aparelhos e
# saudacoes). A conta do morador nasce aqui para o usuario leigo ja' ter um
# login mais restrito no primeiro dia, sem precisar que o admin a crie.
#
# Senha aleatoria e registrada em $CRED_FILE, como a do admin: uma senha
# padrao publicada na imagem seria uma porta aberta em toda instalacao.
stage_user_account() {
    local path="$CONFIG_DIR/users.json"
    if [ -f "$path" ]; then
        log "$path ja' existe; preservando as contas"
        if [ -f "$CRED_FILE" ] && ! grep -q '^morador ' "$CRED_FILE"; then
            warn "a senha do morador nao esta' em $CRED_FILE"
            warn "para definir uma nova, use a aba Contas do painel (como admin)"
        fi
        return 0
    fi

    local password
    password="$(james_generate_password 16)"

    if ! python3 - "$path" "$password" <<'PY'
import hashlib
import json
import secrets
import sys
import time

path, password = sys.argv[1:3]
salt = secrets.token_bytes(16)
digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 600000)
payload = {"users": [{
    "username": "morador",
    "role": "user",
    "password_hash": "pbkdf2_sha256$600000$%s$%s" % (salt.hex(), digest.hex()),
    "created_ts": int(time.time()),
}]}
with open(path, "w", encoding="utf-8") as handle:
    json.dump(payload, handle, ensure_ascii=False, indent=2)
    handle.write("\n")
PY
    then
        warn "nao consegui criar $path; a conta do morador nao existe"
        return 0
    fi

    chown hub:hub "$path"
    chmod 0640 "$path"

    if [ ! -f "$CRED_FILE" ]; then
        printf '# James-assistant - credenciais geradas nesta instalacao\n' > "$CRED_FILE"
        chmod 0600 "$CRED_FILE"
    fi
    printf 'morador      usuario morador / senha %s (no painel: apenas aparelhos e saudacoes)\n' \
        "$password" >> "$CRED_FILE"

    log "conta do morador criada ($path); senha em $CRED_FILE"
}

# O perfil escolhido nao e' lido em runtime pelo Hub (o registry e' que manda),
# mas e' o valor certo para os comandos de diagnostico e para conferir depois
# com qual perfil a imagem saiu.
write_profile_marker() {
    printf '%s\n' "$PROFILE" > "$ETC_HUB_DIR/profile"
    chown hub:hub "$ETC_HUB_DIR/profile"
    chmod 0644 "$ETC_HUB_DIR/profile"
}

# O init_db roda como root e cria os arquivos que faltavam (devices.json,
# models.json, priorities.json, wake_word.yaml) a partir dos exemplos. Como o
# processo e' root, eles nascem root:root 0644/0600 e o Hub (User=hub) nao
# consegue le-los: o servico entra em loop de restart com
# "Permission denied: /config/devices.json".
#
# Este passo normaliza tudo depois que o init_db terminou. Roda no fim de
# proposito: qualquer arquivo criado por um passo anterior (root) e' coberto.
finalize_config_perms() {
    [ -d "$CONFIG_DIR" ] || return 0

    chown -R hub:hub "$CONFIG_DIR" \
        || die "$EXIT_FAIL" "chown -R hub:hub $CONFIG_DIR falhou"
    chmod 0750 "$CONFIG_DIR"

    local f
    for f in "$CONFIG_DIR"/*.json "$CONFIG_DIR"/*.yaml; do
        [ -f "$f" ] || continue
        chmod 0640 "$f"
    done
    for f in "$CONFIG_DIR"/profiles/*.json; do
        [ -f "$f" ] || continue
        chmod 0640 "$f"
    done
    chmod 0750 "$CONFIG_DIR/profiles" 2>/dev/null || true

    log "permissoes de $CONFIG_DIR normalizadas para hub:hub"
}

init_memory() {
    log "inicializando $MEMORIA_DIR e sessions.db"
    local rc=0
    ( cd "$OPT_DIR" && python3 -m scripts.init_db \
        --config-dir "$CONFIG_DIR" \
        --memoria-dir "$MEMORIA_DIR" \
        --schema-dir "$SCHEMA_DIR" \
        --profile "$PROFILE" ) || rc=$?

    case "$rc" in
        0) ;;
        4) die "$EXIT_FAIL" "sqlite3 sem FTS5; instale uma libsqlite3 com FTS5 habilitado (Alpine: apk add sqlite; Debian: libsqlite3-0)" ;;
        5) die "$EXIT_FAIL" "integrity_check falhou em $MEMORIA_DIR/sessions.db" ;;
        *) die "$EXIT_FAIL" "init_db falhou (rc=$rc)" ;;
    esac

    chown -R hub:hub "$MEMORIA_DIR"
    chmod 0750 "$MEMORIA_DIR"
}

# ---------------------------------------------------------------------------
# servicos
# ---------------------------------------------------------------------------
# As units NAO declaram CPUAffinity: o valor depende do perfil e da contagem
# de CPUs da maquina. Fixar 2 3 numa unidade e instalar num alvo de 2 nucleos
# faz o systemd recusar o start com status=215/CPUAFFINITY, e ai nenhum
# servico do James-assistant sobe. scripts/apply_affinity.py escreve os
# drop-ins com os nucleos que existem aqui; james-affinity.service repete o
# calculo a cada boot (o alvo pode ser outra maquina -- nas imagens live o
# install.sh roda no host de build, que tem outra contagem de CPUs).
write_affinity_dropins() {
    [ "$BASE" = "alpine" ] && return 0

    local rc=0
    ( cd "$OPT_DIR" && python3 -m scripts.apply_affinity \
        --config-dir "$CONFIG_DIR" \
        --profile "$PROFILE" ) || rc=$?

    case "$rc" in
        0) ;;
        2) warn "perfil sem nucleos utilizaveis; servicos sobem sem pinning de CPU" ;;
        *) warn "apply_affinity saiu $rc; servicos sobem sem pinning de CPU" ;;
    esac
}

enable_systemd() {
    # james-affinity.service e' WantedBy=sysinit.target: sem este enable o
    # drop-in de CPUAffinity nunca e' escrito no boot das imagens live, onde o
    # install.sh rodou num host com outra contagem de nucleos.
    # james-installer.path fica sempre ativo: e' ele que percebe um pedido de
    # instalacao feito pelo painel. A unit que ele dispara (james-installer)
    # NAO e' habilitada -- e' oneshot e so' roda quando ha' pedido.
    local units=(james-affinity.service james-hub.target retention.timer
                 consolidate.timer james-installer.path)
    local u rc=0

    if ! have systemctl; then
        warn "systemctl ausente; unidades nao habilitadas (instale systemd)"
        return 0
    fi

    for u in "${units[@]}"; do
        systemctl enable "$u" >/dev/null 2>&1 || { warn "nao consegui habilitar $u"; rc=1; }
    done

    # Em chroot o systemd nao esta' rodando e `enable` funciona (so' cria
    # symlinks), mas `is-enabled` pode reclamar. Nao e' erro de instalacao.
    if [ "$rc" -eq 0 ]; then
        log "servicos habilitados (systemd): ${units[*]}"
    fi
}

write_openrc_scripts() {
    local svc

    for svc in james-hub james-admin; do
        # O hub.api recebe host/porta na linha de comando: sao fixos
        # (0.0.0.0:8080) e mudar exige saber o que esta' fazendo.
        #
        # O admin e' diferente: NAO recebe --host/--port, porque le
        # listen_host/listen_port do /config/admin.json - arquivo que o
        # proprio painel edita. Fixar na unit obrigaria o morador a usar
        # terminal so' para mudar o endereco do painel.
        local cmd_args="-m scripts.run_api --host 0.0.0.0 --port 8080"
        if [ "$svc" = "james-admin" ]; then
            cmd_args="-m scripts.run_admin"
        fi

        cat > "/etc/init.d/$svc" <<EOF
#!/sbin/openrc-run
# Gerado por install.sh - James-assistant (Alpine/openrc).
description="James-assistant ($svc)"
command="/usr/bin/python3"
command_args="$cmd_args"
directory="$OPT_DIR"
command_user="hub:hub"
# supervise-daemon (e nao command_background) para o servico ser religado se
# cair, como Restart=on-failure no systemd. Com command_background os campos
# respawn_* sao ignorados e o Hub ficaria fora do ar ate um humano reiniciar.
supervisor=supervise-daemon
respawn_delay=5
respawn_max=0
pidfile="/run/$svc.pid"
output_log="/var/log/$svc.log"
error_log="/var/log/$svc.log"

depend() {
    need net
    after firewall
}

start_pre() {
    checkpath --directory --owner hub:hub --mode 0750 /var/lib/hub
    checkpath --directory --owner hub:hub --mode 0750 /var/cache/greetings
    touch "\$output_log"
    chown hub:hub "\$output_log"
}
EOF
        chmod 0755 "/etc/init.d/$svc"
        log "init script escrito: /etc/init.d/$svc"
    done

    # Servicos de componente que no systemd vem das units do repositorio e que
    # no openrc nao existiam: sem eles o painel instalaria o Kokoro e o
    # `rc-service kokoro` falharia com "service does not exist".
    write_openrc_component_scripts
    write_openrc_installer_trigger
}

# Equivalente openrc das units kokoro/wake-word. Os nomes batem com o que
# scripts/install_component.py usa ("kokoro", "wake-word"), para
# `rc-service kokoro restart` funcionar logo apos a instalacao.
write_openrc_component_scripts() {
    cat > /etc/init.d/kokoro <<'INIT'
#!/sbin/openrc-run
# Gerado por install.sh - Kokoro TTS na CPU (:8880, loopback).
description="James-assistant Kokoro TTS"
command="/usr/local/bin/kokoro-server"
command_args="--host 127.0.0.1 --port 8880"
command_user="hub:hub"
supervisor=supervise-daemon
respawn_delay=5
respawn_max=0
pidfile="/run/kokoro.pid"
output_log="/var/log/kokoro.log"
error_log="/var/log/kokoro.log"

depend() {
    need net
    # Sem isto o servico nao sobe no boot: /var/cache/kokoro e /models podem
    # ainda nao estar montados quando o openrc chega aqui.
    after localmount
}

start_pre() {
    checkpath --directory --owner hub:hub --mode 0750 /var/cache/kokoro
    touch "$output_log"
    chown hub:hub "$output_log"
}
INIT
    chmod 0755 /etc/init.d/kokoro

    cat > /etc/init.d/wake-word <<'INIT'
#!/sbin/openrc-run
# Gerado por install.sh - detector de palavra-gatilho na CPU.
description="James-assistant wake word"
# Um binario do sherpa-onnx (sherpa-onnx-keyword-spotter) nao aceita estas
# opcoes: precisa de encoder/decoder/joiner e de palavras-chave em tokens BPE.
# james-wake-word traduz, lendo a palavra de /config/wake_word.yaml.
command="/usr/local/bin/james-wake-word"
command_args="--model /models/wakeword --output-pipe /run/wake-word/event.pipe"
# Grupo primario 'audio' de proposito: /dev/snd/* e' root:audio 0660 e o
# supervise-daemon nao inicializa grupos suplementares -- com "hub:hub" o
# detector sobe, mas recebe "Permission denied" ao abrir o microfone.
command_user="hub:audio"
supervisor=supervise-daemon
respawn_delay=5
# 0 significaria reiniciar para sempre. Uma falha permanente (modelo ausente,
# por exemplo) virava um laco de 5 s enchando /var/log indefinidamente; medido
# no servidor real. 10 tentativas em 5 min e' espaco para um tropeco passageiro
# e depois o openrc marca o servico como falho, que e' o que o painel mostra.
respawn_max=10
respawn_period=300
pidfile="/run/wake-word.pid"
output_log="/var/log/wake-word.log"
error_log="/var/log/wake-word.log"

depend() {
    need net
    after localmount
}

start_pre() {
    # O FIFO precisa existir antes do exec; o systemd faz isso com
    # RuntimeDirectory=, aqui e' manual.
    checkpath --directory --owner hub:hub --mode 0750 /run/wake-word
    checkpath --directory --owner hub:hub --mode 0750 /var/cache/wake-word
    [ -p /run/wake-word/event.pipe ] || mkfifo -m 0660 /run/wake-word/event.pipe
    chown hub:hub /run/wake-word/event.pipe
    touch "$output_log"
    chown hub:hub "$output_log"
}
INIT
    chmod 0755 /etc/init.d/wake-word

    # NAO habilitados de proposito: kokoro/wake-word so' entram no boot depois
    # que o binario existe. Quem faz `rc-update add` e' o instalador de
    # componentes, ao terminar com sucesso.
    log "init scripts de componente escritos: kokoro, wake-word"

    write_openrc_llama_scripts
}

# Equivalente openrc de `llama-server@.service`: um servico por GPU.
#
# Faltava por completo. No Alpine o Hub subia, /v1/health respondia e todo
# modelo aparecia "available": false -- porque nada nunca iniciava o
# llama-server: a unit do systemd nao existe no openrc e nenhum script a
# substituia. Resultado pratico: /v1/ask respondia 503 "modelo indisponivel"
# para sempre.
#
# As GPUs sao descobertas em /config/models.json (campo "gpu"), nao no hardware:
# e' o mesmo criterio do ExecCondition da unit, e assim uma maquina CPU-only com
# "gpu": 0 tambem sobe (o llama.cpp ignora -ngl sem GPU).
write_openrc_llama_scripts() {
    local gpus
    gpus=$(python3 - <<'PY' 2>/dev/null
import json
try:
    models = json.load(open("/config/models.json")).get("models") or []
except (OSError, ValueError):
    models = []
seen = sorted({int(m["gpu"]) for m in models
               if str(m.get("gpu", "")).isdigit() and m.get("model_file")
               and m.get("port")})
print(" ".join(str(g) for g in seen))
PY
)
    if [ -z "$gpus" ]; then
        warn "nenhum modelo com gpu/porta em /config/models.json; llama-server nao sera' habilitado"
        return 0
    fi

    local gpu index
    for gpu in $gpus; do
        cat > "/etc/init.d/llama-server-$gpu" <<INIT
#!/sbin/openrc-run
# Gerado por install.sh - llama-server da GPU $gpu (porta vem de /config/models.json).
description="James-assistant llama-server (gpu $gpu)"
# run_llama faz execvp: o PID acompanhado e' o do llama-server de verdade.
command="/usr/bin/python3"
command_args="-m scripts.run_llama --gpu $gpu"
directory="/opt/james-assistant"
# CUDA_VISIBLE_DEVICES separa as placas: 1 GPU = 1 instancia, sem tensor split.
env="CUDA_VISIBLE_DEVICES=$gpu HIP_VISIBLE_DEVICES=$gpu"
command_user="hub:hub"
supervisor=supervise-daemon
respawn_delay=10
respawn_max=10
respawn_period=600
pidfile="/run/llama-$gpu.pid"
output_log="/var/log/llama-$gpu.log"
error_log="/var/log/llama-$gpu.log"

depend() {
    need net
    # Carregar um GGUF de 2-5 GB depende de /models estar montado.
    after localmount
    # O Hub responde 503 enquanto o modelo nao carrega; subir depois e' o
    # esperado (o Hub atende /v1/health desde o primeiro segundo).
    before james-hub
}

start_pre() {
    checkpath --directory --owner hub:hub --mode 0750 /run/llama
    touch "\$output_log"
    chown hub:hub "\$output_log"
}
INIT
        chmod 0755 "/etc/init.d/llama-server-$gpu"
        if [ -x /usr/local/bin/llama-server ]; then
            rc-update add "llama-server-$gpu" default >/dev/null 2>&1 \
                || warn "nao consegui habilitar llama-server-$gpu"
            log "llama-server-$gpu habilitado (modelo em /config/models.json)"
        else
            log "llama-server-$gpu escrito; sobe quando o binario existir"
        fi
    done
}

# OpenRC nao tem equivalente ao `.path` do systemd: nao existe um observador de
# arquivo nativo. O gatilho aqui e' o cron de 1 minuto do busybox, que ja' roda
# em toda instalacao Alpine. Latencia de ate' 60 s para o botao "Instalar" --
# aceitavel, e o painel mostra "instalando..." enquanto espera.
#
# O script so' faz algo quando existe pedido, entao o custo em repouso e' um
# teste de glob por minuto.
write_openrc_installer_trigger() {
    local dir="/etc/periodic/1min"
    mkdir -p "$dir"
    cat > "$dir/james-installer" <<'PERIODIC'
#!/bin/sh
# Gerado por install.sh - processa pedidos de instalacao feitos pelo painel.
# Roda como root (o cron do sistema executa como root) e e' o unico ponto do
# sistema que instala binarios em tempo de operacao.
set -e
REQUESTS="/var/lib/hub/components/requests"
[ -d "$REQUESTS" ] || exit 0
# O glob sem casamento fica literal em sh; testar com ls e' o jeito portavel.
if ! ls "$REQUESTS"/*.request >/dev/null 2>&1; then
    exit 0
fi
exec /usr/bin/python3 /opt/james-assistant/scripts/install_component.py --all-pending
PERIODIC
    chmod 0755 "$dir/james-installer"
    log "gatilho do instalador escrito: $dir/james-installer"

    # O crond do Alpine NAO executa /etc/periodic/1min por padrao: o crontab
    # de fabrica so' chama 15min/hourly/daily/weekly/monthly. Sem esta linha o
    # gatilho existiria e nunca rodaria -- o pior tipo de falha, porque o
    # painel mostraria "instalando" para sempre.
    local crontab="/etc/crontabs/root"
    mkdir -p /etc/crontabs
    touch "$crontab"
    if ! grep -q 'run-parts /etc/periodic/1min' "$crontab" 2>/dev/null; then
        printf '* * * * * run-parts /etc/periodic/1min\n' >> "$crontab"
        chmod 0600 "$crontab"
        log "crontab atualizado: run-parts /etc/periodic/1min"
    fi

    # Sem crond rodando o gatilho nunca dispara. Habilitar aqui evita o
    # sintoma silencioso de "cliquei em instalar e nada aconteceu".
    if have rc-update; then
        rc-update add crond default >/dev/null 2>&1 \
            || warn "nao consegui habilitar o crond (o botao Instalar nao vai funcionar)"
        # Reiniciar (nao start) para o crond reler o crontab alterado.
        if have rc-service; then
            rc-service crond restart >/dev/null 2>&1 \
                || rc-service crond start >/dev/null 2>&1 || true
        fi
    fi
}

enable_openrc() {
    if ! have rc-update; then
        warn "rc-update ausente; servicos nao habilitados"
        return 0
    fi
    local svc
    for svc in james-hub james-admin; do
        rc-update add "$svc" default >/dev/null 2>&1 || warn "nao consegui adicionar $svc ao runlevel"
    done
    log "servicos habilitados (openrc): james-hub james-admin"
}

# Ferramentas que o operador usa no dia a dia ficam em /usr/local/bin, para
# nao depender de lembrar o caminho dentro de /opt/james-assistant/scripts.
#
#   growroot.sh                  cresce a raiz no boot (init abaixo)
#   james-install-to-disk.sh     copia o sistema para o disco interno
#   james-reset-admin-password   redefine a senha do painel admin
#   james-chat                   conversa por texto com o assistente
install_helper_scripts() {
    local src dest
    local pairs="
        $OPT_DIR/scripts/growroot.sh:/usr/local/bin/growroot.sh
        $OPT_DIR/scripts/install-to-disk.sh:/usr/local/bin/james-install-to-disk.sh
        $OPT_DIR/scripts/install-to-disk.sh:/usr/local/bin/james-install-to-disk
        $OPT_DIR/scripts/reset_admin_password.py:/usr/local/bin/james-reset-admin-password
        $OPT_DIR/scripts/install_component.py:/usr/local/bin/james-install-component
        $OPT_DIR/scripts/sherpa_wake.py:/usr/local/bin/james-wake-word
        $OPT_DIR/scripts/chat_cli.py:/usr/local/bin/james-chat
        $OPT_DIR/scripts/voice_loop.py:/usr/local/bin/james-voice
        $OPT_DIR/scripts/stt_server.py:/usr/local/bin/james-stt
    "
    local entry
    for entry in $pairs; do
        src="${entry%%:*}"
        dest="${entry##*:}"
        [ -f "$src" ] || continue
        # `cp` + `chmod` em vez de `install -m`: o `install` do busybox nao
        # tem -m.
        cp "$src" "$dest" || warn "nao consegui copiar $src para $dest"
        chmod 0755 "$dest" 2>/dev/null || true
    done

    # A raiz pode estar menor que o disco (imagem de 4 GB gravada num disco de
    # 120 GB) e isso e' invisivel para o operador ate' o disco encher.
    if [ ! -f /usr/local/bin/growroot.sh ]; then
        warn "growroot.sh ausente; a raiz nao vai crescer sozinha no boot"
    fi

    if [ "$BASE" = "alpine" ]; then
        cat > /etc/init.d/james-growroot <<'INIT'
#!/sbin/openrc-run
description="Cresce a raiz para ocupar o disco"
depend() {
    after localmount root
    before james-hub james-admin sshd
}
start() {
    ebegin "Crescendo a raiz para ocupar o disco"
    /usr/local/bin/growroot.sh
    eend 0
}
INIT
        chmod 0755 /etc/init.d/james-growroot
        if have rc-update; then
            rc-update add james-growroot boot >/dev/null 2>&1 \
                || warn "nao consegui habilitar james-growroot no runlevel boot"
        fi
    elif have systemctl; then
        cat > /etc/systemd/system/james-growroot.service <<'UNIT'
[Unit]
Description=James-assistant crescer a raiz para ocupar o disco
DefaultDependencies=no
After=local-fs.target
Before=sysinit.target james-hub.target
ConditionPathExists=/usr/local/bin/growroot.sh

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/bin/growroot.sh
SuccessExitStatus=0
TimeoutStartSec=120

[Install]
WantedBy=sysinit.target
UNIT
        chmod 0644 /etc/systemd/system/james-growroot.service
        systemctl enable james-growroot.service >/dev/null 2>&1 \
            || warn "nao consegui habilitar james-growroot.service"
    fi

    log "growroot instalado (raiz cresce no proximo boot, se houver espaco)"
}

# O painel admin escuta SO' em 127.0.0.1:8090 (de proposito: nao fica exposto
# na rede). O unico caminho para abri-lo de outro computador e' um tunel SSH:
#
#     ssh -L 8090:127.0.0.1:8090 hub@<servidor>
#
# O Alpine instala o sshd com `AllowTcpForwarding no` (endurecimento do
# pacote). Com isso o tunel NAO funciona: a porta local abre, mas as conexoes
# ficam penduradas e o navegador mostra "nao e' possivel acessar este site".
# Como a porta nao e' exposta na rede, o painel fica INACESSIVEL - nao ha'
# alternativa de acesso.
#
# `local` habilita somente -L (cliente escuta, servidor conecta) e continua
# bloqueando -R. Quem abre o tunel ja' tem shell na maquina, entao bloquear
# -L nao protege contra nada e custa a administracao remota inteira.
configure_ssh_forwarding() {
    local conf="/etc/ssh/sshd_config"
    [ -f "$conf" ] || return 0

    grep -qE '^[[:space:]]*AllowTcpForwarding[[:space:]]+no[[:space:]]*$' "$conf" || return 0

    cp "$conf" "$conf.james-bak"
    sed -i 's|^[[:space:]]*AllowTcpForwarding[[:space:]]*no[[:space:]]*$|AllowTcpForwarding local|' "$conf"

    # Validar ANTES de reiniciar: um sshd_config invalido derrubaria o acesso
    # remoto a maquina, que e' exatamente o que estamos tentando preservar.
    #
    # `sshd -t` tambem falha quando ainda nao existem host keys - o caso do
    # chroot durante o build da imagem, onde o sshd nunca foi iniciado. Isso
    # NAO e' erro de configuracao: tratar como falha faria a correcao se
    # reverter sozinha e o bug voltaria em toda imagem nova.
    if have sshd; then
        local sshd_out
        if ! sshd_out=$(sshd -t 2>&1); then
            case "$sshd_out" in
                *"no hostkeys"*|*"host key"*|*"no hostkey"*) : ;;
                *)
                    mv "$conf.james-bak" "$conf"
                    warn "sshd recusou a configuracao ($sshd_out); AllowTcpForwarding mantido como estava"
                    return 0
                    ;;
            esac
        fi
    fi

    log "sshd: AllowTcpForwarding local (necessario para acessar o painel admin)"
    rm -f "$conf.james-bak"

    if have rc-service; then
        rc-service sshd restart >/dev/null 2>&1 || true
    elif have systemctl; then
        systemctl try-restart sshd >/dev/null 2>&1 \
            || systemctl try-restart ssh.service >/dev/null 2>&1 || true
    fi
}

install_services() {
    if [ "$SKIP_SERVICES" -eq 1 ]; then
        log "--skip-services: servicos nao habilitados"
        return 0
    fi

    install_helper_scripts
    configure_ssh_forwarding

    case "$BASE" in
        alpine)
            write_openrc_scripts
            enable_openrc ;;
        *)
            local unit
            for unit in "$OPT_DIR"/systemd/*.service "$OPT_DIR"/systemd/*.target \
                        "$OPT_DIR"/systemd/*.timer "$OPT_DIR"/systemd/*.path; do
                [ -f "$unit" ] || continue
                cp -f "$unit" "/etc/systemd/system/$(basename "$unit")"
                chmod 0644 "/etc/systemd/system/$(basename "$unit")"
            done
            write_affinity_dropins
            enable_systemd ;;
    esac
}

# ---------------------------------------------------------------------------
# verificacao e resumo
# ---------------------------------------------------------------------------
verify_install() {
    local problems=0

    python3 -c "import sys; sys.path.insert(0, '$OPT_DIR'); import hub, hub.api, hub.memory" \
        >/dev/null 2>&1 || { err "imports do Hub falharam (PYTHONPATH=$OPT_DIR)"; problems=1; }

    # Modulos do painel novo. Um import quebrado (ex.: nome errado num import
    # relativo) so' apareceria quando alguem abrisse o painel - e nesse momento
    # o admin.service ja' estaria em loop de restart.
    python3 -c "import sys; sys.path.insert(0, '$OPT_DIR'); import hub.users, hub.components, hub.admin_ui, hub.device_editor, hub.greeting_editor, hub.admin, hub.chat_ui, hub.hubclient, hub.passwords, hub.rawlog" \
        >/dev/null 2>&1 || { err "imports do painel falharam (PYTHONPATH=$OPT_DIR)"; problems=1; }

    # A UI e o instalador precisam do proprio script no lugar certo.
    [ -x /usr/local/bin/james-install-component ] \
        || { warn "james-install-component ausente; o botao Instalar nao vai funcionar"; }

    # users.json guarda hash de senha: 0640 hub:hub, nunca legivel por outros.
    if [ -f "$CONFIG_DIR/users.json" ]; then
        local modo
        modo=$(stat -c '%a %U' "$CONFIG_DIR/users.json" 2>/dev/null || echo "? ?")
        case "$modo" in
            6?0\ hub|640\ hub) : ;;
            *) warn "$CONFIG_DIR/users.json com permissoes inesperadas ($modo); esperado 640 hub" ;;
        esac
    else
        warn "$CONFIG_DIR/users.json ausente; a conta do morador nao foi criada"
    fi

    [ -f "$MEMORIA_DIR/sessions.db" ] || { err "sessions.db ausente em $MEMORIA_DIR"; problems=1; }
    [ -d "$MEMORIA_DIR/raw" ] || { err "/memoria/raw ausente"; problems=1; }
    [ -f "$CONFIG_DIR/devices.json" ] || { err "$CONFIG_DIR/devices.json ausente"; problems=1; }

    # Existir nao basta: o Hub roda como `hub` e precisa LER os configs. Um
    # devices.json root:root 0640 passa em todo teste de existencia e derruba
    # o servico em loop com "Permission denied" - foi exatamente o que
    # aconteceu numa imagem real. Aqui a leitura e' feita COMO o usuario hub.
    if have su; then
        local leitura
        leitura=$(su hub -s /bin/sh -c \
            "for f in '$CONFIG_DIR/devices.json' '$CONFIG_DIR/models.json' '$CONFIG_DIR/admin.json'; do
                 [ -r \"\$f\" ] || { echo \"ilegivel: \$f\"; continue; }; done" 2>&1) || true
        if [ -n "$leitura" ]; then
            err "o usuario hub nao consegue ler config: $leitura"
            problems=1
        fi

        # O teste definitivo: montar o estado do Hub como hub, do mesmo jeito
        # que scripts/run_api.py faz no start.
        if ! su hub -s /bin/sh -c \
            "cd '$OPT_DIR' && PYTHONPATH='$OPT_DIR' python3 -c \"
from hub.auth import DeviceStore
from hub.routing import ModelRegistry
DeviceStore('$CONFIG_DIR/devices.json')
ModelRegistry('$CONFIG_DIR/models.json')
\"" >/dev/null 2>&1; then
            err "o Hub nao consegue carregar dev/config como o usuario hub"
            problems=1
        fi
    else
        warn "su ausente; nao consegui testar a leitura dos configs como hub"
    fi

    if [ "$problems" -ne 0 ]; then
        return 1
    fi
    return 0
}

summary() {
    local api_key="-"
    if [ -f "$CONFIG_DIR/devices.json" ]; then
        api_key="$(python3 -c "
import json
data = json.load(open('$CONFIG_DIR/devices.json'))
devs = data.get('devices') or []
print('%s ... %s' % (devs[0].get('device_id'), devs[0].get('api_key', '')[:8]) if devs else '-')
" 2>/dev/null || echo '-')"
    fi

    echo
    echo "============================================================"
    echo " James-assistant instalado"
    echo "============================================================"
    printf ' versao    : %s\n' "$SCRIPT_VERSION"
    printf ' base      : %s\n' "$BASE"
    printf ' perfil    : %s\n' "$PROFILE"
    printf ' codigo    : %s\n' "$OPT_DIR"
    printf ' config    : %s\n' "$CONFIG_DIR"
    printf ' memoria   : %s\n' "$MEMORIA_DIR"
    printf ' modelos   : %s\n' "$MODELS_DIR"
    printf ' 1o device : %s\n' "$api_key"
    [ -f "$CRED_FILE" ] && printf ' credenciais: %s (0600)\n' "$CRED_FILE"
    echo
    printf ' painel    : http://%s:%s/admin/\n' \
        "$(hostname -i 2>/dev/null | awk '{print $1}' || echo '<ip-da-maquina>')" \
        "$ADMIN_LISTEN_PORT"
    echo " iniciar agora:"
    if [ "$BASE" = "alpine" ]; then
        echo "   rc-service james-hub start"
        echo "   rc-service james-admin start"
        echo " boot automatico: rc-update add james-hub default (ja' feito)"
    else
        echo "   systemctl start james-hub.target"
        echo "   systemctl status hub.service"
    fi
    echo " contas do painel:"
    echo "   admin   -> tudo (modelos, contas, rede)"
    echo "   morador -> aparelhos e saudacoes  (senhas em $CRED_FILE)"
    echo
    echo " antes de esperar resposta do LLM, confira:"
    echo "   - binarios externos: llama-server, kokoro-server, sherpa-onnx-wake"
    echo "     o que faltar, instale pelo painel (aba Voz e componentes)"
    echo "     ou: sudo james-install-component --status"
    echo "   - modelos: um .gguf por entrada de $CONFIG_DIR/models.json"
    printf '   - diagnostico: cd %s && python3 -m hub.main --check-only --profile %s\n' "$OPT_DIR" "$PROFILE"
    echo "============================================================"
}

# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
main() {
    parse_args "$@"
    detect_base

    log "install.sh v$SCRIPT_VERSION | base=$BASE perfil=$PROFILE"
    # O instalador nunca pergunta nada (as chaves de API sao geradas e ficam
    # em $CRED_FILE). A flag existe porque o build de imagens a passa e porque
    # um operador pode querer confirmar no log que rodou sem prompt.
    [ "$NON_INTERACTIVE" -eq 1 ] && log "modo nao-interativo: nenhuma pergunta sera' feita"
    case "$BASE" in
        alpine) log "libc musl: binarios glibc dependem de gcompat" ;;
        *)      log "libc glibc" ;;
    esac

    require_root
    ensure_python
    ensure_user
    ensure_hub_login
    ensure_audio_group

    if [ "$SERVICES_ONLY" -eq 1 ]; then
        # stage_repo garante que $OPT_DIR tem as units que vamos copiar; sem
        # ele um --services-only num checkout antigo copiaria nada.
        stage_repo
        SKIP_SERVICES=0
        install_services
        log "--services-only: unidades aplicadas"
        return "$EXIT_OK"
    fi

    ensure_dirs
    stage_repo
    stage_config
    stage_schemas

    stage_admin_secret
    write_profile_marker

    init_memory

    # DEPOIS do init_memory de proposito. O init_db e' quem cria o
    # /config/devices.json a partir do exemplo quando ele ainda nao existe
    # (num checkout limpo do repo o arquivo real nao vem versionado). Rodando
    # a rotacao ANTES, ela nao encontra o arquivo, avisa e nao faz nada - e a
    # imagem sai com as chaves CHANGE_ME_* publicas do exemplo.
    local rotated
    rotated="$(rotate_api_keys)" || die "$EXIT_FAIL" "falha ao gerar chaves de API"
    log "chaves de API: ${rotated:-rotated=0}"
    # Depois da rotacao (que reescreve o arquivo de credenciais) e antes do
    # admin (que anexa a senha dele).
    ensure_chat_device
    ensure_local_device
    stage_admin_credentials
    # Depois do admin: a conta do morador e' independente, mas cria-la aqui
    # deixa as duas senhas registradas juntas em $CRED_FILE.
    stage_user_account

    # Por ultimo: cobre tudo que root criou (init_db, rotacao, admin.json).
    finalize_config_perms

    write_tmpfiles
    install_services

    verify_install || die "$EXIT_FAIL" "verificacao pos-instalacao falhou"

    summary
    return "$EXIT_OK"
}

main "$@"
