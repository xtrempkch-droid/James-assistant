#!/usr/bin/env bash
# Constroi uma imagem de instalacao em massa (pendrive) do James-assistant.
#
# Uso:
#   scripts/build-image.sh --base debian --profile gpu-simples \
#       --output out/james-assistant-debian-gpu-simples.img \
#       [--include-model /caminho/model.gguf]
#
# Contrato exigido do install.sh (ainda NAO existe neste repositorio):
#   install.sh --non-interactive --profile <perfil>
#   install.sh --non-interactive --profile <perfil> --base alpine
# O script aborta com mensagem clara se install.sh nao estiver presente.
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
OUTPUT=""
WORKSPACE="$DEFAULT_WORKSPACE"
WORK_DIR=""
CACHE_DIR=""
IMAGE_SIZE_MB=""
DRY_RUN=0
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

    [ -d "$WORKSPACE" ] || die "--workspace nao e' diretorio: $WORKSPACE"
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
        mkdir -p "$WORK_DIR"
    fi
    [ -n "$CACHE_DIR" ] && mkdir -p "$CACHE_DIR"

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
    run mkdir -p "$dest"
    run rsync -a --delete \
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
    log "embutindo modelo $name em /models/"
    run mkdir -p "$chroot_root/models"
    run cp "$INCLUDE_MODEL" "$chroot_root/models/$name"
    run chmod 0644 "$chroot_root/models/$name"
}

write_credentials() {
    local outdir="$1" password="$2"
    local file="$outdir/credentials.txt"
    run mkdir -p "$outdir"
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] escreveria %s\n' "$file"
        return 0
    fi
    cat > "$file" <<EOF
James-assistant - credenciais da imagem
Gerado em $(date -u +%Y-%m-%dT%H:%M:%SZ)
Base: $BASE   Perfil: $PROFILE

Usuario: hub
Senha:   $password

Troque a senha no primeiro boot:
    passwd hub

Login de root por senha esta desabilitado. Acesso administrativo e' via:
    sudo -i  (usuario hub)
    ssh hub@<ip>  (com chave)
EOF
    chmod 0600 "$file"
    log "credenciais em $file"
}

# Executa um comando dentro de um rootfs, com os pseudo-filesystems montados.
chroot_exec() {
    local rootfs="$1"; shift
    # Marca onde comecam os mounts deste chroot: o desmonte no fim remove so'
    # estes. Sem isso, um chroot_exec chamado por build_alpine desmontaria a
    # particao raiz que o chamador montou.
    local first_mount=${#CLEANUP_MOUNTS[@]}

    run mkdir -p "$rootfs/dev" "$rootfs/dev/pts" "$rootfs/proc" "$rootfs/sys"
    mount_rw /dev  "$rootfs/dev"
    mount_rw /dev/pts "$rootfs/dev/pts" 2>/dev/null || true
    mount_rw_target /proc "$rootfs/proc"
    mount_rw_target /sys  "$rootfs/sys"

    # /etc/resolv.conf precisa existir para o apk/apt de dentro do chroot
    # (o arquivo e' substituido por bind mount, nao copiado).
    if [ -f /etc/resolv.conf ] && [ ! -f "$rootfs/etc/resolv.conf" ]; then
        run mkdir -p "$rootfs/etc"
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
d-i preseed/late_command string in-target bash -c "cd /opt/james-assistant && bash ./install.sh --non-interactive --profile ${PROFILE}" ; in-target systemctl enable model-watcher.service ; in-target systemctl enable hub.service ; in-target passwd -l root ; in-target bash -c "printf 'hub ALL=(ALL) NOPASSWD:ALL\n' > /etc/sudoers.d/90-hub" ; in-target chmod 0440 /etc/sudoers.d/90-hub
PRESEED
    chmod 0644 "$file"
    log "preseed escrito: $file"
}

build_debian() {
    local work="$WORK_DIR/debian"
    local lbdir="$work/live-build"
    local outdir
    outdir=$(dirname "$OUTPUT")
    run mkdir -p "$outdir" "$lbdir"

    local password
    password=$(random_password)

    # config/includes.chroot vai para dentro do squashfs E para o sistema
    # instalado. E' assim que o install.sh chega ao alvo sem rede.
    stage_repo "$lbdir/config/includes.chroot/opt/james-assistant"
    stage_model "$lbdir/config/includes.chroot"

    run mkdir -p "$lbdir/config/preseed"
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] escreveria preseed em %s\n' "$lbdir/config/preseed/preseed.cfg"
    else
        write_preseed "$lbdir/config/preseed/preseed.cfg" "$password"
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

    local config_args=(
        --distribution "$DEBIAN_SUITE"
        --architecture amd64
        --binary-image iso-hybrid
        --debian-installer live
        --archive-areas "main contrib non-free-firmware"
        --bootappend-live "boot=live components quiet splash console=tty0 console=ttyS0,115200n8"
        --apt-indices false
        --apt-recommends false
        --memtest none
    )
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
        ( cd "$lbdir" && lb config "${config_args[@]}" )
        log "lb build (pode levar 20-40 min)"
        ( cd "$lbdir" && as_root lb build )
    fi

    finalize_iso "$lbdir" "$outdir" "$password"
}

