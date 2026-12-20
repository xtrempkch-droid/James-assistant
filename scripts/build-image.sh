#!/usr/bin/env bash
# Constroi uma imagem de instalacao em massa (pendrive) do James-assistant.
#
# Uso:
#   scripts/build-image.sh --base ubuntu --profile gpu-simples \
#       --output out/james-assistant-ubuntu-gpu-simples.img \
#       [--include-model /caminho/model.gguf]
#
# Contrato exigido do install.sh (existe na raiz do repositorio):
#   install.sh --non-interactive --profile <perfil>
#   install.sh --non-interactive --profile <perfil> --base alpine
# O script aborta com mensagem clara se install.sh nao estiver presente: uma
# imagem sem o James-assistant instalado e' pior que nenhuma imagem.
#
# ---------------------------------------------------------------------------
# ESTRATEGIA POR BASE (e por que diferem)
# ---------------------------------------------------------------------------
# ubuntu  -> debootstrap + squashfs + grub-mkrescue. A imagem e' um sistema
#            live ja' instalado (dd e roda), sem instalador. Motivo: o
#            instalador do Ubuntu (subiquity) exige a ISO oficial como base e
#            a integracao com autoinstall e' fragil em CI; um live pronto e'
#            mais simples e resolve o mesmo problema (clonar para N maquinas).
#
# alpine  -> minirootfs + ext4 cru com duas particoes (ESP + raiz). Motivo:
#            Alpine nao tem live-boot/casper, entao squashfs+overlay exigiria
#            um initramfs proprio. Disco cru com extlinux+GRUB e' o caminho
#            que realmente inicia no hardware.
#
# LIMITACAO CRITICA DE LIBC
# Os binarios externos (llama-server, kokoro-server, sherpa-onnx-wake) sao
# glibc. Em Alpine (musl) eles NAO rodam nativamente. Este script instala
# `gcompat` e, como fallback, `sgerrand/alpine-pkg-glibc`; nenhum dos dois e'
# garantia. Recompilar para musl e' o caminho definitivo e esta fora do escopo.
#
# ---------------------------------------------------------------------------
# REQUISITOS DE HOST
# ---------------------------------------------------------------------------
# Roda sem root: usa sudo para as operacoes privilegiadas (debootstrap,
# chroot, mksquashfs sobre arvore de root, losetup). Precisa de ~25 GB livres
# em WORK_DIR para a base ubuntu com modelo embutido.

# -E (errtrace) e' obrigatorio: sem ele o trap ERR NAO e' herdado por
# funcoes, e este script e' inteiro funcoes. Sem -E o trap nunca dispara e
# uma falha sai como mensagem crua do comando, sem linha.
set -euEo pipefail

readonly SCRIPT_VERSION="1.0.0"
SELF_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly SELF_DIR
DEFAULT_WORKSPACE="$(cd -- "$SELF_DIR/.." && pwd -P)"
readonly DEFAULT_WORKSPACE

readonly VALID_BASES="alpine ubuntu"
readonly VALID_PROFILES="cpu-only gpu-simples multi-gpu gpu-fallback experimental-offload"
readonly MIN_FREE_GB=25

readonly UBUNTU_SUITE="noble"
readonly ALPINE_BRANCH="v3.20"
readonly ALPINE_MIRROR="https://dl-cdn.alpinelinux.org/alpine"

# Os pacotes de packages/ sao builds musl (Alpine): no Ubuntu (glibc) eles
# morrem no loader ("libc.musl-x86_64.so.1: cannot open shared object file").
# A imagem Ubuntu troca esses binarios pelos builds oficiais glibc das mesmas
# versoes usadas no pacote musl, baixados no build e guardados no cache.
#   llama.cpp b13539  (mesma build do llama-server musl de packages/llama)
#   sherpa-onnx v2.0.3 (a mesma do pacote de palavra-gatilho)
# O sha256 fixo e' o que garante que o download e' o arquivo auditado: o
# GitHub libera releases novas, os assets dessas tags nao mudam.
readonly LLAMA_GLIBC_TAG="b13539"
readonly LLAMA_GLIBC_ASSET="llama-${LLAMA_GLIBC_TAG}-bin-ubuntu-x64.tar.gz"
readonly LLAMA_GLIBC_URL="https://github.com/ggml-org/llama.cpp/releases/download/${LLAMA_GLIBC_TAG}/${LLAMA_GLIBC_ASSET}"
readonly LLAMA_GLIBC_SHA256="e95e5ddcdd83d053965c035885bb1ff9cc65584c38be1d58e4c8cd6415779fbf"
readonly SHERPA_GLIBC_TAG="v2.0.3"
readonly SHERPA_GLIBC_ASSET="sherpa-onnx-${SHERPA_GLIBC_TAG}-linux-x64-shared.tar.bz2"
readonly SHERPA_GLIBC_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/${SHERPA_GLIBC_TAG}/${SHERPA_GLIBC_ASSET}"
readonly SHERPA_GLIBC_SHA256="615b1bf0140bf09051c15fde6579e48543696352ebd477217d2e69b49d9aec13"

# O pacote Python da voz (scripts/install_component.py usa o mesmo nome).
readonly KOKORO_PY_PACKAGE="kokoro-onnx"
# Reconhecimento de fala (whisper-stt.service / scripts/stt_server.py). Usa o
# mesmo onnxruntime/numpy do kokoro-onnx; sem ele o /v1/ask com audio nao
# transcreve e o loop de voz local nao funciona.
readonly STT_PY_PACKAGE="sherpa-onnx"

BASE=""
PROFILE="gpu-simples"
INCLUDE_MODEL=""
INCLUDE_MODEL_SHA256=""
OUTPUT=""
WORKSPACE="$DEFAULT_WORKSPACE"
WORK_DIR=""
CACHE_DIR=""
IMAGE_SIZE_MB=""
DRY_RUN=0
KEEP_WORK=0

SUDO=""
BUILD_STAMP="${BUILD_STAMP:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}"
declare -a CLEANUP_MOUNTS=()
declare -a CLEANUP_LOOPS=()
WORK_CREATED=0

# ---------------------------------------------------------------------------
# logging e erro
# ---------------------------------------------------------------------------

# Todo diagnostico vai para stderr. stdout e' reservado para o valor que o
# chamador captura (ex.: `loop=$(attach_loop ...)`); log em stdout contaminaria
# a variavel com as linhas de [INFO].
log()  { printf '%s [INFO]  %s\n' "$(date -u +%H:%M:%S)" "$*" >&2; }
warn() { printf '%s [WARN]  %s\n' "$(date -u +%H:%M:%S)" "$*" >&2; }
err()  { printf '%s [ERROR] %s\n' "$(date -u +%H:%M:%S)" "$*" >&2; }
die()  { err "$*"; exit 1; }

# Identificador desta build. Aparece no banner do console E no credentials.txt,
# para o operador confrontar os dois a mao.
#
# Motivo real: "as senhas do credentials.txt nao funcionam". Numa das vezes a
# senha estava certa -- a maquina e' que estava rodando OUTRA imagem, de um
# build anterior, e nao havia como perceber isso sem adivinhar. Agora o numero
# aparece no prompt de login e no arquivo: se nao forem iguais, a imagem
# gravada no pendrive nao e' a que gerou aquele credentials.txt.
#
# O valor e' fixado UMA vez, no escopo principal (atribuicao no topo do
# script). Uma funcao que se auto-cacheasse nao funcionaria: o chamador faz
# `stamp=$(build_stamp)`, e a atribuicao dentro da subshell se perderia -- o
# banner e o arquivo sairiam com segundos diferentes.
build_stamp() {
    printf '%s' "${BUILD_STAMP:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}"
}

# Commit do repositorio, sem depender do binario `git`.
#
# O build roda num container minimo (debootstrap + squashfs-tools + xorriso...)
# que nao traz git, e `git rev-parse` silenciosamente devolvia vazio: o
# /etc/james-build saia com "commit: desconhecido", que e' o campo mais util
# na hora de comparar duas imagens. Ler .git/HEAD e o ref apontado resolve
# sem instalar nada.
#
# $1: raiz do repositorio (default: o diretorio acima deste script). Explicito
# porque o valor de BASH_SOURCE aponta para o harness quando a funcao e'
# testada fora do lugar.
repo_commit() {
    local repo head ref
    repo="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
    [ -r "$repo/.git/HEAD" ] || return 0
    # Só remove CR/LF: o `tr -d ' \t'` comeria o espaco de "ref: refs/heads/x",
    # a expansao ${head#ref: } entao nao casaria e a funcao devolveria vazio.
    head=$(tr -d '\r\n' < "$repo/.git/HEAD" 2>/dev/null)
    case "$head" in
        "ref:"*) ref=$(printf '%s' "${head#ref:}" | sed 's/^[[:space:]]*//')
                 [ -r "$repo/.git/$ref" ] || return 0
                 head=$(tr -d '\r\n' < "$repo/.git/$ref" 2>/dev/null) ;;
    esac
    head=$(printf '%s' "$head" | sed 's/[[:space:]]*$//')
    # 40 hex (ou mais, em repos sha256); 7 primeiros bastam para identificar.
    case "$head" in
        ""|*[!0-9a-f]*) return 0 ;;
    esac
    printf '%s' "$(printf '%s' "$head" | cut -c1-7)"
}

# Falha de build (nao de uso): sai 3, conforme a tabela do cabecalho. Usado
# quando o comando estava correto mas o build nao pode continuar (hash errado,
# download falhou, kernel ausente). O operador investiga de forma diferente de
# um erro de digitacao em --base/--profile.
fail_build() { err "$*"; exit 3; }

usage() {
    cat <<'USAGE'
scripts/build-image.sh --base <alpine|ubuntu> [opcoes]

Obrigatorio:
  --base <nome>          alpine ou ubuntu (default: ubuntu)

Opcoes:
  --profile <nome>       cpu-only | gpu-simples | multi-gpu |
                         gpu-fallback | experimental-offload
                         (default: gpu-simples)
  --include-model <gguf> copia o .gguf para /models/ dentro da imagem
  --include-model-sha256 <hex>
                         confere o sha256 do .gguf antes de embutir
  --output <arquivo>     caminho final da imagem
                         (default: james-assistant-<base>-<profile>.img)
  --workspace <dir>      raiz do repositorio (default: pai deste script)
  --work-dir <dir>       area de trabalho (default: mktemp -d)
  --cache-dir <dir>      cache de pacotes entre execucoes
  --image-size-mb <n>    tamanho do disco cru (so' alpine)
  --dry-run              imprime o que faria, nao executa
  --keep-work            mantem a area de trabalho ao terminar
  -h, --help             esta ajuda

Codigos de saida:
  0 sucesso   1 argumento invalido   2 pre-requisito ausente
  3 falha de build
USAGE
}

BUILD_FAILED=0

on_err() {
    local rc=$1 line=$2 cmd=$3
    err "falhou na linha $line (rc=$rc): $cmd"
    # Marca falha inesperada: o cleanup converte para exit 3 (falha de build),
    # distinguindo de `die` (exit 1) que e' erro de uso.
    BUILD_FAILED=1
}
trap 'on_err $? $LINENO "$BASH_COMMAND"' ERR

# ---------------------------------------------------------------------------
# execucao com consciencia de dry-run
# ---------------------------------------------------------------------------

run() {
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run]'
        printf ' %q' "$@"
        printf '\n'
        return 0
    fi
    "$@"
}

run_sh() {
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] sh -c %q\n' "$1"
        return 0
    fi
    bash -c "$1"
}

# Executa como root, usando sudo quando nao somos root.
as_root() {
    if [ -n "$SUDO" ]; then
        run "$SUDO" "$@"
    else
        run "$@"
    fi
}

# Executa um comando que ESCREVE dentro de um rootfs.
#
# O rootfs e' criado por root (debootstrap, `as_root tar`) e continua
# root-owned. Um `run mkdir -p "$rootfs/dev/pts"` funciona quando o build
# roda como root (container local) e falha no CI com:
#
#   mkdir: cannot create directory '.../rootfs/dev/pts': Permission denied
#
# O runner do GitHub Actions e' usuario comum com sudo, entao toda escrita no
# rootfs precisa passar por aqui.
rootfs_do() {
    if [ -n "$SUDO" ]; then
        run "$SUDO" "$@"
    else
        run "$@"
    fi
}

require_cmd() {
    local c
    for c in "$@"; do
        command -v "$c" >/dev/null 2>&1 || die "comando ausente: $c (instale o pacote correspondente)"
    done
}

# ---------------------------------------------------------------------------
# limpeza
# ---------------------------------------------------------------------------

