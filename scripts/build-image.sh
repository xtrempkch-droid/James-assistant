#!/usr/bin/env bash
# Constroi uma imagem de instalacao em massa (pendrive) do James-assistant.
#
# Uso:
#   scripts/build-image.sh --base debian --profile gpu-simples \
#       --output out/james-assistant-debian-gpu-simples.img \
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
# debian  -> live-build. E' o unico caminho que produz a ISO com o instalador
#            debian-installer + preseed, ou seja, "instalacao em massa" de
#            verdade: boot pelo pendrive, d-i particiona o disco e instala.
#            squashfs+zstd, iso-hybrid (grava em pendrive E abre em VM).
#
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
# em WORK_DIR para a base debian/ubuntu com modelo embutido.

# -E (errtrace) e' obrigatorio: sem ele o trap ERR NAO e' herdado por
# funcoes, e este script e' inteiro funcoes. Sem -E o trap nunca dispara e
# uma falha sai como mensagem crua do comando, sem linha.
set -euEo pipefail

readonly SCRIPT_VERSION="1.0.0"
SELF_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly SELF_DIR
DEFAULT_WORKSPACE="$(cd -- "$SELF_DIR/.." && pwd -P)"
readonly DEFAULT_WORKSPACE

readonly VALID_BASES="debian alpine ubuntu"
readonly VALID_PROFILES="cpu-only gpu-simples multi-gpu gpu-fallback experimental-offload"
readonly MIN_FREE_GB=25

# Debian/Ubuntu: base do sistema. Alpine: versao do minirootfs.
readonly DEBIAN_SUITE="bookworm"
readonly UBUNTU_SUITE="noble"
readonly ALPINE_BRANCH="v3.20"
readonly ALPINE_MIRROR="https://dl-cdn.alpinelinux.org/alpine"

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
# auto = decide sozinho (ver build_in_container); yes = forca; no = nunca.
CONTAINER="auto"
# Marcador de que ja' estamos dentro do container de build.
IN_CONTAINER=0
[ "${JAMES_BUILD_CONTAINER:-0}" = "1" ] && IN_CONTAINER=1
KEEP_WORK=0

SUDO=""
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

# Falha de build (nao de uso): sai 3, conforme a tabela do cabecalho. Usado
# quando o comando estava correto mas o build nao pode continuar (hash errado,
# download falhou, kernel ausente). O operador investiga de forma diferente de
# um erro de digitacao em --base/--profile.
fail_build() { err "$*"; exit 3; }

usage() {
    cat <<'USAGE'
scripts/build-image.sh --base <debian|alpine|ubuntu> [opcoes]

Obrigatorio:
  --base <nome>          debian (default do workflow), alpine ou ubuntu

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
            --container)
                CONTAINER="${2:-}"; shift 2 ;;
            --container=*)
                CONTAINER="${1#*=}"; shift ;;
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
        lb)              echo "live-build (Debian/Ubuntu)" ;;
        debootstrap)     echo "debootstrap" ;;
        mksquashfs)      echo "squashfs-tools" ;;
        xorriso)         echo "xorriso" ;;
        grub-mkrescue)   echo "grub-common grub-pc-bin grub-efi-amd64-bin" ;;
        mkfs.vfat)       echo "dosfstools" ;;
        mmd)             echo "mtools" ;;
        extlinux)        echo "extlinux syslinux-common" ;;
        sgdisk|parted)   echo "gdisk / parted" ;;
        losetup)         echo "util-linux" ;;
        curl)            echo "curl" ;;
        rsync)           echo "rsync" ;;
        *)               echo "$1" ;;
    esac
}

# Pacotes que o build Debian precisa DENTRO do container. Ficam aqui, junto da
# logica, e nao no workflow: mudar a receita do build nao deve exigir editar YAML.
# cpio/bzip2/file/wget/xz-utils sao apenas *Recommends* do live-build, e o
# container instala com --no-install-recommends (a imagem final agradece). Sem
# eles o build para no meio, sempre com a mesma cara:
#
#   /usr/lib/live/build/installer_debian-installer: 770: cpio: not found
#   E: An unexpected failure occurred, exiting...
#
# Por isso ficam na lista explicita: o que o build DEPENDE nao pode ser
# consequencia de uma recomendacao.
readonly DEBIAN_BUILD_PACKAGES="live-build debootstrap squashfs-tools xorriso \
mtools dosfstools rsync grub-pc-bin grub-efi-amd64-bin grub-common \
syslinux syslinux-common extlinux isolinux debian-archive-keyring ca-certificates \
cpio bzip2 file wget xz-utils apt-utils"