# Localiza a ISO produzida e move para --output.
finalize_iso() {
    local search_dir="$1" outdir="$2" password="$3"
    local iso=""

    if [ "$DRY_RUN" -eq 0 ]; then
        iso=$(find "$search_dir" -maxdepth 3 -type f \
                \( -name '*.iso' -o -name '*.hybrid.iso' \) 2>/dev/null | head -1)
        [ -n "$iso" ] || die "nenhuma ISO encontrada em $search_dir"

        log "imagem: $iso ($(du -h "$iso" | cut -f1))"
        run cp "$iso" "$OUTPUT"
        ( cd "$outdir" && sha256sum "$(basename "$OUTPUT")" > "$(basename "$OUTPUT").sha256" )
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
    run mkdir -p "$rootfs"

    local password
    password=$(random_password)

    local debootstrap_args=(--arch=amd64 --variant=minbase)
    [ -n "$CACHE_DIR" ] && debootstrap_args+=(--cache-dir="$CACHE_DIR/debootstrap")

    log "debootstrap $UBUNTU_SUITE (pode levar 5-10 min)"
    as_root debootstrap "${debootstrap_args[@]}" "$UBUNTU_SUITE" "$rootfs" \
        "http://archive.ubuntu.com/ubuntu/"

    # policy-rc.d: impede que servicos tentem subir durante o chroot (sem
    # systemd rodando, init scripts falham e quebram o apt).
    if [ "$DRY_RUN" -eq 0 ]; then
        printf '#!/bin/sh\nexit 101\n' > "$rootfs/usr/sbin/policy-rc.d"
        chmod 0755 "$rootfs/usr/sbin/policy-rc.d"
    fi

    chroot_exec "$rootfs" "apt-get update -qq"
    chroot_exec "$rootfs" "apt-get install -y --no-install-recommends \
        ca-certificates curl dbus initramfs-tools live-boot live-boot-initramfs-tools \
        locales openssh-server python3 python3-venv rsync sqlite3 sudo systemd systemd-sysv tzdata"

    stage_repo "$rootfs/opt/james-assistant"
    stage_model "$rootfs"
    run_install_in_chroot "$rootfs"

    # O initramfs precisa dos hooks do live-boot, senao a ISO nao acha o
    # squashfs. Rodar DEPOIS do install.sh: ele pode instalar kernel proprio.
    chroot_exec "$rootfs" "update-initramfs -u -k all || true"

    if [ "$DRY_RUN" -eq 0 ]; then
        rm -f "$rootfs/usr/sbin/policy-rc.d"
    fi

    # Falha cedo se o install.sh nao deixou kernel: o erro de make_live_iso
    # seria mais adiante e menos claro.
    if [ "$DRY_RUN" -eq 0 ]; then
        local kver
        kver=$(ls "$rootfs/boot" | sed -n 's/^vmlinuz-\(.*\)$/\1/p' | sort -V | tail -1)
        [ -n "$kver" ] || die "kernel nao encontrado em $rootfs/boot"
        [ -f "$rootfs/boot/initrd.img-$kver" ] \
            || die "initramfs nao encontrado para $kver (falta live-boot?)"
        log "kernel $kver"
    fi

    log "mksquashfs (zstd, pode levar 10 min)"
    as_root mksquashfs "$rootfs" "$work/filesystem.squashfs" \
        -comp zstd -b 1M -noappend -wildcards \
        -e 'proc/*' -e 'sys/*' -e 'dev/*' -e 'tmp/*' -e 'run/*' \
        -e 'var/cache/apt/*' -e 'var/lib/apt/lists/*'

    make_live_iso "$work" "$rootfs" "$outdir" "$password"
}