cleanup() {
    local rc=$?
    local m

    # Desmonta em ordem inversa: o que foi montado por ultimo sai primeiro.
    for (( m=${#CLEANUP_MOUNTS[@]}-1; m>=0; m-- )); do
        local target="${CLEANUP_MOUNTS[m]}"
        if mountpoint -q "$target" 2>/dev/null; then
            if [ -n "$SUDO" ]; then
                sudo umount -lf "$target" 2>/dev/null || true
            else
                umount -lf "$target" 2>/dev/null || true
            fi
        fi
    done
    CLEANUP_MOUNTS=()

    local l
    for l in "${CLEANUP_LOOPS[@]:-}"; do
        [ -n "$l" ] || continue
        if [ -n "$SUDO" ]; then
            sudo losetup -d "$l" 2>/dev/null || true
        else
            losetup -d "$l" 2>/dev/null || true
        fi
    done
    CLEANUP_LOOPS=()

    if [ "$WORK_CREATED" -eq 1 ] && [ -n "$WORK_DIR" ] && [ -d "$WORK_DIR" ]; then
        if [ "$KEEP_WORK" -eq 1 ] || [ "$rc" -ne 0 ]; then
            # Em falha o diretorio fica: e' o que permite investigar o chroot.
            warn "area de trabalho preservada: $WORK_DIR"
        else
            log "removendo $WORK_DIR"
            if [ -n "$SUDO" ]; then
                sudo rm -rf "$WORK_DIR" 2>/dev/null || true
            else
                rm -rf "$WORK_DIR" 2>/dev/null || true
            fi
        fi
    fi

    # Tabela do cabecalho: 1 = uso, 2 = pre-requisito, 3 = falha de build.
    # `die` e `check_tools` saem com o proprio codigo (1/2) e nao passam pelo
    # ERR trap; entao BUILD_FAILED so' e' 1 quando algo inesperado quebrou.
    if [ "$rc" -ne 0 ] && [ "$BUILD_FAILED" -eq 1 ]; then
        err "build abortado; veja a linha acima"
        exit 3
    fi
    exit "$rc"
}
trap cleanup EXIT

mount_rw() {
    as_root mount --bind "$1" "$2"
    CLEANUP_MOUNTS+=("$2")
}

mount_rw_target() {
    as_root mount --bind "$1" "$2"
    as_root mount -o remount,bind,rw "$2" 2>/dev/null || true
    CLEANUP_MOUNTS+=("$2")
}

# ---------------------------------------------------------------------------
# argumentos
# ---------------------------------------------------------------------------

parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --base)
                BASE="${2:-}"; shift 2 ;;
            --base=*)
                BASE="${1#*=}"; shift ;;
            --profile)
                PROFILE="${2:-}"; shift 2 ;;
            --profile=*)
                PROFILE="${1#*=}"; shift ;;
            --include-model)
                INCLUDE_MODEL="${2:-}"; shift 2 ;;
            --include-model=*)
                INCLUDE_MODEL="${1#*=}"; shift ;;
            --include-model-sha256)
                INCLUDE_MODEL_SHA256="${2:-}"; shift 2 ;;
            --include-model-sha256=*)
                INCLUDE_MODEL_SHA256="${1#*=}"; shift ;;
            --output)
                OUTPUT="${2:-}"; shift 2 ;;
            --output=*)
                OUTPUT="${1#*=}"; shift ;;
            --workspace)
                WORKSPACE="${2:-}"; shift 2 ;;
            --workspace=*)
                WORKSPACE="${1#*=}"; shift ;;
            --work-dir)
                WORK_DIR="${2:-}"; shift 2 ;;
            --work-dir=*)
                WORK_DIR="${1#*=}"; shift ;;
            --cache-dir)
                CACHE_DIR="${2:-}"; shift 2 ;;
            --cache-dir=*)
                CACHE_DIR="${1#*=}"; shift ;;
            --image-size-mb)
                IMAGE_SIZE_MB="${2:-}"; shift 2 ;;
            --image-size-mb=*)
                IMAGE_SIZE_MB="${1#*=}"; shift ;;
            --dry-run)
                DRY_RUN=1; shift ;;
            --keep-work)
                KEEP_WORK=1; shift ;;
            -h|--help)
                usage; exit 0 ;;
            *)
                usage >&2
                die "argumento desconhecido: $1" ;;
        esac
    done
}

word_in_list() {
    local needle="$1" list="$2" w
    for w in $list; do
        [ "$w" = "$needle" ] && return 0
    done
    return 1
}