# Fixado por digest de proposito: uma tag `bookworm` muda quando o Debian
# publica point release, e o live-build de dentro muda junto. Um build que
# precisa ser reproduzivel nao pode trocar de ferramenta sozinho.
readonly DEBIAN_BUILD_IMAGE="debian@sha256:1d04200c2ece1d4d75a2a6f8e11ebce7d86a2ae28b34bb2c9cbb3ee9f4953e75"

# O `lb` instalado e' comprovadamente o do Debian?
#
# Importa porque a imagem gerada e' Debian. O fork do Ubuntu carrega nomes de
# pacote do Ubuntu no instalador (`linux-generic`) e, no ramo nao-Ubuntu, um
# kernel que nao existe desde o wheezy (`linux-image-2.6-amd64`). Medido no CI:
#
#   E: Unable to locate package linux-generic
#
# A resposta e' "sim" so' quando achamos o script do instalador E ele nao cita
# `linux-generic`. Na duvida (arquivo ausente, layout desconhecido) a resposta
# e' "nao", e o build vai para o container: la' o resultado e' sempre correto,
# enquanto o caminho nativo pode estar usando o fork sem avisar.
live_build_is_debian() {
    local script found=0
    # O nome do arquivo mudou entre as versoes: `lb_binary_*` ate' 1:20190311,
    # `installer_*`/`binary_*` depois. Procurar so' um nome daria "nao e' o
    # fork" justamente onde ele esta'.
    for script in /usr/lib/live/build/installer_debian-installer \
                  /usr/lib/live/build/lb_binary_debian-installer; do
        [ -f "$script" ] || continue
        found=1
        grep -q "linux-generic" "$script" && return 1
    done
    [ "$found" -eq 1 ]
}