# Monta a arvore e chama grub-mkrescue. Usado por Ubuntu (e poderia ser
# usado por Debian se o instalador nao fosse necessario).
make_live_iso() {
    local work="$1" rootfs="$2" outdir="$3" password="$4"
    local isodir="$work/isodir"
    local volid
    volid="JAMES_${BASE^^}_$(date -u +%Y%m%d%H%M)"

    run mkdir -p "$isodir/live" "$isodir/boot/grub" "$isodir/.disk"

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

    run cp "$vmlinuz" "$isodir/live/vmlinuz"
    run cp "$initrd" "$isodir/live/initrd.img"
    run cp "$work/filesystem.squashfs" "$isodir/live/filesystem.squashfs"

    printf 'James-assistant %s %s %s\n' "$BASE" "$PROFILE" "$(date -u +%Y-%m-%d)" \
        > "$isodir/.disk/info"

    cat > "$isodir/boot/grub/grub.cfg" <<EOF
set default=0
set timeout=3
set gfxpayload=text

menuentry "James-assistant (${PROFILE})" {
    linux  /live/vmlinuz boot=live components quiet noswap console=tty0 console=ttyS0,115200n8
    initrd /live/initrd.img
}

menuentry "James-assistant - diagnostico" {
    linux  /live/vmlinuz boot=live components console=ttyS0,115200 systemd.unit=rescue.target
    initrd /live/initrd.img
}
EOF

    log "grub-mkrescue -> $OUTPUT"
    # O label do volume e' lido pelo live-boot para achar o squashfs, entao
    # -volid vai para o xorriso (depois de `--`), nao para o grub-mkrescue.
    as_root grub-mkrescue -o "$OUTPUT" "$isodir" -- -volid "$volid"

    [ -f "$OUTPUT" ] || die "grub-mkrescue nao produziu $OUTPUT"
    log "imagem: $(du -h "$OUTPUT" | cut -f1)"

    ( cd "$outdir" && sha256sum "$(basename "$OUTPUT")" > "$(basename "$OUTPUT").sha256" )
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
    run mkdir -p "$rootfs"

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
            latest=$(curl -fsSL "$ALPINE_MIRROR/$ALPINE_BRANCH/releases/$minirootfs/latest-releases.yaml" \
                     | sed -n 's/.*file: *\(alpine-minirootfs-[^ ]*\.tar\.gz\)/\1/p' | head -1)
            [ -n "$latest" ] || die "nao consegui resolver o minirootfs do Alpine"
            curl -fsSL --retry 3 -o "$work/minirootfs.tgz" \
                "$ALPINE_MIRROR/$ALPINE_BRANCH/releases/$minirootfs/$latest"
        fi
        as_root tar -xzf "$work/minirootfs.tgz" -C "$rootfs"
    fi

    # --- pacotes -----------------------------------------------------------
    # gcompat: camada que traduz chamadas glibc para musl. Resolve boa parte
    # dos binarios pre-compilados; nao resolve todos.
    chroot_exec "$rootfs" "apk update"
    # syslinux: fornece extlinux (boot BIOS) e o mbr.bin. Sem ele a imagem
    # so' inicia por UEFI, o que deixa de fora maquinas antigas.
    chroot_exec "$rootfs" "apk add --no-cache \
        alpine-base bash ca-certificates curl gcompat linux-lts \
        openssh-server openrc python3 py3-pip rsync sqlite sudo syslinux \
        tzdata util-linux"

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
        run mkdir -p "$esp" "$root"
        as_root mount "${loop}p1" "$esp"; CLEANUP_MOUNTS+=("$esp")
        as_root mount "${loop}p2" "$root"; CLEANUP_MOUNTS+=("$root")

        log "copiando rootfs para a particao raiz"
        if ! as_root rsync -aHAX --numeric-ids \
            --exclude '/proc/*' --exclude '/sys/*' --exclude '/dev/*' \
            --exclude '/tmp/*' --exclude '/run/*' \
            "$rootfs/" "$root/"; then
            diagnose_image_disks "$loop" "$esp" "$root"
            die "copia do rootfs falhou (rsync); veja o diagnostico acima"
        fi

        write_alpine_boot "$root" "$esp" "$loop"
    fi

    if [ "$DRY_RUN" -eq 0 ]; then
        write_credentials "$outdir" "$password"
        log "imagem: $(du -h "$OUTPUT" | cut -f1)"
        ( cd "$outdir" && sha256sum "$(basename "$OUTPUT")" > "$(basename "$OUTPUT").sha256" )
    else
        write_credentials "$outdir" "$password"
    fi
    report_success
}

# Instala BIOS (extlinux) e UEFI (GRUB standalone) na imagem.
write_alpine_boot() {
    local root="$1" esp="$2" loop="$3"

    # --- BIOS: extlinux ------------------------------------------------
    run mkdir -p "$root/boot/extlinux"
    cat > "$root/boot/extlinux/extlinux.conf" <<'EOF'
DEFAULT james
PROMPT 0
TIMEOUT 30

LABEL james
  LINUX /boot/vmlinuz-lts
  INITRD /boot/initramfs-lts
  APPEND root=LABEL=JAMESROOT rootfstype=ext4 rootwait rw quiet console=tty0 console=ttyS0,115200n8
EOF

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
            run cp "$f" "$root/boot/extlinux/"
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
    run mkdir -p "$esp/EFI/BOOT"
    local grubcfg="$esp/EFI/BOOT/grub.cfg"
    cat > "$grubcfg" <<'EOF'
set default=0
set timeout=3

menuentry "James-assistant (Alpine)" {
    search --no-floppy --label JAMESROOT --set root
    linux /boot/vmlinuz-lts root=LABEL=JAMESROOT rootfstype=ext4 rootwait rw quiet console=tty0 console=ttyS0,115200n8
    initrd /boot/initramfs-lts
}
EOF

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
    preflight

    case "$BASE" in
        debian) build_debian ;;
        ubuntu) build_ubuntu ;;
        alpine) build_alpine ;;
    esac
}

main "$@"