validate_args() {
    [ -n "$BASE" ] || { usage >&2; die "--base e' obrigatorio"; }
    word_in_list "$BASE" "$VALID_BASES" \
        || die "--base invalido: '$BASE' (aceitos: $VALID_BASES)"
    word_in_list "$PROFILE" "$VALID_PROFILES" \
        || die "--profile invalido: '$PROFILE' (aceitos: $VALID_PROFILES)"

    [ -n "$OUTPUT" ] || OUTPUT="james-assistant-${BASE}-${PROFILE}.img"

    if [ -n "$IMAGE_SIZE_MB" ]; then
        case "$IMAGE_SIZE_MB" in
            ''|*[!0-9]*) die "--image-size-mb deve ser inteiro positivo" ;;
        esac
        [ "$IMAGE_SIZE_MB" -ge 2048 ] \
            || die "--image-size-mb minimo e' 2048 (2 GB)"
    fi

    if [ -n "$INCLUDE_MODEL" ] && [ ! -f "$INCLUDE_MODEL" ]; then
        die "--include-model: arquivo nao existe: $INCLUDE_MODEL"
    fi
    if [ -n "$INCLUDE_MODEL_SHA256" ]; then
        [ -n "$INCLUDE_MODEL" ] \
            || die "--include-model-sha256 exige --include-model"
        case "$INCLUDE_MODEL_SHA256" in
            *[!0-9a-f]*) die "--include-model-sha256 deve ser hexadecimal minusculo" ;;
        esac
        [ "${#INCLUDE_MODEL_SHA256}" -eq 64 ] \
            || die "--include-model-sha256 deve ter 64 caracteres"
    fi

    [ -d "$WORKSPACE" ] || die "--workspace nao e' diretorio: $WORKSPACE"

    # WORK_DIR dentro do WORKSPACE faz stage_repo entrar em recursao: o rsync
    # copia o workspace para $WORK_DIR/.../opt/james-assistant, que esta'
    # dentro do proprio workspace, entao a proxima leitura ja' inclui a copia
    # anterior. Na pratica enche o disco (chegou a 102 GB num teste) e o
    # script so' para quando o disco acaba, sem mensagem que explique.
    if [ -n "$WORK_DIR" ]; then
        # readlink -f canonicaliza mesmo quando o diretorio ainda nao existe
        # (so' o pai precisa existir). Nao criar nada aqui: um `mkdir` como
        # usuario comum falharia num caminho root-owned e transformaria esta
        # checagem num erro de permissao enganoso.
        local ws_real wd_real
        ws_real=$(readlink -f "$WORKSPACE" 2>/dev/null || printf '%s' "$WORKSPACE")
        wd_real=$(readlink -f "$WORK_DIR" 2>/dev/null || printf '%s' "$WORK_DIR")
        case "$wd_real/" in
            "$ws_real"/*)
                die "--work-dir ($wd_real) esta' dentro do --workspace ($ws_real); isso faz o rsync copiar a si mesmo em recursao. Use um caminho fora do repositorio (ex.: /tmp/james-build)." ;;
        esac
    fi
}

# ---------------------------------------------------------------------------
# pre-requisitos
# ---------------------------------------------------------------------------

tool_install_hint() {
    case "$1" in
        debootstrap)     echo "debootstrap" ;;
        mksquashfs)      echo "squashfs-tools" ;;
        xorriso)         echo "xorriso" ;;
        grub-mkrescue)   echo "grub-common grub-pc-bin grub-efi-amd64-bin" ;;
        grub-mkimage)    echo "grub-common grub-efi-amd64-bin" ;;
        mcopy)           echo "mtools" ;;
        mkfs.vfat)       echo "dosfstools" ;;
        mmd)             echo "mtools" ;;
        extlinux)        echo "extlinux syslinux-common" ;;
        sgdisk|parted)   echo "gdisk / parted" ;;
        losetup)         echo "util-linux" ;;
        curl)            echo "curl" ;;
        bzip2)           echo "bzip2" ;;
        rsync)           echo "rsync" ;;
        *)               echo "$1" ;;
    esac
}

check_tools() {
    local missing=() c
    local common="mksquashfs xorriso losetup rsync"

    case "$BASE" in
        ubuntu)  local need="$common curl bzip2 debootstrap grub-mkrescue grub-mkimage mkfs.vfat mcopy mmd" ;;
        # parted: tabela de particoes do disco cru. extlinux: boot BIOS.
        alpine)  local need="$common curl grub-mkrescue mkfs.vfat mkfs.ext4 extlinux parted dd" ;;
    esac

    for c in $need; do
        command -v "$c" >/dev/null 2>&1 || missing+=("$c")
    done

    if [ ${#missing[@]} -gt 0 ]; then
        if [ "$DRY_RUN" -eq 1 ]; then
            warn "ferramentas ausentes (ignorado em --dry-run): ${missing[*]}"
            return 0
        fi
        err "ferramentas ausentes para --base $BASE:"
        for c in "${missing[@]}"; do
            err "  $c  ->  $(tool_install_hint "$c")"
        done
        exit 2
    fi
}

check_install_sh() {
    local path="$WORKSPACE/install.sh"

    if [ ! -f "$path" ]; then
        if [ "$DRY_RUN" -eq 1 ]; then
            warn "install.sh ausente em $WORKSPACE (ignorado em --dry-run)"
            return 0
        fi
        err "install.sh nao encontrado em $WORKSPACE"
        err ""
        err "A imagem precisa do James-assistant instalado. Sem install.sh"
        err "o build produziria um sistema vazio, que e' pior que nao ter"
        err "imagem. Contrato esperado:"
        err "  install.sh --non-interactive --profile <perfil>"
        err "  install.sh --non-interactive --profile <perfil> --base alpine"
        exit 2
    fi

    [ -x "$path" ] || warn "install.sh existe mas nao e' executavel; sera chamado via bash"
}

check_disk() {
    local probe="$WORK_DIR"
    mkdir -p "$probe" 2>/dev/null || probe="$WORKSPACE"
    local avail_gb
    avail_gb=$(df -BG --output=avail "$probe" 2>/dev/null | tail -1 | tr -dc '0-9')
    [ -n "$avail_gb" ] || return 0

    if [ "$avail_gb" -lt "$MIN_FREE_GB" ]; then
        warn "espaco livre em $probe: ${avail_gb} GB (recomendado: ${MIN_FREE_GB} GB)"
    else
        log "espaco livre: ${avail_gb} GB"
    fi
}

preflight() {
    SUDO=""
    if [ "$(id -u)" -ne 0 ]; then
        command -v sudo >/dev/null 2>&1 \
            || die "precisa de root ou sudo para debootstrap/chroot/losetup"
        SUDO="sudo"
    fi

    log "build-image.sh v$SCRIPT_VERSION | base=$BASE perfil=$PROFILE"
    [ -n "$INCLUDE_MODEL" ] && log "modelo embutido: $INCLUDE_MODEL"

    check_tools
    check_install_sh

    if [ -z "$WORK_DIR" ]; then
        WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/james-image.XXXXXX")"
        WORK_CREATED=1
    else
        # Fallback com sudo quando o caminho existe mas e' root-owned (ex.:
        # /var/tmp/james). O chown devolve o diretorio ao usuario que chamou o
        # script, senao os passos seguintes (rsync sem sudo no stage_repo de
        # ubuntu) falhariam por permissao.
        if ! mkdir -p "$WORK_DIR" 2>/dev/null; then
            as_root mkdir -p "$WORK_DIR"
            as_root chown "$(id -u):$(id -g)" "$WORK_DIR" 2>/dev/null || true
        fi
    fi
    [ -n "$CACHE_DIR" ] && mkdir -p "$CACHE_DIR" 2>/dev/null \
        || { as_root mkdir -p "$CACHE_DIR" 2>/dev/null || true; }

    check_disk
}

# ---------------------------------------------------------------------------
# utilitarios de imagem
# ---------------------------------------------------------------------------

# Devolve um arquivo de saida ao usuario que chamou o build.
#
# Tudo que sai do build e' escrito com `as_root` (o $outdir pode ter sido
# criado por root). Sem isto, `credentials.txt` fica root:root 0600 e o
# operador -- que e' justamente quem precisa ler a senha -- recebe
# "Permission denied". Nao adianta gerar a senha e trancar o arquivo.
own_output() {
    local path="$1" parent owner_uid owner_gid

    if [ -n "${SUDO_UID:-}" ]; then
        as_root chown "$SUDO_UID:${SUDO_GID:-$SUDO_UID}" "$path" 2>/dev/null || true
        return 0
    fi

    # Sem sudo (CI, container rodando como root) nao existe SUDO_UID para
    # consultar. Acontece que o container normalmente monta o HOME do operador:
    # $outdir e' root-owned porque o proprio build o criou, mas o diretorio que
    # o CONTEM pertence a quem mandou construir. E' esse dono que precisa abrir
    # o credentials.txt.
    [ "$(id -u)" -eq 0 ] || return 0
    parent=$(dirname "$path")
    # Sobe ate' achar um diretorio que nao seja do root: $outdir e' criado pelo
    # build, entao o dono do operador esta' alguns niveis acima.
    local depth=0
    while [ "$depth" -lt 5 ]; do
        owner_uid=$(stat -c %u "$parent" 2>/dev/null) || return 0
        [ "$owner_uid" -eq 0 ] || break
        parent=$(dirname "$parent")
        [ "$parent" = "/" ] && return 0
        depth=$((depth + 1))
    done
    owner_uid=$(stat -c %u "$parent" 2>/dev/null) || return 0
    owner_gid=$(stat -c %g "$parent" 2>/dev/null) || return 0
    [ "$owner_uid" -ne 0 ] || return 0
    as_root chown "$owner_uid:$owner_gid" "$path" 2>/dev/null || true
}

random_password() {
    # 16 chars de [A-Za-z0-9]: base64 sem os caracteres que quebram shell.
    #
    # `0`, `O` e `o` tem o mesmo desenho numa fonte de console 8x16, assim como
    # `1`, `l` e `I`. A imagem anterior saiu com `q7uaKlwxON1jftgZ`, que tem
    # `1` (um) e `l` (ele) na mesma senha -- e o operador digitando no console
    # de uma maquina sem monitor decente nao tem como distinguir. O sintoma que
    # isso produz e' exatamente "a senha do credentials.txt nao funciona".
    #
    # Tirando os 7 ambiguos sobram 55 simbolos; 16 deles dao ~92 bits, muito
    # acima do que essa senha precisa.
    local pw
    pw=$(head -c 96 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | tr -d '0Oo1lIi' \
        | head -c 16)
    if [ ${#pw} -ne 16 ]; then
        # Sem ambiguos tambem: o fallback antigo gerava `hub` + epoch, que e'
        # adivinhavel e podia ficar curto.
        pw=""
        while [ ${#pw} -lt 16 ]; do
            pw="$pw$(head -c 8 /dev/urandom | od -An -tx1 | tr -dc 'a-f2-9')"
        done
        pw=$(printf '%s' "$pw" | head -c 16)
    fi
    printf '%s' "$pw"
}

# Copia o repositorio para dentro do rootfs, sem lixo de build.
stage_repo() {
    local dest="$1"
    log "copiando repositorio para $dest"
    # rootfs_do e nao run: em build_alpine/ubuntu o destino fica dentro de um
    # rootfs criado por root, e um mkdir como usuario comum falha com
    # "Permission denied" (o caso do runner do CI).
    rootfs_do mkdir -p "$dest"
    rootfs_do rsync -a --delete \
        --exclude '.git' \
        --exclude 'build' \
        --exclude 'out' \
        --exclude '__pycache__' \
        --exclude 'managed_components' \
        --exclude 'sdkconfig' \
        --exclude '*.pyc' \
        --exclude '/models' \
        "$WORKSPACE/" "$dest/"
}

stage_model() {
    local chroot_root="$1"
    [ -n "$INCLUDE_MODEL" ] || return 0
    local name
    name=$(basename "$INCLUDE_MODEL")

    # Verificar o hash DEPOIS do download e' o unico ponto em que da' para
    # garantir que o .gguf e' o que o manifesto declara. Um arquivo truncado
    # por queda de conexao so' apareceria como erro do llama-server no boot,
    # ja' na maquina do usuario final.
    if [ -n "$INCLUDE_MODEL_SHA256" ] && [ "$DRY_RUN" -eq 0 ]; then
        local actual
        actual=$(sha256sum "$INCLUDE_MODEL" | cut -d' ' -f1)
        [ "$actual" = "$INCLUDE_MODEL_SHA256" ] \
            || fail_build "sha256 do modelo nao confere: esperado $INCLUDE_MODEL_SHA256, obtido $actual"
        log "sha256 do modelo ok"
    fi

    log "embutindo modelo $name em /models/"
    rootfs_do mkdir -p "$chroot_root/models"
    rootfs_do cp "$INCLUDE_MODEL" "$chroot_root/models/$name"
    rootfs_do chmod 0644 "$chroot_root/models/$name"
}

# Baixa um asset de release para o cache e confere o sha256 antes de aceitar.
# $1 url  $2 sha256 esperado  $3 caminho de destino
fetch_glibc_asset() {
    local url="$1" want="$2" dest="$3" have=""
    if [ -f "$dest" ]; then
        have=$(sha256sum "$dest" | cut -d' ' -f1)
    fi
    if [ "$have" = "$want" ]; then
        log "cache glibc: $(basename "$dest") (sha256 ok)"
        return 0
    fi
    log "baixando $(basename "$dest")"
    run curl -fsSL --retry 3 -o "$dest.part" "$url" \
        || fail_build "nao consegui baixar $url (rede ou certificados CA?)"
    have=$(sha256sum "$dest.part" | cut -d' ' -f1)
    if [ "$have" != "$want" ]; then
        run rm -f "$dest.part"
        fail_build "sha256 de $(basename "$dest") nao confere: esperado $want, obtido $have"
    fi
    run mv "$dest.part" "$dest"
}

# Troca os binarios musl de packages/ pelos builds glibc oficiais (Ubuntu).
#
# packages/llama, packages/wakeword e packages/audio foram compilados/empacotados
# para musl (Alpine). Numa imagem Ubuntu eles falham no loader: o llama-server
# nem executa ("No such file or directory" no /lib/ld-musl), a libonnxruntime.so
# musl nao abre ("libc.musl-x86_64.so.1: cannot open shared object file") e o
# arecord musl nao carrega. Os modelos em packages/wakeword/model/ sao os
# mesmos -- so' o binario e as .so mudam; o audio vem do alsa-utils (glibc) e
# packages/audio e' removido da imagem.
stage_glibc_packages() {
    local chroot_root="$1"
    local packages="$chroot_root/opt/james-assistant/packages"
    if [ ! -d "$packages/llama" ] || [ ! -d "$packages/wakeword" ]; then
        warn "packages/ausente no rootfs; binarios glibc nao trocados"
        return 0
    fi

    local cache="${CACHE_DIR:-$WORK_DIR/cache}/glibc"
    local unpack="$WORK_DIR/glibc"
    if [ "$DRY_RUN" -eq 0 ]; then
        run mkdir -p "$cache" "$unpack"
        fetch_glibc_asset "$LLAMA_GLIBC_URL" "$LLAMA_GLIBC_SHA256" \
            "$cache/$LLAMA_GLIBC_ASSET"
        fetch_glibc_asset "$SHERPA_GLIBC_URL" "$SHERPA_GLIBC_SHA256" \
            "$cache/$SHERPA_GLIBC_ASSET"
        run rm -rf "$unpack/llama" "$unpack/sherpa"
        run mkdir -p "$unpack/llama" "$unpack/sherpa"
        run tar -xzf "$cache/$LLAMA_GLIBC_ASSET" -C "$unpack/llama"
        run tar -xjf "$cache/$SHERPA_GLIBC_ASSET" -C "$unpack/sherpa"
    else
        log "[dry-run] trocaria packages/llama e packages/wakeword pelos builds glibc"
        return 0
    fi

    local llama_src="$unpack/llama/llama-${LLAMA_GLIBC_TAG}"
    local sherpa_src="$unpack/sherpa/sherpa-onnx-${SHERPA_GLIBC_TAG}-linux-x64-shared"
    [ -x "$llama_src/llama-server" ] || fail_build "llama-server ausente em $llama_src"
    [ -x "$sherpa_src/bin/sherpa-onnx-keyword-spotter" ] \
        || fail_build "sherpa-onnx-keyword-spotter ausente em $sherpa_src"

    log "trocando packages/llama pelo llama.cpp glibc ($LLAMA_GLIBC_TAG)"
    rootfs_do rm -rf "$packages/llama"
    rootfs_do mkdir -p "$packages/llama"
    # So' o servidor e as bibliotecas que ele carrega. Os backends de CPU
    # (libggml-cpu-*.so) vao todos: o ggml escolhe o melhor para o processador
    # na hora de subir, e um build so' com a variante x64 perde AVX2.
    rootfs_do cp -a "$llama_src/llama-server" "$llama_src/LICENSE" \
        "$llama_src/libllama-server-impl.so" "$packages/llama/"
    local pattern path
    for pattern in "libllama.so*" "libllama-common.so*" "libmtmd.so*" \
                   "libggml.so*" "libggml-base.so*" "libggml-cpu-*.so"; do
        for path in "$llama_src"/$pattern; do
            [ -e "$path" ] || continue
            rootfs_do cp -a "$path" "$packages/llama/"
        done
    done

    log "trocando packages/wakeword pelo sherpa-onnx glibc ($SHERPA_GLIBC_TAG)"
    rootfs_do rm -f "$packages/wakeword/sherpa-onnx-keyword-spotter"
    rootfs_do cp -a "$sherpa_src/bin/sherpa-onnx-keyword-spotter" \
        "$packages/wakeword/"
    # As .so musl tem o mesmo nome das glibc: remover antes evita ficar com
    # duas versoes misturadas e o loader pegar a errada.
    rootfs_do rm -f "$packages/wakeword/libonnxruntime.so" \
        "$packages/wakeword/libsherpa-onnx-c-api.so" \
        "$packages/wakeword/libsherpa-onnx-cxx-api.so"
    rootfs_do cp -a "$sherpa_src/lib/libonnxruntime.so" \
        "$sherpa_src/lib/libsherpa-onnx-c-api.so" \
        "$sherpa_src/lib/libsherpa-onnx-cxx-api.so" "$packages/wakeword/"

    # packages/audio tambem e' musl (Alpine). No Ubuntu o arecord/alsa vem do
    # alsa-utils instalado no build; manter o pacote musl so' levaria o
    # instalador a copiar um binario que nao executa ("not found" no exec).
    rootfs_do rm -rf "$packages/audio"
    log "removido packages/audio musl (Ubuntu usa o alsa-utils do sistema)"
}

write_credentials() {
    local outdir="$1" password="$2" rootfs="${3:-}"
    local file="$outdir/credentials.txt"
    run mkdir -p "$outdir" 2>/dev/null \
        || { as_root mkdir -p "$outdir"; as_root chown "$(id -u):$(id -g)" "$outdir" 2>/dev/null || true; }
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] escreveria %s\n' "$file"
        return 0
    fi
    # Arquivo em temp e copia com as_root: $outdir pode ser root-owned (ex.:
    # um diretorio montado de outro container) e um `cat >` direto falharia
    # DEPOIS da imagem pronta, deixando o operador sem a senha do usuario hub.
    local credtmp
    credtmp=$(mktemp)
    # Texto especifico por base: no Alpine nao existe systemctl, e mandar o
    # operador rodar `systemctl status` numa maquina sem systemd e' o tipo de
    # erro que faz alguem concluir que a instalacao falhou.
    local como_ver como_logar
    if [ "$BASE" = "alpine" ]; then
        como_ver="rc-service james-hub status   /   rc-status default"
    else
        como_ver="systemctl status james-hub.target   /   systemctl status hub.service"
    fi

    como_logar="A maquina inicia sozinha, sem menu. No console aparece \"login:\":
digite o usuario e a senha abaixo. Por SSH, use o mesmo par."

    # Contas do painel. O install.sh grava as senhas em /root/james-credentials.txt
    # DENTRO da imagem; sem reproduzi-las aqui o operador recebe so' a senha do
    # `hub` e conclui que ela tambem serve no painel -- que recusa, porque `hub`
    # e' a conta do sistema. Foi o relato real: "o painel nao entra".
    local painel_info=""
    local cred_interno=""
    [ -n "$rootfs" ] && cred_interno="$rootfs/root/james-credentials.txt"
    if [ -n "$cred_interno" ] && [ -f "$cred_interno" ]; then
        painel_info=$(sed -n 's/^admin[[:space:]]\+usuario \([^ ]*\) \/ senha \(.*\)$/admin|\1|\2/p' "$cred_interno" | head -1)
    fi
    local quem_admin quem_senha_admin
    if [ -n "$painel_info" ]; then
        quem_admin=$(printf '%s' "$painel_info" | cut -d'|' -f2)
        quem_senha_admin=$(printf '%s' "$painel_info" | cut -d'|' -f3)
    else
        quem_admin="admin"
        quem_senha_admin="(veja /root/james-credentials.txt dentro da maquina)"
    fi

    cat > "$credtmp" <<EOF
James-assistant - credenciais da imagem
Build: $(build_stamp)   (o mesmo numero que aparece no login do console)
Base: $BASE   Perfil: $PROFILE

Usuario: hub
Senha:   $password

$como_logar

A senha diferencia maiuscula de minuscula. Se o seu teclado ou a fonte do
console confundir letras parecidas, digite num editor e cole.

--- PAINEL WEB (http://<ip-da-maquina>:8090/admin/) ---------------------------

Atencao: a conta do painel NAO e' a conta hub. Sao duas coisas diferentes:

    hub      -> sistema (console e SSH). NAO entra no painel.
    admin    -> painel. Ve e muda tudo.
    morador  -> painel. So' aparelhos e saudacoes.

Conta:  $quem_admin
Senha:  $quem_senha_admin

A senha do morador, se existir, esta' no mesmo lugar em /root/james-credentials.txt
dentro da maquina.

Se o painel disser que a senha nao confere: sao 5 tentativas por minuto antes
de um bloqueio de 60 segundos, e durante o bloqueio ele recusa ate' a senha
certa. Espere um minuto. Se realmente esqueceu:

    sudo james-reset-admin-password

Nao precisa reiniciar nada: o painel rele o admin.json e aceita a senha nova
no proximo login.

Chat por texto no navegador: http://<ip>:8090/admin/chat (mesma conta do painel).

Nao sabe o IP da maquina? Ele aparece no proprio prompt de login do console
(imagem Ubuntu). Tambem da' para achar pela lista de clientes DHCP do roteador
ou com:  nmap -p22 --open 192.168.0.0/24

Depois de entrar, para virar root:
    sudo -i

Troque a senha no primeiro boot:
    passwd hub

Login de root por senha esta desabilitado de proposito.

Ver se o Hub subiu:
    $como_ver
    curl -s http://127.0.0.1:8080/v1/health
EOF
    as_root cp "$credtmp" "$file"
    as_root chmod 0600 "$file"
    own_output "$file"
    rm -f "$credtmp"
    log "credenciais em $file"
}

# Executa um comando dentro de um rootfs, com os pseudo-filesystems montados.
chroot_exec() {
    local rootfs="$1"; shift
    # Marca onde comecam os mounts deste chroot: o desmonte no fim remove so'
    # estes. Sem isso, um chroot_exec chamado por build_alpine desmontaria a
    # particao raiz que o chamador montou.
    local first_mount=${#CLEANUP_MOUNTS[@]}

    rootfs_do mkdir -p "$rootfs/dev" "$rootfs/dev/pts" "$rootfs/proc" "$rootfs/sys"
    mount_rw /dev  "$rootfs/dev"
    mount_rw /dev/pts "$rootfs/dev/pts" 2>/dev/null || true
    mount_rw_target /proc "$rootfs/proc"
    mount_rw_target /sys  "$rootfs/sys"

    # /etc/resolv.conf precisa existir para o apk/apt de dentro do chroot
    # (o arquivo e' substituido por bind mount, nao copiado).
    if [ -f /etc/resolv.conf ] && [ ! -f "$rootfs/etc/resolv.conf" ]; then
        rootfs_do mkdir -p "$rootfs/etc"
        as_root cp /etc/resolv.conf "$rootfs/etc/resolv.conf"
    fi

    local cmd="$*"

    # O minirootfs do Alpine NAO traz bash: ele e' instalado pelo proprio
    # `apk add`. Por isso o shell do chroot e' escolhido por presenca, nao
    # fixo. Os comandos passados aqui sao POSIX, entao sh (busybox) serve.
    local shell="/bin/sh"
    if [ -x "$rootfs/bin/bash" ]; then
        shell="/bin/bash"
    fi

    log "chroot [$rootfs] ($shell): $cmd"
    local rc=0
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] chroot %s %s -c %q\n' "$rootfs" "$shell" "$cmd"
    else
        if [ -n "$SUDO" ]; then
            sudo chroot "$rootfs" /usr/bin/env -i \
                PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
                HOME=/root TERM=dumb DEBIAN_FRONTEND=noninteractive \
                "$shell" -c "$cmd" || rc=$?
        else
            chroot "$rootfs" /usr/bin/env -i \
                PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
                HOME=/root TERM=dumb DEBIAN_FRONTEND=noninteractive \
                "$shell" -c "$cmd" || rc=$?
        fi
    fi

    # Desmonta em ordem inversa, descendo ate' first_mount.
    local m target
    for (( m=${#CLEANUP_MOUNTS[@]}-1; m>=first_mount; m-- )); do
        target="${CLEANUP_MOUNTS[m]}"
        if mountpoint -q "$target" 2>/dev/null; then
            if [ -n "$SUDO" ]; then sudo umount -lf "$target" 2>/dev/null || true
            else umount -lf "$target" 2>/dev/null || true; fi
        fi
        unset 'CLEANUP_MOUNTS[m]'
    done
    # Devolve o status do comando de dentro: quem chama em `if`/`||` desliga o
    # errexit para a funcao inteira, e sem isto a falha virava sucesso.
    return "$rc"
}

# Roda o install.sh do James-assistant dentro do rootfs, a partir da copia
# em /opt/james-assistant (offline: nada e' baixado durante a instalacao).
run_install_in_chroot() {
    local rootfs="$1"
    local extra=""
    [ "$BASE" = "alpine" ] && extra=" --base alpine"

    chroot_exec "$rootfs" \
        "cd /opt/james-assistant && bash ./install.sh --non-interactive --profile ${PROFILE}${extra}"
}

# Anexa um arquivo a um loop device e garante que os nos de particao existam.
#
# `losetup --partscan` depende de udev para criar /dev/loopNpM. Em container
# sem udev (CI, chroot, imagem minima) o kernel registra as particoes em
# /sys/class/block/ mas nenhum no' aparece, e o mount falha com "No such file
# or directory". Aqui o scan e' feito com partx e, se o no' nao surgir em
# alguns segundos, ele e' criado com mknod a partir do major:minor do /sys.
#
# Devolve o caminho do loop device em stdout.
attach_loop() {
    local image="$1" parts="$2"
    local loop

    loop=$(as_root losetup --find --show "$image") || true
    # Checagem explicita: um `set -e` nao aborta de forma confiavel quando a
    # falha acontece dentro de `var=$(funcao)` (o subshell da substituicao tem
    # tratamento proprio). Sem isto, o script seguia com $loop vazio e so'
    # falhava adiante, com mensagem enganosa sobre particao inexistente.
    if [ -z "$loop" ] || [ ! -b "$loop" ]; then
        die "nao consegui anexar $image a um loop device: sem loop livre. Libere com 'losetup -d <dev>' (veja 'losetup -a')."
    fi
    # NAO registrar em CLEANUP_LOOPS aqui: esta funcao e' chamada dentro de
    # `loop=$(attach_loop ...)`, ou seja, num subshell, e o array do pai nao
    # seria alterado. Quem chama registra (ver build_alpine).

    # partx faz o kernel reler a tabela. Sem udev ele nao emite nada e pode
    # retornar != 0; por isso o `|| true`.
    as_root partx -a "$loop" >/dev/null 2>&1 || true

    local dev sysdev want_maj want_min have_i i
    for (( i=1; i<=parts; i++ )); do
        dev="${loop}p${i}"
        sysdev="/sys/class/block/$(basename "$dev")/dev"

        # Espera ate' 5 s pelo registro no /sys (o udev costuma levar < 1 s).
        for _ in 1 2 3 4 5 6 7 8 9 10; do
            [ -e "$sysdev" ] && break
            sleep 0.5
        done
        [ -e "$sysdev" ] || die "particao $i do loop $loop nao apareceu no /sys"

        local majmin
        majmin=$(cat "$sysdev")
        want_maj=${majmin%:*}
        want_min=${majmin#*:}

        # Um no' que JA' existe pode ser obsoleto: em kernel compartilhado
        # (container privilegiado, runner reutilizado) o loop anterior deixou
        # /dev/loopNpM apontando para major:minor de outro dispositivo, e o
        # mount pega o disco errado. Compara com o /sys e recria se divergir.
        if [ -b "$dev" ]; then
            have_i=$(printf '%d:%d' "0x$(stat -c %t "$dev")" "0x$(stat -c %T "$dev")")
            if [ "$have_i" = "$want_maj:$want_min" ]; then
                continue
            fi
            warn "no' obsoleto em $dev ($have_i, esperado $want_maj:$want_min); recriando"
            as_root rm -f "$dev"
        fi

        as_root mknod "$dev" b "$want_maj" "$want_min"
        log "no' de particao criado: $dev ($want_maj:$want_min)"
    done

    printf '%s' "$loop"
}

# Despeja o estado dos dispositivos da imagem. Chamado quando a copia do
# rootfs falha: "No space left on device" nao diz em qual particao, e num
# disco com ESP + raiz a diferenca importa.
diagnose_image_disks() {
    local loop="$1" esp="$2" root="$3"
    {
        echo "--- diagnostico da imagem ---"
        echo "loop: $loop"
        mount | grep -F "$loop" || echo "  (nenhum mount de $loop)"
        df -h "$esp" "$root" 2>/dev/null | sed 's/^/  /'
        local p
        for p in "${loop}p1" "${loop}p2"; do
            [ -e "$p" ] || continue
            printf '  %s: %s bytes, node=%s\n' "$p" \
                "$(blockdev --getsize64 "$p" 2>/dev/null || echo '?')" \
                "$(stat -c '%t:%T (hex)' "$p" 2>/dev/null || echo '?')"
            printf '    /sys: %s\n' "$(cat "/sys/class/block/$(basename "$p")/dev" 2>/dev/null || echo ausente)"
        done
        echo "-----------------------------"
    } >&2
}

install_growroot_openrc() {
    local rootfs="$1"
    local script="$WORKSPACE/scripts/growroot.sh"

    if [ ! -f "$script" ]; then
        warn "scripts/growroot.sh ausente; a raiz nao vai crescer sozinha"
        return 0
    fi

    rootfs_do mkdir -p "$rootfs/usr/local/bin"
    rootfs_do cp "$script" "$rootfs/usr/local/bin/growroot.sh"
    rootfs_do chmod 0755 "$rootfs/usr/local/bin/growroot.sh"

    local init_tmp
    init_tmp=$(mktemp)
    cat > "$init_tmp" <<'INIT'
#!/sbin/openrc-run
# Gerado por scripts/build-image.sh.
#
# Cresce a particao raiz e o filesystem para ocupar o disco inteiro, uma vez
# por boot. E' idempotente: se nao houver espaco sobrando, sai em silencio.
#
# Roda em `boot` (nao em sysinit) porque resize2fs precisa da raiz em rw.
# `after localmount` garante que o / esta' montado como o fstab pediu.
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
    rootfs_do cp "$init_tmp" "$rootfs/etc/init.d/james-growroot"
    rootfs_do chmod 0755 "$rootfs/etc/init.d/james-growroot"
    rm -f "$init_tmp"

    chroot_exec "$rootfs" "rc-update add james-growroot boot" 2>/dev/null \
        || warn "nao consegui habilitar james-growroot no runlevel boot"

    log "growroot instalado (init do openrc, runlevel boot)"
}

# Define a senha do usuario hub e libera acesso administrativo na imagem.
#
# Sem isto o credentials.txt gerado ao lado da imagem MENTE: ele anuncia
# "Usuario: hub / Senha: X", mas install.sh cria o hub com shell nologin e
# sem senha. O operador que recebe o pendrive liga a maquina, ve `login:`,
# tenta a senha do papel e nao consegue entrar -- sem nenhuma pista do
# motivo. Numa imagem de instalacao em massa isso e' bloqueador: ninguem
# consegue administrar a maquina.
#
# O que faz, dentro do chroot:
#   - atribui a senha gerada ao usuario hub (chpasswd, que faz o hash)
#   - troca o shell nologin por um shell real
#   - habilita sudo NOPASSWD para hub (o usuario de servico roda os servicos;
#     o operador usa `sudo -i` para virar root)
#   - bloqueia login de root por senha (acesso so' via hub)
set_image_accounts() {
    local rootfs="$1" password="$2"

    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] definiria senha do usuario hub e sudo em %s\n' "$rootfs"
        return 0
    fi

    # chpasswd existe nos dois (busybox no Alpine, pacote passwd no Ubuntu) e
    # faz o hash conforme o /etc/shadow local. `-e` NAO e' usado: a senha vai
    # em claro pelo stdin, nunca por argumento de linha de comando.
    chroot_exec "$rootfs" "printf 'hub:%s\\n' '$password' | chpasswd" \
        || warn "nao consegui definir a senha do usuario hub"

    # A senha FINAL do hub tem que estar no arquivo que o operador le' dentro
    # da maquina. O install.sh roda antes desta funcao e, desde que passou a
    # garantir o login do hub, grava a senha que ele mesmo gerou -- que esta'
    # prestes a ser substituida aqui. Sem esta atualizacao o arquivo diria uma
    # senha e o sistema teria outra, que e' exatamente o defeito que motivou
    # todo o trabalho de identificacao da imagem.
    local cred="$rootfs/root/james-credentials.txt"
    if [ -d "$rootfs/root" ]; then
        if [ -f "$cred" ] && grep -q '^hub[[:space:]]' "$cred" 2>/dev/null; then
            chroot_exec "$rootfs" \
                "sed -i '/^hub[[:space:]]/s|senha .*|senha $password|' /root/james-credentials.txt" \
                2>/dev/null || warn "nao consegui atualizar a senha do hub em /root/james-credentials.txt"
        else
            chroot_exec "$rootfs" \
                "printf 'hub          usuario hub / senha %s\\n' '$password' >> /root/james-credentials.txt && chmod 0600 /root/james-credentials.txt" \
                2>/dev/null || warn "nao consegui registrar a senha do hub em /root/james-credentials.txt"
        fi
    fi

    # nologin impede login interativo mesmo com senha correta.
    #
    # O sed usa ENDERECO (/^hub:/) em vez de um padrao com 6 grupos de
    # captura: o busybox sed do Alpine aceita a forma longa e retorna 0 SEM
    # alterar nada, ou seja, a falha e' silenciosa. Com endereco + `s|:[^:]*$|`
    # so' o ultimo campo da linha do hub e' reescrito, e o uid/gid/home ficam
    # intactos.
    local shell="/bin/sh"
    [ -x "$rootfs/bin/bash" ] && shell="/bin/bash"

    # Apenas /etc/passwd: o ultimo campo de /etc/shadow e' reservado, e
    # reescreve-lo pode confundir chage/passwd.
    chroot_exec "$rootfs" "sed -i '/^hub:/s|:[^:]*\$|:${shell}|' /etc/passwd" 2>/dev/null || true

    # Verificacao explicita: sem ela, um sed que nao casa deixa o hub com
    # nologin e o operador descobre isso so' no console, sem conseguir entrar.
    if ! chroot_exec "$rootfs" "grep -q '^hub:.*:${shell}\$' /etc/passwd"; then
        warn "shell do usuario hub NAO foi alterado; login interativo vai falhar"
    fi

    chroot_exec "$rootfs" "printf 'hub ALL=(ALL) NOPASSWD:ALL\\n' > /etc/sudoers.d/90-hub && chmod 0440 /etc/sudoers.d/90-hub" \
        || warn "nao consegui criar /etc/sudoers.d/90-hub"

    chroot_exec "$rootfs" "passwd -l root" 2>/dev/null \
        || warn "nao consegui bloquear a senha de root"

    log "conta hub configurada (senha + shell + sudo)"
}


# Banner de login com o endereco da maquina.
#
# Sem isto, uma maquina headless recem-ligada mostra `login:` na tela e o
# operador nao tem como saber o IP para o SSH -- foi o relato real: "as senhas
# do credentials.txt nao funcionam (ssh 192.168.0.3)" quando a maquina tinha
# pego outro endereco por DHCP. A senha estava certa; o alvo e' que nao.
#
# `\4` e' escape do agetty (util-linux): ele resolve o IPv4 da interface no
# momento em que IMPRIME o prompt, entao o banner nunca fica velho, mesmo com
# o DHCP renovando o lease. O getty do busybox (Alpine) NAO expande escape --
# imprimiria `\4` literal, pior que nao ter banner. Por isso o texto muda
# conforme a base.
write_login_banner() {
    local rootfs="$1"

    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] escreveria /etc/issue com o IP do login em %s\n' "$rootfs"
        return 0
    fi

    local tmpissue
    tmpissue=$(mktemp)
    local stamp
    stamp=$(build_stamp)
    if [ "$BASE" = "alpine" ]; then
        # busybox getty: sem escapes. Diz onde olhar em vez de fingir um IP.
        cat > "$tmpissue" <<ISSUE
James-assistant   |   build $stamp

Se nao souber o IP desta maquina, veja a lista de clientes DHCP do roteador
ou rode, de outro computador da mesma rede:
    nmap -p22 --open 192.168.0.0/24

ISSUE
    else
        # Heredoc SEM aspas para expandir $stamp; por isso o IP vai escapado
        # como \\4 (o agetty expande para o endereco) e as crases com \`.
        cat > "$tmpissue" <<ISSUE
James-assistant   |   IP: \\4   |   build $stamp

Acesso pelo console: usuario \`hub\` e a senha do credentials.txt DESTA build
(numero acima igual ao do "Build:" no arquivo).
Se a senha nao entrar, o pendrive tem outra imagem: confira este numero.
Acesso por SSH, da sua rede:  ssh hub@\\4

ISSUE
    fi
    rootfs_do cp "$tmpissue" "$rootfs/etc/issue"
    rootfs_do chmod 0644 "$rootfs/etc/issue"
    rm -f "$tmpissue"

    # Identificacao consultavel sem console e sem adivinhacao. `cat
    # /etc/james-build` responde "que imagem e' esta?" -- inclusive por SSH,
    # que e' onde a pergunta aparece.
    #
    # O commit e' lido do proprio .git (HEAD + ref) e nao com `git rev-parse`:
    # o build roda num container que nao tem git instalado, e o campo saia
    # sempre "desconhecido" -- inutil justamente quando e' preciso.
    local commit tmpbuild
    commit=$(repo_commit)
    [ -n "$commit" ] || commit="desconhecido"
    tmpbuild=$(mktemp)
    cat > "$tmpbuild" <<EOF
James-assistant - identificacao desta imagem
build: $(build_stamp)
base: $BASE   perfil: $PROFILE
commit: $commit

Confira este numero com o "Build:" do credentials.txt que veio junto da
imagem. Se forem diferentes, a senha do arquivo e' de OUTRA imagem.
EOF
    rootfs_do cp "$tmpbuild" "$rootfs/etc/james-build"
    rootfs_do chmod 0644 "$rootfs/etc/james-build"
    rm -f "$tmpbuild"
    log "banner de login escrito (/etc/issue, /etc/james-build)"
}


# Escreve o .sha256 ao lado da imagem. Usa temp + as_root porque $outdir
# pode ser root-owned; um redirecionamento direto falha depois que a imagem
# ja' esta' pronta, o que e' o pior momento possivel para abortar.
# ---------------------------------------------------------------------------
# Secure Boot
# ---------------------------------------------------------------------------
# `grub-mkrescue` gera um BOOTX64.EFI SEM assinatura. Num firmware com Secure
# Boot ligado ele e' recusado e a maquina cai no proximo dispositivo de boot --
# normalmente o disco interno -- sem mostrar nada de util. O sintoma reportado
# foi "gravei o pendrive e a maquina ignora", com o sistema antigo subindo no
# lugar da imagem. Nada no console dizia que a midia havia sido rejeitada.
#
# A cadeia que o firmware aceita:
#   shimx64.efi  -- assinado pela Microsoft UEFI CA, que esta' no db do firmware
#   grubx64.efi  -- assinado pela Canonical; o certificado dela vem embutido no
#                   shim, entao o shim valida este grub
#   vmlinuz      -- assinado pela Canonical; e' o kernel que linux-image-generic
#                   instala, conferido pelo grub
#
# Nada aqui e' assinatura propria: so' se usa o que a Canonical ja' assinou.

# Caminhos dos binarios assinados (pacotes shim-signed e grub-efi-amd64-signed).
signed_shim()  { printf '%s' /usr/lib/shim/shimx64.efi.signed; }
signed_mok()   { printf '%s' /usr/lib/shim/mmx64.efi; }
signed_grub()  { printf '%s' /usr/lib/grub/x86_64-efi-signed/grubx64.efi.signed; }

# Ha' tudo o que Secure Boot precisa? (nao fatal: sem isso a imagem continua
# bootando em BIOS e em UEFI com Secure Boot desligado)
secure_boot_available() {
    [ -r "$(signed_shim)" ] && [ -r "$(signed_grub)" ]
}

# Monta o /efi.img assinado. Tamanho em MB: precisa caber shim + grub + config.
build_signed_efi_image() {
    local saida="$1" tamanho_mb="${2:-10}"
    local cfg
    cfg=$(mktemp)
    rm -f "$saida"
    dd if=/dev/zero of="$saida" bs=1M count="$tamanho_mb" status=none || return 1
    mkfs.vfat -F 16 -n JAMES_BOOT "$saida" >/dev/null 2>&1 \
        || mkfs.vfat -F 12 -n JAMES_BOOT "$saida" >/dev/null 2>&1 || return 1
    mmd -i "$saida" ::/EFI ::/EFI/BOOT ::/EFI/ubuntu || return 1
    mcopy -i "$saida" "$(signed_shim)" ::/EFI/BOOT/BOOTX64.EFI || return 1
    [ -r "$(signed_mok)" ] && mcopy -i "$saida" "$(signed_mok)" ::/EFI/BOOT/mmx64.efi
    mcopy -i "$saida" "$(signed_grub)" ::/EFI/BOOT/grubx64.efi || return 1
    mcopy -i "$saida" "$(signed_grub)" ::/EFI/ubuntu/grubx64.efi || return 1
    # O prefixo compilado do grub assinado da Canonical e' /EFI/ubuntu: e' este
    # arquivo que ele le' primeiro. A partir daqui ele acha o menu de verdade,
    # que esta' na ISO (/boot/grub/grub.cfg), e segue o boot normal.
    cat > "$cfg" <<'GRUBCFG'
search --no-floppy --set=root --file /boot/grub/grub.cfg
configfile /boot/grub/grub.cfg
GRUBCFG
    mcopy -i "$saida" "$cfg" ::/EFI/ubuntu/grub.cfg || { rm -f "$cfg"; return 1; }
    rm -f "$cfg"
    return 0
}

# Reescreve a ISO trocando o /efi.img por um assinado.
#
# Duas passadas de proposito: a primeira e' o grub-mkrescue de sempre, de onde
# se extrai o /boot/grub/i386-pc/eltorito.img (o estagio de boot BIOS, que o
# grub-mkrescue gera com a lista de modulos da versao instalada -- reproduzir
# essa lista a mao seria fragil). A segunda remonta a ISO com o mesmo conteudo,
# o mesmo MBR hibrido e a particao EFI assinada.
harden_iso_for_secure_boot() {
    local iso="$1" isodir="$2" volid="$3"
    local tmp efi eltorito mbr montada
    tmp=$(mktemp -d)
    efi="$tmp/efi.img"
    eltorito="$tmp/eltorito.img"
    mbr="$tmp/boot_hybrid.img"
    montada="$tmp/iso.img"

    # Estagio BIOS e MBR hibrido, tirados da ISO recem-gerada.
    if ! xorriso -osirrox on -indev "$iso" \
            -extract /boot/grub/i386-pc/eltorito.img "$eltorito" >/dev/null 2>&1; then
        warn "nao consegui extrair o eltorito.img; Secure Boot nao sera' aplicado"
        rm -rf "$tmp"
        return 1
    fi
    mbr_src=$(ls /usr/lib/grub/i386-pc/boot_hybrid.img 2>/dev/null | head -1)
    if [ -z "$mbr_src" ] || ! cp "$mbr_src" "$mbr" 2>/dev/null; then
        warn "boot_hybrid.img ausente (pacote grub-pc-bin); Secure Boot nao sera' aplicado"
        rm -rf "$tmp"
        return 1
    fi

    if ! build_signed_efi_image "$efi" 10; then
        warn "falha ao montar o efi.img assinado; Secure Boot nao sera' aplicado"
        rm -rf "$tmp"
        return 1
    fi

    # -append_partition + -appended_part_as_gpt reproduz a estrutura hibrida do
    # grub-mkrescue (MBR para BIOS, particao EFI para UEFI). O volume EFI agora
    # tem 10 MB porque o shim+grub assinados nao cabem nos 2,8 MB originais.
    #
    # /boot/grub/i386-pc precisa ser enxertado daqui: o grub-mkrescue o coloca
    # na ISO a partir de /usr/lib/grub (nao esta' no isodir), e sem esses .mod o
    # grub do BIOS cai em "rescue mode" com "file part_gpt.mod not found". O
    # eltorito vem DEPOIS para prevalecer sobre o do sistema, se houver.
    local moddir
    moddir=$(ls -d /usr/lib/grub/i386-pc 2>/dev/null | head -1)
    if [ -z "$moddir" ]; then
        warn "/usr/lib/grub/i386-pc ausente; BIOS perderia os modulos do grub"
        rm -rf "$tmp"
        return 1
    fi

    if ! xorriso -as mkisofs -r -V "$volid" \
            --grub2-mbr "$mbr" \
            -partition_offset 16 --mbr-force-bootable \
            -append_partition 2 0xef "$efi" \
            -appended_part_as_gpt \
            -iso_mbr_part_type a2a0d0ebe5b9334487c068b6b72699c7 \
            -c /boot.catalog \
            -b /boot/grub/i386-pc/eltorito.img -no-emul-boot \
                -boot-load-size 4 -boot-info-table --grub2-boot-info \
            -eltorito-alt-boot -e --interval:appended_partition_2:all:: -no-emul-boot \
            -graft-points \
            "/boot/grub/i386-pc=$moddir" \
            "/boot/grub/i386-pc/eltorito.img=$eltorito" \
            "$isodir" \
            -o "$montada" >/dev/null 2>&1; then
        warn "xorriso falhou ao remontar a ISO assinada; mantendo a original"
        rm -rf "$tmp"
        return 1
    fi

    if [ ! -s "$montada" ]; then
        warn "ISO assinada saiu vazia; mantendo a original"
        rm -rf "$tmp"
        return 1
    fi

    # Conferencia objetiva antes de substituir a ISO boa: sem os modulos do
    # grub o BIOS cai em rescue mode, e isso so' apareceria no boot.
    if ! xorriso -indev "$montada" -find /boot/grub/i386-pc \
            -name "part_gpt.mod" 2>/dev/null | grep -q part_gpt.mod; then
        warn "ISO assinada sem os modulos do grub (BIOS quebraria); mantendo a original"
        rm -rf "$tmp"
        return 1
    fi
    as_root mv -f "$montada" "$iso" 2>/dev/null || { mv -f "$montada" "$iso"; }
    rm -rf "$tmp"
    log "ISO assinada para Secure Boot (shim Canonical + grub Canonical)"
    return 0
}

# Prepara o que o `james-install-to-disk` precisa para instalar o sistema num
# disco, uma unica vez no build:
#
#   /usr/share/james-install/esp.img
#       ESP pronto (8 MiB, FAT12) com:
#         EFI/BOOT/BOOTX64.EFI  -- GRUB x86_64-efi com os modulos embutidos e
#                                  um early config que acha este proprio ESP
#                                  pelo arquivo /.disk/james.uuid
#         /boot/grub/grub.cfg   -- menu que carrega o kernel da raiz ext4
#                                  (procura /boot/vmlinuz-<kver>)
#         /.disk/james.uuid     -- marca vazia usada pelo early config
#
# Por que no build e nao no boot: o runner do GitHub (e o build local) tem
# grub-mkimage, grub-efi-amd64-bin, mtools e dosfstools -- o rootfs da imagem
# nao tem nenhum deles. Gerar aqui deixa o instalador so' com dd.
stage_disk_installer_assets() {
    local rootfs="$1" kver="$2"

    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] geraria /usr/share/james-install/esp.img em %s\n' "$rootfs"
        return 0
    fi

    local dest="$rootfs/usr/share/james-install"
    local tmp
    tmp=$(mktemp -d)

    cat > "$tmp/early.cfg" <<'GC'
search --set=root --file /.disk/james.uuid
set prefix=(${root})/boot/grub
GC

    if ! grub-mkimage -O x86_64-efi -p /boot/grub -c "$tmp/early.cfg" \
            -o "$tmp/BOOTX64.EFI" \
            part_gpt part_msdos ext2 fat search search_fs_file search_label \
            configfile normal linux gzio; then
        rm -rf "$tmp"
        warn "grub-mkimage falhou; a imagem sai sem instalador de disco funcional"
        return 0
    fi

    cat > "$tmp/grub.cfg" <<GCFG
set default=0
set timeout=3

menuentry "James-assistant" {
    search --no-floppy --file --set=root /boot/vmlinuz-$kver
    linux /boot/vmlinuz-$kver root=LABEL=JAMESROOT ro console=tty0 console=ttyS0,115200n8
    initrd /boot/initrd.img-$kver
}
GCFG

    # 8 MiB: shim dos modulos embutidos (~640 KB) + config + sobra.
    dd if=/dev/zero of="$tmp/esp.img" bs=1M count=8 status=none
    if ! mkfs.vfat -F 12 -n JAMESBOOT "$tmp/esp.img" >/dev/null 2>&1 \
        && ! mkfs.vfat -F 16 -n JAMESBOOT "$tmp/esp.img" >/dev/null 2>&1; then
        rm -rf "$tmp"
        warn "mkfs.vfat falhou; a imagem sai sem instalador de disco funcional"
        return 0
    fi
    mmd -i "$tmp/esp.img" ::/EFI ::/EFI/BOOT ::/.disk ::/boot ::/boot/grub 2>/dev/null
    : > "$tmp/james.uuid"
    mcopy -i "$tmp/esp.img" "$tmp/BOOTX64.EFI" ::/EFI/BOOT/BOOTX64.EFI
    mcopy -i "$tmp/esp.img" "$tmp/grub.cfg"    ::/boot/grub/grub.cfg
    mcopy -i "$tmp/esp.img" "$tmp/james.uuid"  ::/.disk/james.uuid

    as_root mkdir -p "$dest"
    as_root cp "$tmp/esp.img" "$dest/esp.img"
    as_root chmod 0644 "$dest/esp.img"
    rm -rf "$tmp"
    log "ESP do instalador gerado (gerado com grub-mkimage para $kver)"
}

write_sha256() {
    local outdir="$1" target="$2"
    [ "$DRY_RUN" -eq 1 ] && return 0
    local name tmpsum sumfile
    name=$(basename "$target")
    tmpsum=$(mktemp)
    ( cd "$outdir" && sha256sum "$name" ) > "$tmpsum" 2>/dev/null \
        || { rm -f "$tmpsum"; warn "nao consegui calcular o sha256 de $name"; return 0; }
    sumfile="$outdir/$name.sha256"
    as_root cp "$tmpsum" "$sumfile"
    # `cp` herda o modo do mktemp (0600), e o .sha256 fica ilegivel para quem
    # baixou a imagem -- o `sha256sum -c` falha com "Permission denied" em vez
    # de conferir. O checksum nao e' segredo: 0644.
    as_root chmod 0644 "$sumfile" 2>/dev/null || true
    own_output "$sumfile"
    rm -f "$tmpsum"
}


# ---------------------------------------------------------------------------
# UBUNTU - debootstrap + squashfs + grub-mkrescue (sistema live pronto)
# ---------------------------------------------------------------------------

build_ubuntu() {
    local work="$WORK_DIR/ubuntu"
    local rootfs="$work/rootfs"
    local outdir
    outdir=$(dirname "$OUTPUT")
    run mkdir -p "$outdir" "$work"
    # Um build anterior que falhou preserva a area de trabalho (para poder
    # investigar o chroot), e o debootstrap NUM diretorio ja' populado morre
    # em "Extracting base-files... tar failed". Recomecar do zero evita que a
    # segunda tentativa falhe por causa de um resto da primeira.
    if [ -d "$rootfs" ]; then
        rootfs_do rm -rf "$rootfs"
    fi
    rootfs_do mkdir -p "$rootfs"

    local password
    password=$(random_password)

    local debootstrap_args=(--arch=amd64 --variant=minbase)
    if [ -n "$CACHE_DIR" ]; then
        # O debootstrap NAO cria o diretorio de cache: ele aborta com
        # "E: <dir>: No such directory" antes de baixar o primeiro pacote.
        # Foi exatamente esse o erro do job ubuntu no CI, em 2m41s.
        run mkdir -p "$CACHE_DIR/debootstrap"
        debootstrap_args+=(--cache-dir="$CACHE_DIR/debootstrap")
    fi

    log "debootstrap $UBUNTU_SUITE (pode levar 5-10 min)"
    as_root debootstrap "${debootstrap_args[@]}" "$UBUNTU_SUITE" "$rootfs" \
        "http://archive.ubuntu.com/ubuntu/"

    # policy-rc.d: impede que servicos tentem subir durante o chroot (sem
    # systemd rodando, init scripts falham e quebram o apt).
    if [ "$DRY_RUN" -eq 0 ]; then
        local policy
        policy=$(mktemp)
        printf '#!/bin/sh\nexit 101\n' > "$policy"
        as_root cp "$policy" "$rootfs/usr/sbin/policy-rc.d"
        as_root chmod 0755 "$rootfs/usr/sbin/policy-rc.d"
        rm -f "$policy"
    fi

    # O debootstrap escreve sources.list so' com `main`, e python3-pip (de que
    # a voz precisa) vem de `universe`. Sem o componente o apt responde
    # "Package 'python3-pip' has no installation candidate" e o build aborta.
    if [ "$DRY_RUN" -eq 0 ]; then
        chroot_exec "$rootfs" "grep -q ' universe' /etc/apt/sources.list \
            || sed -i 's/^deb \\(.*\\) main\$/deb \\1 main universe/' /etc/apt/sources.list"
    fi

    chroot_exec "$rootfs" "apt-get update -qq"
    # casper e' o que monta o sistema live no Ubuntu e instala os hooks de
    # initramfs. O Hub e' stdlib puro, mas a VOZ nao: o servidor do Kokoro roda
    # em Python e importa kokoro-onnx (numpy + onnxruntime). Sem python3-pip o
    # painel falhava com "No module named pip" e a maquina ficava muda.
    # libgomp1: o llama-server oficial (glibc) e' ligado em OpenMP.
    #
    # linux-image-generic e' o kernel: o debootstrap minbase nao traz nenhum,
    # e sem vmlinuz a ISO nao tem o que iniciar (o script aborta logo depois
    # com "kernel nao encontrado em .../boot").
    # grub-common + grub2-common + grub-pc-bin: dao o grub-install e os
    # modulos i386-pc que o james-install-to-disk usa para o boot por BIOS.
    # alsa-utils: no Ubuntu o pacote de packages/audio/ e' musl (Alpine) e nao
    # carrega em glibc; o arecord do sistema (glibc) e' o que a palavra-gatilho
    # usa. Sem ele o detector sobe e nao ouve nada.
    chroot_exec "$rootfs" "apt-get install -y --no-install-recommends \
        alsa-utils bzip2 ca-certificates casper curl dbus efibootmgr initramfs-tools \
        grub-common grub2-common grub-pc-bin iproute2 libgomp1 \
        linux-image-generic locales openssh-server python3 python3-pip \
        rsync sqlite3 sudo systemd systemd-sysv tzdata"

    # As bibliotecas Python entram no build para a imagem funcionar SEM internet:
    # o painel so' precisa receber os modelos .onnx/.bin pelo navegador (e o
    # Whisper do STT, quando instalado). Se o indice Python nao responder, o
    # build continua (a maquina ainda pode instalar os pacotes depois, com
    # python3-pip no lugar).
    if ! chroot_exec "$rootfs" "pip3 install --break-system-packages --no-cache-dir \
        --disable-pip-version-check --quiet ${KOKORO_PY_PACKAGE} ${STT_PY_PACKAGE}"; then
        warn "${KOKORO_PY_PACKAGE}/${STT_PY_PACKAGE} nao instalados no build; instale depois com python3-pip ou use --wheelhouse"
    fi

    stage_repo "$rootfs/opt/james-assistant"
    stage_glibc_packages "$rootfs"
    stage_model "$rootfs"
    run_install_in_chroot "$rootfs"
    purge_affinity_dropins "$rootfs"
    set_image_accounts "$rootfs" "$password"
    write_login_banner "$rootfs"
    # Depois do install.sh: ele nao mexe em systemd-networkd, mas o rootfs
    # precisa existir primeiro.
    write_live_network "$rootfs"

    # O initramfs precisa dos hooks do casper, senao a ISO nao acha o
    # squashfs. Rodar DEPOIS do install.sh: ele pode instalar kernel proprio.
    chroot_exec "$rootfs" "update-initramfs -u -k all || true"

    if [ "$DRY_RUN" -eq 0 ]; then
        as_root rm -f "$rootfs/usr/sbin/policy-rc.d"
    fi

    # Falha cedo se o install.sh nao deixou kernel: o erro de make_live_iso
    # seria mais adiante e menos claro.
    if [ "$DRY_RUN" -eq 0 ]; then
        local kver
        kver=$(ls "$rootfs/boot" | sed -n 's/^vmlinuz-\(.*\)$/\1/p' | sort -V | tail -1)
        [ -n "$kver" ] || fail_build "kernel nao encontrado em $rootfs/boot"
        [ -f "$rootfs/boot/initrd.img-$kver" ] \
            || fail_build "initramfs nao encontrado para $kver (falta casper?)"
        log "kernel $kver"
        stage_disk_installer_assets "$rootfs" "$kver"
    fi

    log "mksquashfs (zstd, pode levar 10 min)"
    as_root mksquashfs "$rootfs" "$work/filesystem.squashfs" \
        -comp zstd -b 1M -noappend -wildcards \
        -e 'proc/*' -e 'sys/*' -e 'dev/*' -e 'tmp/*' -e 'run/*' \
        -e 'var/cache/apt/*' -e 'var/lib/apt/lists/*'

    make_live_iso "$work" "$rootfs" "$outdir" "$password"
}

# Remove os drop-ins de CPUAffinity que o install.sh escreveu DENTRO do
# chroot.
#
# No build, o install.sh roda num host cuja contagem de CPUs nao tem relacao
# com a maquina de destino. Se o perfil pedir nucleos 2 e 3 e o alvo tiver 2
# CPUs, o systemd recusa TODOS os servicos com:
#
#   Failed to set up CPU affinity: Invalid argument
#   status=215/CPUAFFINITY
#
# e o sistema inicia com a rede funcionando, `login:` na tela, e nenhum
# servico do James-assistant de pe. Tirar o drop-in da imagem faz o systemd
# iniciar sem pinning (funcional) e deixa james-affinity.service escrever o
# valor correto no primeiro boot, no hardware real.
purge_affinity_dropins() {
    local rootfs="$1"
    local dir="$rootfs/etc/systemd/system"
    [ -d "$dir" ] || return 0

    local removed=0
    local conf
    while IFS= read -r conf; do
        [ -n "$conf" ] || continue
        rootfs_do rm -f "$conf"
        removed=$((removed + 1))
    done <<< "$(find "$dir" -maxdepth 2 -name '10-affinity.conf' 2>/dev/null)"

    # Diretorios .service.d vazios tambem saem: um drop-in dir vazio e'
    # inofensivo, mas polui o /etc da imagem.
    local d
    while IFS= read -r d; do
        [ -n "$d" ] || continue
        [ -n "$SUDO" ] && sudo rmdir "$d" 2>/dev/null || rmdir "$d" 2>/dev/null || true
    done <<< "$(find "$dir" -maxdepth 1 -type d -name '*.service.d' 2>/dev/null)"

    if [ "$removed" -gt 0 ]; then
        log "$removed drop-in(s) de afinidade removidos (james-affinity resolve no boot)"
    fi
}

# Configure a rede do sistema LIVE.
#
# Um rootfs montado com debootstrap nao traz nenhuma configuracao de rede:
# nem ifupdown, nem netplan, nem NetworkManager. Sem isto a interface nunca
# recebe IP, e a imagem inicia corretamente mas fica inutil -- sem SSH e sem
# Hub acessivel na rede. O sintoma no QEMU/console e' o mais enganoso
# possivel: boot completo, "login:" na tela, e a porta 8080 muda.
#
# systemd-networkd e' o caminho porque ja' vem com o systemd nas duas bases,
# ao contrario de ifupdown (Ubuntu nao instala) e netplan (nao serve em live).
write_live_network() {
    local rootfs="$1"

    rootfs_do mkdir -p "$rootfs/etc/systemd/network"

    # Escreve num temporario e copia com `run`: um `cat >` direto no rootfs
    # ignora --dry-run (o diretorio nao existe e o script morre com
    # "No such file or directory" no meio do modo de simulacao).
    local tmpnet
    tmpnet=$(mktemp)
    # "20-" para rodar antes de qualquer 99-default. DHCP na placa cabeada:
    # IP fixo nao generaliza entre maquinas e redes.
    # Type=ether, nao Name=en*/eth*: o systemd renomeia a placa para nomes
    # previsiveis (ens3, enp0s3, eno1) e nenhum deles casa com "eth*". O
    # resultado era a interface aparecer no log e ainda assim ficar sem IP.
    # Type=ether casa qualquer placa cabeada, qualquer que seja o nome.
    cat > "$tmpnet" <<'NETWORK'