# Construir Debian com o live-build do Debian.
#
# No runner Ubuntu (e em qualquer host que nao seja Debian) o live-build
# disponivel e' o fork do Ubuntu, e ele nao produz uma ISO Debian: dois defeitos
# encontrados em sequencia no CI, ambos vindos dai' -- os espelhos herdados de
# /etc/live/build.conf e o `linux-generic` do instalador. Dava' para continuar
# remendando nome por nome, mas cada remendo depende de detalhe interno do fork.
#
# A solucao e' usar o live-build certo: o proprio Debian, dentro de
# `debian:bookworm`. Assim o build deixa de depender da distribuicao da maquina
# que o executa -- que e' o que o CI deveria ter desde o inicio.
#
# Retorno: 0 = o build rodou (e deu certo) no container; 1 = nao se aplica,
# siga nativo; 2 = --dry-run, so' mostrou o comando. Falha do container sai
# com `exit`, para nao cair no caminho nativo depois de um build quebrado.
build_in_container() {
    case "$CONTAINER" in
        no) return 1 ;;
        auto|yes) ;;
        *) die "--container aceita auto, yes ou no (recebido: '$CONTAINER')" ;;
    esac
    [ "$IN_CONTAINER" -eq 0 ] || return 1
    [ "$BASE" = "debian" ] || return 1

    # Num host Debian de verdade o live-build nativo e' o correto; o container
    # entra quando o `lb` presente e' o fork do Ubuntu, esta' ausente, ou nao
    # da' para identificar.
    if [ "$CONTAINER" = "auto" ] && command -v lb >/dev/null 2>&1 \
       && live_build_is_debian; then
        log "live-build do Debian confirmado no host; build nativo"
        return 1
    fi

    command -v docker >/dev/null 2>&1 || {
        if [ "$CONTAINER" = "yes" ] || [ "$DRY_RUN" -eq 0 ]; then
            err "--base debian precisa do live-build do Debian."
            err "Esta maquina tem o fork do Ubuntu (ou nenhum), que nao gera"
            err "uma ISO Debian: ele pede 'linux-generic' do instalador."
            err "Instale docker, ou rode dentro de um container debian:bookworm."
            exit 2
        fi
        return 1
    }

    local workspace work out
    workspace="$(cd "$WORKSPACE" && pwd -P)"
    work="$WORK_DIR"
    [ -n "$work" ] || work="$(mktemp -d "${TMPDIR:-/tmp}/james-image.XXXXXX")"
    mkdir -p "$work"
    work="$(cd "$work" && pwd -P)"

    # O container escreve em /workspace/out; o host ve' o mesmo diretorio.
    case "$OUTPUT" in
        /*) out="$OUTPUT" ;;
        *)  out="$workspace/$OUTPUT" ;;
    esac
    local outdir
    outdir="$(dirname "$out")"
    mkdir -p "$outdir"

    local cache="${CACHE_DIR:-$work/cache}"
    mkdir -p "$cache"
    cache="$(cd "$cache" && pwd -P)"

    # --privileged e /dev: o live-build usa losetup e bind mounts para montar a
    # iso-hybrid. Sem isso o estagio binary falha com "Operation not permitted".
    local docker_args=(
        --rm --privileged
        -e "JAMES_BUILD_CONTAINER=1"
        -v "$workspace:/workspace"
        -v "$work:/work"
        -v "$cache:/cache"
        -v /dev:/dev
        -w /workspace
    )

    local inner=(./scripts/build-image.sh
                 --base debian --profile "$PROFILE"
                 --workspace /workspace
                 --work-dir /work
                 --cache-dir /cache
                 --container no
                 --output "/workspace/${out#"$workspace/"}")
    [ "$DRY_RUN" -eq 1 ] && inner+=(--dry-run)
    [ "$KEEP_WORK" -eq 1 ] && inner+=(--keep-work)

    log "construindo Debian dentro de $DEBIAN_BUILD_IMAGE"
    log "  workspace : $workspace"
    log "  work-dir  : $work"
    log "  cache     : $cache"

    local quoted_inner
    quoted_inner=$(printf '%q ' "${inner[@]}")
    local script="set -euo pipefail
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
    $DEBIAN_BUILD_PACKAGES
exec $quoted_inner"

    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] docker run %s %s bash -c %q\n' \
            "${docker_args[*]}" "$DEBIAN_BUILD_IMAGE" "$script"
        return 2
    fi

    local rc=0
    docker run "${docker_args[@]}" "$DEBIAN_BUILD_IMAGE" bash -c "$script" || rc=$?
    if [ "$rc" -ne 0 ]; then
        err "o build dentro do container falhou (rc=$rc)"
        exit "$rc"
    fi
    return 0
}

check_tools() {
    local missing=() c
    local common="mksquashfs xorriso losetup rsync"

    case "$BASE" in
        debian)  local need="$common lb debootstrap grub-mkrescue" ;;
        ubuntu)  local need="$common debootstrap grub-mkrescue mkfs.vfat" ;;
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
        # debian/ubuntu) falhariam por permissao.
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

random_password() {
    # 16 chars de [A-Za-z0-9]: base64 sem os caracteres que quebram shell.
    local pw
    pw=$(head -c 64 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 16)
    [ ${#pw} -eq 16 ] || pw="hub$(date +%s | tail -c 9)"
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

write_credentials() {
    local outdir="$1" password="$2"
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

    if [ "$BASE" = "debian" ]; then
        como_logar="No instalador (opcao \"Start installer\") voce escolhe a senha do
usuario hub. Na sessao LIVE a senha e' a desta pagina."
    else
        como_logar="A maquina inicia sozinha, sem menu. No console aparece \"login:\":
digite o usuario e a senha abaixo. Por SSH, use o mesmo par."
    fi

    cat > "$credtmp" <<EOF
James-assistant - credenciais da imagem
Gerado em $(date -u +%Y-%m-%dT%H:%M:%SZ)
Base: $BASE   Perfil: $PROFILE

Usuario: hub
Senha:   $password

$como_logar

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
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] chroot %s %s -c %q\n' "$rootfs" "$shell" "$cmd"
    else
        if [ -n "$SUDO" ]; then
            sudo chroot "$rootfs" /usr/bin/env -i \
                PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
                HOME=/root TERM=dumb DEBIAN_FRONTEND=noninteractive \
                "$shell" -c "$cmd"
        else
            chroot "$rootfs" /usr/bin/env -i \
                PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
                HOME=/root TERM=dumb DEBIAN_FRONTEND=noninteractive \
                "$shell" -c "$cmd"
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

# ---------------------------------------------------------------------------
# DEBIAN - live-build com instalador d-i + preseed
# ---------------------------------------------------------------------------

write_preseed() {
    local file="$1" password="$2"

    cat > "$file" <<PRESEED
# Preseed do debian-installer para as imagens em massa do James-assistant.
# Gerado por scripts/build-image.sh - nao editar a mao.

# --- Localizacao -----------------------------------------------------------
d-i debian-installer/locale string pt_BR.UTF-8
d-i keyboard-configuration/xkb-keymap select br
d-i keyboard-configuration/layoutcode string br
d-i time/zone string America/Sao_Paulo

# --- Rede ------------------------------------------------------------------
# DHCP: a imagem roda em redes diferentes e IP fixo nao generaliza.
d-i netcfg/choose_interface select auto
d-i netcfg/get_hostname string james
d-i netcfg/get_domain string local

# --- Espelho ---------------------------------------------------------------
# Nao usado no modo live (a instalacao vem da propria ISO), mas o d-i exige
# um valor para nao abortar.
d-i mirror/country string manual
d-i mirror/http/hostname string deb.debian.org
d-i mirror/http/directory string /debian
d-i mirror/http/proxy string

# --- Relogio ---------------------------------------------------------------
d-i clock-setup/utc boolean true
d-i clock-setup/ntp boolean true

# --- Particionamento -------------------------------------------------------
# Disco inteiro, um esquema simples. Sem LVM: o objetivo e' clonar rapido,
# nao gerenciar volumes. Quem precisa de LVM edita o preseed.
d-i partman-auto/method string regular
d-i partman-auto/choose_recipe select atomic
d-i partman-auto/disk string /dev/sda
d-i partman-lvm/device_remove_lvm boolean true
d-i partman-md/device_remove_md boolean true
d-i partman/choose_partition select finish
d-i partman/confirm_write_new_label boolean true
d-i partman/confirm boolean true
d-i partman/confirm_nooverwrite boolean true

# --- Contas ----------------------------------------------------------------
# root sem senha: acesso so' por sudo a partir de hub.
d-i passwd/root-login boolean false
d-i passwd/make-user boolean true
d-i passwd/user-fullname string Hub
d-i passwd/username string hub
d-i passwd/user-password password ${password}
d-i passwd/user-password-again password ${password}
d-i user-setup/encrypt-home boolean false
d-i user-setup/allow-password-weak boolean true

# --- Pacotes ---------------------------------------------------------------
d-i pkgsel/include string openssh-server python3 sqlite3 sudo
d-i pkgsel/upgrade select none
d-i pkgsel/update-policy select none
popularity-contest popularity-contest/participate boolean false

# --- Boot ------------------------------------------------------------------
d-i grub-installer/only_debian boolean true
d-i grub-installer/with_other_os boolean true
d-i grub-installer/bootdev string default
d-i finish-install/reboot_in_progress note

# --- Pos-instalacao --------------------------------------------------------
# A copia do repositorio ja' esta no sistema instalado, porque veio em
# config/includes.chroot. Nada e' baixado da rede: o requisito e' 100% offline.
#
# Uma unica linha de proposito: o debconf trata "\" no fim da linha como
# continuacao e os espacos da indentacao entrariam no valor do campo.
d-i preseed/late_command string in-target bash -c "cd /opt/james-assistant && bash ./install.sh --non-interactive --profile ${PROFILE}" ; in-target passwd -l root ; in-target bash -c "printf 'hub ALL=(ALL) NOPASSWD:ALL\n' > /etc/sudoers.d/90-hub" ; in-target chmod 0440 /etc/sudoers.d/90-hub
PRESEED
    chmod 0644 "$file"
    log "preseed escrito: $file"
}

build_debian() {
    local work="$WORK_DIR/debian"
    local lbdir="$work/live-build"
    local outdir
    outdir=$(dirname "$OUTPUT")
    rootfs_do mkdir -p "$outdir" "$lbdir"

    local password
    password=$(random_password)

    # config/includes.chroot vai para dentro do squashfs E para o sistema
    # instalado. E' assim que o install.sh chega ao alvo sem rede.
    stage_repo "$lbdir/config/includes.chroot/opt/james-assistant"
    stage_model "$lbdir/config/includes.chroot"

    # O caminho LIVE e o caminho INSTALADOR usam o mesmo rootfs, mas so' o
    # instalador roda o postinst do preseed. Sem este hook, quem der boot no
    # "Live system" acha o repositorio em /opt/james-assistant e nada mais:
    # sem /config, sem /memoria, sem servicos habilitados, sem Hub escutando.
    #
    # config/hooks/normal/*.hook.chroot roda dentro do chroot do live-build,
    # antes de gerar o squashfs. Ordem alfabetica importa: este hook roda
    # depois de o apt ter instalado os pacotes da lista.
    if [ "$DRY_RUN" -eq 0 ]; then
        rootfs_do mkdir -p "$lbdir/config/hooks/normal" "$lbdir/config/package-lists"
        local hook
        hook=$(mktemp)
        cat > "$hook" <<'HOOK'
#!/bin/sh
# Gerado por scripts/build-image.sh - roda dentro do chroot do live-build.
# Instala o James-assistant no sistema LIVE (o preseed cobre o instalado).
if [ -x /opt/james-assistant/install.sh ]; then
    cd /opt/james-assistant
    # `bash`, NAO `sh`: install.sh usa `set -Eeuo pipefail`, e o dash (sh no
    # Debian) nao conhece `pipefail` -- aborta na linha 30 com "Illegal
    # option -o pipefail". O erro era engolido pelo hook e a ISO saia sem o
    # Hub, com o log dizendo apenas "Executing hook".
    #
    # Sem `set -e`: uma falha do install.sh nao deve abortar a ISO inteira,
    # mas o motivo precisa aparecer no log do lb build.
    bash -x ./install.sh --non-interactive --profile __PROFILE__ \
        || echo "AVISO: install.sh falhou (rc=$?); a imagem live seguira' sem o Hub" >&2
    # O drop-in de afinidade foi calculado no host de build. Remover deixa o
    # james-affinity.service resolver no hardware real do primeiro boot.
    find /etc/systemd/system -maxdepth 2 -name '10-affinity.conf' -delete 2>/dev/null || true
    find /etc/systemd/system -maxdepth 1 -type d -name '*.service.d' -empty -delete 2>/dev/null || true
else
    echo "install.sh ausente em /opt/james-assistant" >&2
fi
HOOK
        # O perfil vem da invocacao, nao do texto do hook.
        sed -i "s/__PROFILE__/${PROFILE}/g" "$hook"
        rootfs_do cp "$hook" "$lbdir/config/hooks/normal/0100-james-install.hook.chroot"
        rootfs_do chmod 0755 "$lbdir/config/hooks/normal/0100-james-install.hook.chroot"
        rm -f "$hook"

        # install.sh instala python3 pelo apt se faltar, mas o chroot do
        # live-build pode estar sem rede no momento do hook. Declarar os
        # pacotes aqui e' o que garante que eles existam.
        local plist
        plist=$(mktemp)
        cat > "$plist" <<'PKGS'
python3
sqlite3
sudo
PKGS
        rootfs_do cp "$plist" "$lbdir/config/package-lists/james.list.chroot"
        rm -f "$plist"
        log "hook de instalacao do live e lista de pacotes prontos"
    fi

    rootfs_do mkdir -p "$lbdir/config/preseed"
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] escreveria preseed em %s\n' "$lbdir/config/preseed/preseed.cfg"
    else
        local preseed_tmp
        preseed_tmp=$(mktemp)
        write_preseed "$preseed_tmp" "$password"
        # cp/chmod separados do write_preseed: o lbdir pode ser root-owned
        # (o `lb config` cria como root quando o build roda com sudo).
        as_root cp "$preseed_tmp" "$lbdir/config/preseed/preseed.cfg"
        as_root chmod 0644 "$lbdir/config/preseed/preseed.cfg"
        rm -f "$preseed_tmp"
    fi

    # Cache entre execucoes: reaproveita os .deb ja' baixados.
    local lb_cache_args=()
    if [ -n "$CACHE_DIR" ]; then
        run mkdir -p "$CACHE_DIR/lb"
        LB_CACHE_DIR="$CACHE_DIR/lb"
        export LB_CACHE_DIR
        lb_cache_args=(--cache true --cache-packages true)
    fi

    # `lb config` valida cada opcao: uma flag inexistente aborta o build com
    # mensagem util, mas so' depois de minutos de bootstrap. Por isso as
    # opcionais sao testadas com --help antes.
    lb_supports() {
        lb config --help 2>/dev/null | grep -q -- "$1"
    }

    # O live-build gera isolinux.cfg com `timeout 0`, que no syslinux significa
    # ESPERAR PARA SEMPRE por uma tecla. Num pendrive de instalacao em massa
    # isso trava a maquina no menu ate alguem apertar Enter -- e num servidor
    # headless nao ha' teclado nem tela.
    #
    # Tambem falta o console serial: sem `SERIAL`/`console`, o menu so' existe
    # na VGA e o operador que acessa por IPMI/serial nao ve' nada.
    #
    # config/bootloaders/isolinux/ tem precedencia sobre o que o live-build
    # gera, entao basta escrever o arquivo antes do lb build.
    if [ "$DRY_RUN" -eq 0 ]; then
        rootfs_do mkdir -p "$lbdir/config/bootloaders/isolinux"
        local isocfg
        isocfg=$(mktemp)
        cat > "$isocfg" <<'ISOLINUX'
# Gerado por scripts/build-image.sh.
# console 0 + SERIAL: espelha o menu na serial para maquinas sem video.
serial 0 115200
console 0
prompt 0
# 50 = 5 s. O suficiente para escolher o instalador, curto o bastante para
# nao travar um servidor headless esperando uma tecla que ninguem vai apertar.
timeout 50
default vesamenu.c32
include menu.cfg
ISOLINUX
        rootfs_do cp "$isocfg" "$lbdir/config/bootloaders/isolinux/isolinux.cfg"
        rm -f "$isocfg"
        log "isolinux.cfg: timeout 5 s + console serial"
    fi

    local config_args=(
        --distribution "$DEBIAN_SUITE"
        --architecture amd64
        --binary-image iso-hybrid
        --debian-installer live
        --archive-areas "main contrib non-free-firmware"
        --bootappend-live "boot=live components noswap splash console=tty0 console=ttyS0,115200n8"
        --apt-indices false
        --apt-recommends false
        --memtest none
    )

    # Espelhos EXPLICITOS. Sem isto o `lb config` herda o que estiver em
    # /etc/live/build.conf da maquina de build -- e no runner do GitHub, que e'
    # Ubuntu, esse arquivo aponta para archive.ubuntu.com. O resultado medido no
    # CI foi:
    #
    #   P: Updating config tree for a ubuntu/amd64 system
    #   E: Failed getting release file
    #      http://archive.ubuntu.com/ubuntu/dists/bookworm/Release
    #
    # Ou seja: procurava o codinome do Debian no espelho do Ubuntu, e nada
    # nunca era baixado. Um build reproduzivel nao pode depender da config da
    # maquina que o executa.
    local debian_mirror="http://deb.debian.org/debian"
    local debian_security="http://deb.debian.org/debian-security"
    if lb_supports "--parent-distribution"; then
        config_args+=(--parent-distribution "$DEBIAN_SUITE")
    fi
    local mirror_flag
    for mirror_flag in mirror-bootstrap mirror-chroot mirror-binary; do
        lb_supports "--$mirror_flag" && config_args+=("--$mirror_flag" "$debian_mirror")
    done
    for mirror_flag in mirror-chroot-security mirror-binary-security; do
        lb_supports "--$mirror_flag" && config_args+=("--$mirror_flag" "$debian_security")
    done
    for mirror_flag in parent-mirror-bootstrap parent-mirror-chroot parent-mirror-binary; do
        lb_supports "--$mirror_flag" && config_args+=("--$mirror_flag" "$debian_mirror")
    done
    # Sem o chaveiro do Debian o debootstrap avisa "Cannot check Release
    # signature" e segue sem verificar -- aceitavel, mas nao deveria acontecer
    # num build que vai virar imagem distribuida.
    lb_supports "--keyring-packages" && \
        config_args+=(--keyring-packages debian-archive-keyring)

    [ ${#lb_cache_args[@]} -gt 0 ] && config_args+=("${lb_cache_args[@]}")
    lb_supports "--chroot-filesystem" && config_args+=(--chroot-filesystem squashfs)
    lb_supports "--chroot-squashfs-compression-type" && \
        config_args+=(--chroot-squashfs-compression-type zstd)

    log "lb config em $lbdir"
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] (cd %s && lb config' "$lbdir"
        printf ' %q' "${config_args[@]}"
        printf ')\n'
        printf '[dry-run] (cd %s && lb build)\n' "$lbdir"
    else
        # `lb config` roda como ROOT: ele reescreve config/* e cria
        # config/common, config/bootstrap etc. Como usuario comum falha com
        # "cannot create config/common: Permission denied" depois de todos os
        # arquivos ja' terem sido preparados -- o que parece um erro de
        # conteudo, nao de permissao.
        if [ -n "$SUDO" ]; then
            ( cd "$lbdir" && sudo lb config "${config_args[@]}" )
        else
            ( cd "$lbdir" && lb config "${config_args[@]}" )
        fi
        log "lb build (pode levar 20-40 min)"
        ( cd "$lbdir" && as_root lb build )
    fi

    finalize_iso "$lbdir" "$outdir" "$password"
}

# Devolve o caminho da primeira ISO encontrada em ``$1`` (vazio se nenhuma).
# Roda com sudo quando necessario: a arvore do lbdir pertence a root.
as_root_list_iso() {
    local dir="$1"
    local found=""
    if [ -n "$SUDO" ]; then
        found=$(sudo find "$dir" -maxdepth 3 -type f \
                    \( -name '*.iso' -o -name '*.hybrid.iso' \) 2>/dev/null | head -1)
    else
        found=$(find "$dir" -maxdepth 3 -type f \
                    \( -name '*.iso' -o -name '*.hybrid.iso' \) 2>/dev/null | head -1)
    fi
    printf '%s' "$found"
}

# Escreve o .sha256 ao lado da imagem. Usa temp + as_root porque $outdir
# pode ser root-owned; um redirecionamento direto falha depois que a imagem
# ja' esta' pronta, o que e' o pior momento possivel para abortar.
write_sha256() {
    local outdir="$1" target="$2"
    [ "$DRY_RUN" -eq 1 ] && return 0
    local name tmpsum
    name=$(basename "$target")
    tmpsum=$(mktemp)
    ( cd "$outdir" && sha256sum "$name" ) > "$tmpsum" 2>/dev/null \
        || { rm -f "$tmpsum"; warn "nao consegui calcular o sha256 de $name"; return 0; }
    as_root cp "$tmpsum" "$outdir/$name.sha256"
    rm -f "$tmpsum"
}

# Instala scripts/growroot.sh + init script do openrc numa imagem Alpine.
#
# A imagem distribuida tem 4 GB. Gravada num disco de 120 GB, 116 GB ficam
# inuteis ate' alguem rodar sfdisk + resize2fs na mao. Numa maquina offline
# (o caso normal deste projeto) nao da' para instalar essas ferramentas
# depois, e o operador leigo nao sabe que o problema existe.
#
# Roda em `boot`, nao em `sysinit`: em sysinit o / ainda esta' montado
# somente-leitura em alguns setups, e resize2fs precisa de rw.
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

# Define a senha do usuario hub e libera acesso administrativo numa imagem
# ALPINE/UBUNTU (no Debian o preseed cuida disso).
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
#   - bloqueia login de root por senha, como no Debian (acesso so' via hub)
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

# Localiza a ISO produzida e move para --output.
finalize_iso() {
    local search_dir="$1" outdir="$2" password="$3"
    local iso=""

    if [ "$DRY_RUN" -eq 0 ]; then
        # as_root no find: a arvore do lbdir e' root-owned, e um `find` como
        # usuario comum falha em "Permission denied" nos subdiretorios. Com
        # `set -e` + pipefail a falha do find (dentro de $(...)) aborta o
        # script com a mensagem do head, nao a do find -- por isso o erro
        # aparecia como "falhou na linha N: head -1".
        iso=$(as_root_list_iso "$search_dir") || iso=""
        [ -n "$iso" ] || fail_build "nenhuma ISO encontrada em $search_dir"

        log "imagem: $iso ($(du -h "$iso" | cut -f1))"
        # as_root: a ISO foi gerada por root (lb build) e o destino pode estar
        # no diretorio de trabalho do usuario; cp de arquivo root-owned e'
        # legivel, mas o go+rx do diretorio de origem pode nao estar.
        as_root cp "$iso" "$OUTPUT"
        write_sha256 "$outdir" "$OUTPUT"
    fi

    write_credentials "$outdir" "$password"
    report_success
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
    rootfs_do mkdir -p "$rootfs"

    local password
    password=$(random_password)

    local debootstrap_args=(--arch=amd64 --variant=minbase)
    if [ -n "$CACHE_DIR" ]; then
        # O debootstrap NAO cria o diretorio de cache: ele aborta com
        # "E: <dir>: No such directory" antes de baixar o primeiro pacote.
        # O caminho Debian nao tinha o problema porque o live-build cria os
        # caches dele sozinho; aqui somos nos.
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

    chroot_exec "$rootfs" "apt-get update -qq"
    # casper, NAO live-boot: live-boot e live-boot-initramfs-tools sao pacotes
    # do Debian e nao existem no Ubuntu (o apt falha com "Unable to locate
    # package live-boot"). O equivalente no Ubuntu e' casper, que tambem
    # instala os hooks de initramfs. python3-venv foi removido: o Hub e'
    # Python stdlib puro e nao cria venv.
    #
    # linux-image-generic e' o kernel: o debootstrap minbase nao traz nenhum,
    # e sem vmlinuz a ISO nao tem o que iniciar (o script aborta logo depois
    # com "kernel nao encontrado em .../boot").
    chroot_exec "$rootfs" "apt-get install -y --no-install-recommends \
        ca-certificates casper curl dbus initramfs-tools \
        linux-image-generic locales openssh-server python3 rsync sqlite3 \
        sudo systemd systemd-sysv tzdata"

    stage_repo "$rootfs/opt/james-assistant"
    stage_model "$rootfs"
    run_install_in_chroot "$rootfs"
    purge_affinity_dropins "$rootfs"
    set_image_accounts "$rootfs" "$password"
    # Depois do install.sh: ele nao mexe em systemd-networkd, mas o rootfs
    # precisa existir primeiro.
    write_live_network "$rootfs"

    # O initramfs precisa dos hooks do live-boot, senao a ISO nao acha o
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
            || fail_build "initramfs nao encontrado para $kver (falta live-boot?)"
        log "kernel $kver"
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

# Configure a rede do sistema LIVE (Debian e Ubuntu).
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

# Monta a arvore e chama grub-mkrescue. Usado por Ubuntu (e poderia ser
# usado por Debian se o instalador nao fosse necessario).
make_live_iso() {
    local work="$1" rootfs="$2" outdir="$3" password="$4"
    local isodir="$work/isodir"
    local volid
    volid="JAMES_${BASE^^}_$(date -u +%Y%m%d%H%M)"

    # Layout de boot por base. O caminho NAO e' cosmetico: cada hook de
    # initramfs procura o squashfs num diretorio fixo.
    #   Debian  (live-boot -> boot=live)   : /live/vmlinuz, /live/initrd.img,
    #                                        /live/filesystem.squashfs
    #   Ubuntu  (casper   -> boot=casper)  : /casper/vmlinuz, /casper/initrd,
    #                                        /casper/filesystem.squashfs
    # Com o layout errado o boot para em "Unable to find a medium containing
    # a live file system" e cai no prompt do netboot, sem mencionar squashfs.
    local livedir="live"
    [ "$BASE" = "ubuntu" ] && livedir="casper"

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

    # O initrd e' initrd.img no Debian e initrd no Ubuntu (nome do arquivo
    # que o casper espera encontrar).
    local initrd_name="initrd.img"
    [ "$BASE" = "ubuntu" ] && initrd_name="initrd"

    rootfs_do cp "$vmlinuz" "$isodir/$livedir/vmlinuz"
    rootfs_do cp "$initrd" "$isodir/$livedir/$initrd_name"
    rootfs_do cp "$work/filesystem.squashfs" "$isodir/$livedir/filesystem.squashfs"

    local isoinfo
    isoinfo=$(mktemp)
    printf 'James-assistant %s %s %s\n' "$BASE" "$PROFILE" "$(date -u +%Y-%m-%d)" > "$isoinfo"
    rootfs_do cp "$isoinfo" "$isodir/.disk/info"
    rm -f "$isoinfo"

    # casper-md5check (Ubuntu) confere os hashes da midia no boot. O caminho
    # exato importa: a unit roda
    #   /usr/lib/casper/casper-md5check /cdrom /cdrom/md5sum.txt
    # ou seja, espera `md5sum.txt` na RAIZ da ISO. Debian nao usa casper, mas
    # o arquivo e' inofensivo e a ISO oficial tambem o traz.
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
    # boot=live e' do live-boot (Debian), boot=casper e' do casper (Ubuntu).
    # Trocar os dois produz um initramfs que nao acha o squashfs e cai no
    # shell de emergencia, sem mensagem que aponte a causa.
    local live_mode="live"
    [ "$BASE" = "ubuntu" ] && live_mode="casper"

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
    linux  /live/vmlinuz boot=live components console=ttyS0,115200 systemd.unit=rescue.target
    initrd /live/initrd.img
}
EOF
    rootfs_do cp "$isogrub" "$isodir/boot/grub/grub.cfg"
    rootfs_do chmod 0644 "$isodir/boot/grub/grub.cfg"
    rm -f "$isogrub"

    log "grub-mkrescue -> $OUTPUT"
    # O label do volume e' lido pelo live-boot para achar o squashfs, entao
    # -volid vai para o xorriso (depois de `--`), nao para o grub-mkrescue.
    as_root grub-mkrescue -o "$OUTPUT" "$isodir" -- -volid "$volid"

    [ -f "$OUTPUT" ] || die "grub-mkrescue nao produziu $OUTPUT"
    log "imagem: $(du -h "$OUTPUT" | cut -f1)"

        write_sha256 "$outdir" "$OUTPUT"
    write_credentials "$outdir" "$password"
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

    run_install_in_chroot "$rootfs"
    set_image_accounts "$rootfs" "$password"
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
        write_credentials "$outdir" "$password"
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
        echo " ATENCAO: Alpine usa musl. os binarios glibc (llama-server,"
        echo " kokoro-server, sherpa-onnx-wake) dependem do gcompat e podem"
        echo " falhar. Recompilar para musl e' o caminho definitivo."
    fi
    echo "============================================================"
}

# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

main() {
    parse_args "$@"
    validate_args

    # Antes do preflight: o preflight exige `lb`, e num host sem o live-build do
    # Debian a resposta certa e' entrar no container, nao reclamar da ausencia.
    local container_rc=0
    build_in_container || container_rc=$?
    case "$container_rc" in
        0|2) return 0 ;;   # 2 = --dry-run: so' mostrou o comando
    esac

    preflight

    case "$BASE" in
        debian) build_debian ;;
        ubuntu) build_ubuntu ;;
        alpine) build_alpine ;;
    esac
}

main "$@"