[Match]
Type=ether

[Network]
DHCP=yes
NETWORK
    rootfs_do cp "$tmpnet" "$rootfs/etc/systemd/network/20-wired.network"
    rootfs_do chmod 0644 "$rootfs/etc/systemd/network/20-wired.network"
    rm -f "$tmpnet"

    # enable sem systemctl: em chroot nao ha' D-Bus. Os symlinks sao o que o
    # `systemctl enable` cria, e funcionam no boot.
    local wants="$rootfs/etc/systemd/system/multi-user.target.wants"
    rootfs_do mkdir -p "$wants"
    local unit
    for unit in systemd-networkd.service systemd-networkd.socket systemd-resolved.service; do
        [ -f "$rootfs/usr/lib/systemd/system/$unit" ] \
            || [ -f "$rootfs/lib/systemd/system/$unit" ] || continue
        rootfs_do ln -sf "/usr/lib/systemd/system/$unit" "$wants/$unit"
    done

    # resolved: sem /etc/resolv.conf a resolucao de nomes falha dentro da
    # imagem, e o primeiro `apt update` do usuario quebra sem explicacao.
    #
    # Arquivo real, NAO symlink para /run/systemd/resolve/stub-resolv.conf:
    # em chroot (e no mksquashfs) o alvo ainda nao existe, e o symlink fica
    # pendurado. Qualquer `cp` posterior sobre ele falha com "not writing
    # through dangling symlink" e o build morre longe da causa.
    local tmpres
    tmpres=$(mktemp)
    printf 'nameserver 1.1.1.1\nnameserver 9.9.9.9\n' > "$tmpres"
    rootfs_do rm -f "$rootfs/etc/resolv.conf"
    rootfs_do cp "$tmpres" "$rootfs/etc/resolv.conf"
    rootfs_do chmod 0644 "$rootfs/etc/resolv.conf"
    rm -f "$tmpres"

    log "rede do sistema live configurada (systemd-networkd, DHCP)"
}

# Monta a arvore de boot do Ubuntu live e chama grub-mkrescue.
make_live_iso() {
    local work="$1" rootfs="$2" outdir="$3" password="$4"
    local isodir="$work/isodir"
    local volid
    volid="JAMES_${BASE^^}_$(date -u +%Y%m%d%H%M)"

    # O caminho NAO e' cosmetico: o hook de initramfs do casper procura o
    # squashfs num diretorio fixo, /casper. Com o layout errado o boot para em
    # "Unable to find a medium containing a live file system" e cai no prompt do
    # netboot, sem mencionar squashfs.
    local livedir="casper"

    rootfs_do mkdir -p "$isodir/$livedir" "$isodir/boot/grub" "$isodir/.disk"

    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] montaria %s, rodaria grub-mkrescue -o %s\n' "$isodir" "$OUTPUT"
        write_credentials "$outdir" "$password"
        report_success
        return 0
    fi

    local kver vmlinuz initrd
    kver=$(ls "$rootfs/boot" | sed -n 's/^vmlinuz-\(.*\)$/\1/p' | sort -V | tail -1)
    vmlinuz="$rootfs/boot/vmlinuz-$kver"
    initrd="$rootfs/boot/initrd.img-$kver"
    [ -f "$initrd" ] || die "initramfs ausente para $kver"

    # O casper procura o arquivo com o nome `initrd`, nao `initrd.img`.
    local initrd_name="initrd"
    [ "$BASE" = "ubuntu" ] && initrd_name="initrd"

    rootfs_do cp "$vmlinuz" "$isodir/$livedir/vmlinuz"
    rootfs_do cp "$initrd" "$isodir/$livedir/$initrd_name"
    rootfs_do cp "$work/filesystem.squashfs" "$isodir/$livedir/filesystem.squashfs"

    local isoinfo
    isoinfo=$(mktemp)
    printf 'James-assistant %s %s %s\n' "$BASE" "$PROFILE" "$(date -u +%Y-%m-%d)" > "$isoinfo"
    rootfs_do cp "$isoinfo" "$isodir/.disk/info"
    rm -f "$isoinfo"

    # casper-md5check confere os hashes da midia no boot. O caminho exato
    # importa: a unit roda
    #   /usr/lib/casper/casper-md5check /cdrom /cdrom/md5sum.txt
    # ou seja, espera `md5sum.txt` na RAIZ da ISO.
    #
    # Sem ele o servico falha no boot com "Failed to start
    # casper-md5check.service", que aparece como erro no log de uma imagem
    # que esta' correta -- e pior, o operador perde a unica checagem de midia
    # corrompida que o sistema live faz.
    if [ "$DRY_RUN" -eq 0 ]; then
        # Gerado em temp: $isodir pertence a root (live-build/mksquashfs), e
        # um redirecionamento direto para $isodir/md5sum.txt falha com
        # "Permission denied" quando o build roda como usuario comum.
        local md5tmp
        md5tmp=$(mktemp)
        if ( cd "$isodir" && find . -path ./.disk/md5sum.txt -prune -o \
                -path ./md5sum.txt -prune -o \
                -type f -print0 | sort -z | xargs -0 -r md5sum ) > "$md5tmp" 2>/dev/null \
            && [ -s "$md5tmp" ]; then
            rootfs_do cp "$md5tmp" "$isodir/md5sum.txt"
            rootfs_do cp "$md5tmp" "$isodir/.disk/md5sum.txt"
        else
            warn "nao consegui gerar md5sum.txt (casper-md5check vai falhar no boot)"
        fi
        rm -f "$md5tmp"
    fi

    # O parametro de boot tem que casar com o pacote instalado no rootfs:
    # boot=casper e' do casper do Ubuntu. Trocar produz um initramfs que nao
    # acha o squashfs e cai no shell de emergencia, sem mensagem que aponte a
    # causa.
    local live_mode="casper"

    local isogrub
    isogrub=$(mktemp)
    cat > "$isogrub" <<EOF
set default=0
set timeout=3
set gfxpayload=text

menuentry "James-assistant (${PROFILE})" {
    linux  /${livedir}/vmlinuz boot=${live_mode} components noswap console=tty0 console=ttyS0,115200n8
    initrd /${livedir}/${initrd_name}
}

menuentry "James-assistant - diagnostico" {
    linux  /${livedir}/vmlinuz boot=${live_mode} components console=ttyS0,115200 systemd.unit=rescue.target
    initrd /${livedir}/${initrd_name}
}
EOF
    rootfs_do cp "$isogrub" "$isodir/boot/grub/grub.cfg"
    rootfs_do chmod 0644 "$isodir/boot/grub/grub.cfg"
    rm -f "$isogrub"

    log "grub-mkrescue -> $OUTPUT"
    # -volid vai para o xorriso (depois de `--`), nao para o grub-mkrescue.
    as_root grub-mkrescue -o "$OUTPUT" "$isodir" -- -volid "$volid"

    [ -f "$OUTPUT" ] || die "grub-mkrescue nao produziu $OUTPUT"

    # Secure Boot (JAMES_SECURE_BOOT=1) troca a particao EFI por uma assinada
    # pela Canonical. Fica DESLIGADO por padrao porque, para caber o
    # shim+grub assinados, o volume EFI precisa crescer de 2,8 MB para 10 MB --
    # e a ISO remontada com esse layout, quando gravada em pendrive MAIOR que a
    # imagem, deixa a area de dados da ISO sobreposta a particao EFI: o casper
    # nao consegue ler /casper e a maquina cai em "Unable to find a medium".
    # O layout do grub-mkrescue (padrao daqui) foi testado em pendrive de
    # 7,4 GB nos tres modos de boot e nao tem esse problema.
    if [ "${JAMES_SECURE_BOOT:-0}" = "1" ]; then
        if secure_boot_available; then
            if harden_iso_for_secure_boot "$OUTPUT" "$isodir" "$volid"; then
                warn "imagem assinada: use em DVD ou em midia do tamanho exato da"
                warn "imagem. Em pendrive maior, o casper pode nao achar o sistema."
            else
                warn "falha ao assinar; imagem padrao (Secure Boot precisa estar off)"
            fi
        else
            warn "JAMES_SECURE_BOOT=1 mas faltam as ferramentas:"
            warn "  shim-signed grub-efi-amd64-signed mtools dosfstools"
        fi
    fi

    log "imagem: $(du -h "$OUTPUT" | cut -f1)"

    own_output "$OUTPUT"
    write_sha256 "$outdir" "$OUTPUT"
    write_credentials "$outdir" "$password" "$rootfs"
    report_success
}

# ---------------------------------------------------------------------------
# ALPINE - minirootfs + disco cru (ESP + ext4) com GRUB e extlinux
# ---------------------------------------------------------------------------

build_alpine() {
    local work="$WORK_DIR/alpine"
    local rootfs="$work/rootfs"
    local outdir
    outdir=$(dirname "$OUTPUT")
    run mkdir -p "$outdir" "$work"
    rootfs_do mkdir -p "$rootfs"

    local password
    password=$(random_password)

    # --- rootfs ------------------------------------------------------------
    local arch minirootfs url
    arch="$(uname -m)"
    case "$arch" in
        x86_64)  minirootfs="x86_64" ;;
        aarch64) minirootfs="aarch64" ;;
        *)       die "arquitetura nao suportada: $arch" ;;
    esac

    url="$ALPINE_MIRROR/$ALPINE_BRANCH/releases/$minirootfs/alpine-minirootfs-3.20.3-$minirootfs.tar.gz"
    log "baixando $url"
    if [ "$DRY_RUN" -eq 0 ]; then
        # O indice pode apontar para uma versao mais nova no patch; tenta o
        # latest se o pin falhar (evita quebrar o build a cada release).
        if ! curl -fsSL --retry 3 -o "$work/minirootfs.tgz" "$url"; then
            warn "pin $url falhou; usando o diretorio de releases"
            # Cada download e' verificado separadamente: com `set -e` +
            # pipefail, um curl que falha dentro de `var=$(curl | sed | head)`
            # aborta o build com a mensagem do ERR ("falhou na linha N"),
            # que nao diz que o problema foi rede ou certificado.
            if ! curl -fsSL --retry 3 -o "$work/latest-releases.yaml" \
                "$ALPINE_MIRROR/$ALPINE_BRANCH/releases/$minirootfs/latest-releases.yaml"; then
                fail_build "nao consegui baixar o indice de releases do Alpine (rede ou certificados CA?)"
            fi
            latest=$(sed -n 's/.*file: *\(alpine-minirootfs-[^ ]*\.tar\.gz\)/\1/p' \
                     "$work/latest-releases.yaml" | head -1)
            [ -n "$latest" ] || fail_build "o indice do Alpine nao lista nenhum minirootfs"
            curl -fsSL --retry 3 -o "$work/minirootfs.tgz" \
                "$ALPINE_MIRROR/$ALPINE_BRANCH/releases/$minirootfs/$latest" \
                || fail_build "download do minirootfs falhou ($latest)"
        fi
        as_root tar -xzf "$work/minirootfs.tgz" -C "$rootfs"
    fi

    # --- pacotes -----------------------------------------------------------
    # gcompat: camada que traduz chamadas glibc para musl. Resolve boa parte
    # dos binarios pre-compilados; nao resolve todos.
    chroot_exec "$rootfs" "apk update"
    # syslinux: fornece extlinux (boot BIOS) e o mbr.bin. Sem ele a imagem
    # so' inicia por UEFI, o que deixa de fora maquinas antigas.
    #
    # e2fsprogs + e2fsprogs-extra: o rootfs e' ext4, e SEM estes pacotes a
    # imagem nao tem e2fsck (o init `fsck` do openrc nao roda), nem tune2fs
    # e nem resize2fs. Numa maquina offline, o operador nao tem como
    # instalar depois: `apk add` precisa de rede, e o servidor e' offline por
    # definicao. Sem resize2fs tambem nao da' para crescer a raiz quando a
    # imagem de 4 GB e' gravada num disco maior.
    chroot_exec "$rootfs" "apk add --no-cache \
        alpine-base bash ca-certificates curl e2fsprogs e2fsprogs-extra \
        gcompat linux-lts openssh-server openrc python3 py3-pip rsync \
        sqlite sudo syslinux tzdata util-linux"

    # Fallback documentado: se gcompat nao bastar, o operador precisa do
    # pacote glibc da comunidade. Nao instalamos por padrao porque ele
    # substitui o loader e pode quebrar o proprio Alpine.
    warn "Alpine: binarios glibc usam gcompat; se falharem, ver fallback no cabecalho deste script"

    stage_repo "$rootfs/opt/james-assistant"
    stage_model "$rootfs"

    # Configuracao de rede por DHCP. Sem /etc/network/interfaces o servico
    # `networking` do openrc falha com "ifquery: could not parse" e a placa
    # nunca sobe: a imagem inicia, mas sem SSH e sem Hub, o que a torna
    # inutil para instalacao em massa.
    chroot_exec "$rootfs" "printf 'auto lo\\niface lo inet loopback\\n\\nauto eth0\\niface eth0 inet dhcp\\n' > /etc/network/interfaces"

    # Servicos de boot do openrc. NAO e' opcional: sem `mdev` em sysinit o
    # /dev nao e' populado, e sem `hwdrivers` nenhum modulo e' carregado por
    # autodetect - a placa de rede nunca aparece e `networking` falha com
    # "No such device". Um sistema Alpine recem-instalado tem esta lista
    # (vem do setup-alpine); um rootfs montado a mao nao tem.
    chroot_exec "$rootfs" "rc-update add devfs sysinit || true"
    chroot_exec "$rootfs" "rc-update add dmesg sysinit || true"
    chroot_exec "$rootfs" "rc-update add mdev sysinit || true"
    chroot_exec "$rootfs" "rc-update add hwdrivers sysinit || true"
    chroot_exec "$rootfs" "rc-update add modules boot || true"
    chroot_exec "$rootfs" "rc-update add sysctl boot || true"
    chroot_exec "$rootfs" "rc-update add hostname boot || true"
    chroot_exec "$rootfs" "rc-update add bootmisc boot || true"
    chroot_exec "$rootfs" "rc-update add urandom boot || true"
    chroot_exec "$rootfs" "rc-update add sshd default || true"
    chroot_exec "$rootfs" "rc-update add networking default || true"

    # Getty na serial (ttyS0). O inittab do minirootfs traz a linha do ttyS0
    # COMENTADA, entao a imagem sobe, o Hub responde na rede, mas nao existe
    # `login:` em console serial, IPMI ou QEMU -nographic. Verificado nos dois
    # sentidos: no QEMU com -nographic o boot terminava em "Starting sshd [ok]"
    # e parava ali, sem prompt.
    #
    # Nao e' cosmetico: sem isso o operador de um servidor headless (o caso
    # normal deste projeto) nao consegue entrar na maquina sem saber o IP dela.
    # A imagem Ubuntu ja tem serial-getty@ttyS0 pelo systemd.
    chroot_exec "$rootfs" "sed -i 's|^#ttyS0::|ttyS0::|' /etc/inittab"
    chroot_exec "$rootfs" "grep -q '^ttyS0::' /etc/inittab || printf 'ttyS0::respawn:/sbin/getty -L 115200 ttyS0 vt100\n' >> /etc/inittab"

    run_install_in_chroot "$rootfs"
    set_image_accounts "$rootfs" "$password"
    write_login_banner "$rootfs"
    install_growroot_openrc "$rootfs"

    # --- disco cru ---------------------------------------------------------
    local model_mb=0
    if [ -n "$INCLUDE_MODEL" ] && [ "$DRY_RUN" -eq 0 ]; then
        model_mb=$(( ( $(stat -c %s "$INCLUDE_MODEL") / 1024 / 1024 ) + 64 ))
    fi
    local size_mb="${IMAGE_SIZE_MB:-$((4096 + model_mb))}"
    local esp_mb=512

    log "criando disco de ${size_mb} MB (ESP ${esp_mb} MB + raiz)"
    run truncate -s "${size_mb}M" "$OUTPUT"

    # MBR (msdos) e nao GPT: o extlinux nao inicia de GPT plano. O boot code
    # dele (mbr.bin, 440 bytes) percorre a tabela procurando a particao ativa;
    # em GPT nao existe "ativa" e o handoff nao acontece, resultando em
    # "Booting from Hard Disk..." e nada mais. MBR + extlinux e' a combinacao
    # classica que funciona, e o UEFI continua atendido pela ESP FAT32.
    as_root parted -s "$OUTPUT" mklabel msdos
    as_root parted -s "$OUTPUT" mkpart primary fat32 1MiB "$((esp_mb + 1))MiB"
    as_root parted -s "$OUTPUT" mkpart primary ext4 "$((esp_mb + 1))MiB" 100%
    # A flag de boot vai na particao 2 (raiz), NAO na 1 (ESP). O boot code do
    # MBR encadeia para a particao ATIVA; o extlinux mora na raiz, entao marcar
    # a ESP como ativa faz o BIOS ler uma FAT32 sem codigo de boot e parar em
    # "Booting from Hard Disk..." sem mensagem. O UEFI ignora esta flag: ele
    # acha a ESP pelo tipo da particao.
    as_root parted -s "$OUTPUT" set 2 boot on

    local loop=""
    if [ "$DRY_RUN" -eq 0 ]; then
        loop=$(attach_loop "$OUTPUT" 2)
        CLEANUP_LOOPS+=("$loop")
        log "loop: $loop"

        as_root mkfs.vfat -F32 -n JAMESESP "${loop}p1"
        # ^64bit,^metadata_csum: o syslinux 6.04 (usado no boot BIOS via
        # extlinux) NAO le' ext4 com essas features, e falha com o sintoma
        # enganoso "Failed to load ldlinux.c32" mesmo com o arquivo presente.
        # Sao defaults do e2fsprogs moderno, entao precisam ser desligados.
        as_root mkfs.ext4 -q -L JAMESROOT -F \
            -O ^64bit,^metadata_csum,^metadata_csum_seed "${loop}p2"

        local esp="$work/esp" root="$work/root"
        rootfs_do mkdir -p "$esp" "$root"
        as_root mount "${loop}p1" "$esp"; CLEANUP_MOUNTS+=("$esp")
        as_root mount "${loop}p2" "$root"; CLEANUP_MOUNTS+=("$root")

        log "copiando rootfs para a particao raiz"
        if ! as_root rsync -aHAX --numeric-ids \
            --exclude '/proc/*' --exclude '/sys/*' --exclude '/dev/*' \
            --exclude '/tmp/*' --exclude '/run/*' \
            "$rootfs/" "$root/"; then
            diagnose_image_disks "$loop" "$esp" "$root"
            fail_build "copia do rootfs falhou (rsync); veja o diagnostico acima"
        fi

        write_alpine_boot "$root" "$esp" "$loop"
    fi

    if [ "$DRY_RUN" -eq 0 ]; then
        own_output "$OUTPUT"
        write_credentials "$outdir" "$password" "$rootfs"
        log "imagem: $(du -h "$OUTPUT" | cut -f1)"
        write_sha256 "$outdir" "$OUTPUT"
    else
        write_credentials "$outdir" "$password"
    fi
    report_success
}

# Instala BIOS (extlinux) e UEFI (GRUB standalone) na imagem.
write_alpine_boot() {
    local root="$1" esp="$2" loop="$3"

    # --- BIOS: extlinux ------------------------------------------------
    rootfs_do mkdir -p "$root/boot/extlinux"
    # Escrito em temp e copiado: $root e' a particao da imagem (root-owned),
    # entao um `cat >` direto falha com "Permission denied" quando o build
    # roda como usuario comum (runner do CI).
    local extcfg
    extcfg=$(mktemp)
    cat > "$extcfg" <<'EOF'
DEFAULT james
PROMPT 0
TIMEOUT 30

LABEL james
  LINUX /boot/vmlinuz-lts
  INITRD /boot/initramfs-lts
  APPEND root=LABEL=JAMESROOT rootfstype=ext4 rootwait rw quiet console=tty0 console=ttyS0,115200n8
EOF
    rootfs_do cp "$extcfg" "$root/boot/extlinux/extlinux.conf"
    rootfs_do chmod 0644 "$root/boot/extlinux/extlinux.conf"
    rm -f "$extcfg"

    # syslinux 6.x carrega ldlinux.c32 (e os libcom*.c32) do MESMO diretorio do
    # ldlinux.sys. Sem eles o boot para em "Failed to load ldlinux.c32". O
    # pacote Alpine poe os modulos em /usr/share/syslinux.
    local c32dir="" d
    for d in "$root/usr/share/syslinux" "$root/usr/lib/syslinux/modules/bios"; do
        [ -d "$d" ] && { c32dir="$d"; break; }
    done
    if [ -n "$c32dir" ]; then
        local f
        for f in "$c32dir"/*.c32; do
            [ -f "$f" ] || continue
            rootfs_do cp "$f" "$root/boot/extlinux/"
        done
        log "modulos .c32 copiados de $c32dir"
    else
        warn "diretorio de modulos syslinux nao encontrado; BIOS pode falhar"
    fi

    # O extlinux tem que estar DENTRO do rootfs. `command -v extlinux` no host
    # nao vale: o chroot nao enxerga o host. (Foi assim que a primeira versao
    # pulou o BIOS em silencio: o binario existia fora e faltava dentro.)
    local extlinux_bin=""
    local cand
    for cand in /usr/bin/extlinux /sbin/extlinux /usr/sbin/extlinux; do
        [ -x "$root$cand" ] && { extlinux_bin="$cand"; break; }
    done

    if [ -n "$extlinux_bin" ]; then
        # chroot_exec (e nao `chroot` cru) porque o extlinux procura o device
        # que sustenta /boot em /proc/mounts. Sem /proc montado ele falha com
        # "cannot find device for path /boot/extlinux".
        chroot_exec "$root" "$extlinux_bin --install /boot/extlinux" || \
            warn "extlinux --install falhou; a imagem so' vai iniciar por UEFI"
    else
        warn "extlinux ausente no rootfs (apk syslinux); BIOS nao suportado"
    fi

    # MBR boot code (440 bytes): sem isso o BIOS nao encontra o extlinux.
    # mbr.bin vem do pacote syslinux: prefere o do proprio rootfs (versao casa
    # com o extlinux instalado) e so' cai para o do host se faltar.
    local mbr=""
    local cand
    for cand in "$root/usr/share/syslinux/mbr.bin" \
                "$root/usr/lib/syslinux/mbr/mbr.bin" \
                /usr/lib/syslinux/mbr/mbr.bin \
                /usr/share/syslinux/mbr.bin; do
        [ -f "$cand" ] && { mbr="$cand"; break; }
    done
    if [ -f "$mbr" ]; then
        [ -n "$loop" ] || die "loop device desconhecido; nao da' para escrever o MBR"
        as_root dd if="$mbr" of="$loop" bs=440 count=1 conv=notrunc status=none
        log "MBR escrito a partir de $mbr"
    else
        warn "mbr.bin do syslinux nao encontrado; BIOS pode nao iniciar"
    fi

    # Sanidade: a assinatura do MBR (55 AA) tem que estar nos bytes 510-511.
    # Sem ela o BIOS nem tenta, e o sintoma e' so' "Booting from Hard Disk...".
    local sig
    sig=$(as_root dd if="$loop" bs=1 skip=510 count=2 status=none 2>/dev/null \
          | od -An -tx1 | tr -d ' \n' || true)
    if [ "$sig" != "55aa" ]; then
        warn "assinatura do MBR ausente (bytes 510-511 = '${sig:-?}'); BIOS nao vai iniciar"
    fi

    # --- UEFI: GRUB standalone -----------------------------------------
    rootfs_do mkdir -p "$esp/EFI/BOOT"
    # grub.cfg escrito em temp e copiado: a ESP esta' montada a partir de uma
    # particao do loop (root-owned), entao um `cat >` direto falharia sem sudo.
    local grubcfg
    grubcfg=$(mktemp)
    cat > "$grubcfg" <<'EOF'
set default=0
set timeout=3

menuentry "James-assistant (Alpine)" {
    search --no-floppy --label JAMESROOT --set root
    linux /boot/vmlinuz-lts root=LABEL=JAMESROOT rootfstype=ext4 rootwait rw quiet console=tty0 console=ttyS0,115200n8
    initrd /boot/initramfs-lts
}
EOF
    rootfs_do cp "$grubcfg" "$esp/EFI/BOOT/grub.cfg"
    rootfs_do chmod 0644 "$esp/EFI/BOOT/grub.cfg"

    if command -v grub-mkstandalone >/dev/null 2>&1; then
        # grub-mkstandalone embute o grub.cfg: a ESP nao depende do modulo
        # de configuracao do firmware.
        # `--modules` e' obrigatorio: sem ele o binario standalone embute so'
        # o minimo e nao le' ext4 nem resolve `search --label`, resultando em
        # "no such device: JAMESROOT" e "file /boot/vmlinuz-lts not found".
        # `ext2` cobre ext2/ext3/ext4 no GRUB.
        as_root grub-mkstandalone \
            --format=x86_64-efi \
            --output="$esp/EFI/BOOT/BOOTX64.EFI" \
            --locales="" --fonts="" \
            --modules="part_msdos part_gpt ext2 normal linux search search_label echo test configfile" \
            "boot/grub/grub.cfg=$grubcfg" \
            || warn "grub-mkstandalone falhou; UEFI nao suportado nesta imagem"
    else
        warn "grub-mkstandalone ausente (pacote grub-efi-amd64-bin)"
    fi

    rm -f "$grubcfg"
    sync
}

# ---------------------------------------------------------------------------
# relatorio
# ---------------------------------------------------------------------------

report_success() {
    echo
    echo "============================================================"
    echo " imagem pronta"
    echo "============================================================"
    printf ' base      : %s\n' "$BASE"
    printf ' perfil    : %s\n' "$PROFILE"
    printf ' libc      : %s\n' "$( [ "$BASE" = alpine ] && echo musl || echo glibc )"
    printf ' arquivo   : %s\n' "$OUTPUT"
    if [ "$DRY_RUN" -eq 0 ] && [ -f "$OUTPUT" ]; then
        printf ' tamanho   : %s\n' "$(du -h "$OUTPUT" | cut -f1)"
    fi
    printf ' modelo    : %s\n' "$( [ -n "$INCLUDE_MODEL" ] && echo "$INCLUDE_MODEL" || echo "nao embutido" )"
    echo
    echo " gravar no pendrive:"
    printf '   sudo dd if=%s of=/dev/sdX bs=8M status=progress oflag=sync\n' "$OUTPUT"
    echo
    if [ "$BASE" = "alpine" ]; then
        echo " Alpine usa musl: o llama-server e o detector de palavra-gatilho"
        echo " do repositorio (packages/) ja' sao builds musl verificados."
        echo " A VOZ (Kokoro) NAO roda aqui: o onnxruntime so' e' publicado"
        echo " para glibc. Sem voz, o assistente responde por texto e painel."
        echo " Para ter voz, use a imagem Ubuntu."
    else
        echo " Ubuntu (glibc): o llama-server, o detector e a VOZ (Kokoro)"
        echo " funcionam. E' a imagem com todos os componentes."
    fi
    echo "============================================================"
}

# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

main() {
    parse_args "$@"
    validate_args
    preflight

    case "$BASE" in
        ubuntu) build_ubuntu ;;
        alpine) build_alpine ;;
    esac
}

main "$@"
