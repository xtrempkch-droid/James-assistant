#!/bin/bash
# James-assistant -- instala o sistema que esta rodando num disco interno.
#
# Por que existe: as imagens distribuidas sao um sistema COMPLETO que roda de
# onde foi gravado. Gravar o .img num pendrive nao instala nada no HD - so'
# faz o sistema rodar do pendrive. O operador precisa copiar o sistema para o
# disco, e fazer isso na mao exige dd + saber recriar no' de device (nao ha
# udev nesta imagem) + e2fsck + crescer a particao. Numa maquina offline nao
# ha' como instalar ferramenta que falte.
#
# Uso:
#   sudo james-install-to-disk.sh                 # modo interativo (recomendado)
#   sudo james-install-to-disk.sh --target /dev/sda
#   sudo james-install-to-disk.sh --target /dev/sda --yes
#   sudo james-install-to-disk.sh --target /dev/sda --dry-run
#
# O que faz:
#   1. descobre de qual disco o sistema esta' rodando (NUNCA escreve nele)
#   2. confere o alvo: disco inteiro, nao montado, grande o suficiente
#   3. pede confirmacao digitada (o disco de destino sera' APAGADO)
#   4. dd do disco de origem para o alvo
#   5. rele a tabela, recria o no' da particao (sem udev), e2fsck no destino
#   6. cresce particao + filesystem para ocupar o disco todo
#   7. confere o boot (MBR, ldlinux, ESP) e mostra o que fazer depois
#
# Exit: 0 ok | 1 uso | 2 pre-requisito | 3 falha na copia/verificacao
#      4 recusado por seguranca (alvo perigoso) | 5 cancelado pelo operador

set -u

SCRIPT_VERSION="1.0.0"

EXIT_OK=0
EXIT_USAGE=1
EXIT_PREREQ=2
EXIT_FAIL=3
EXIT_UNSAFE=4
EXIT_ABORTED=5

TARGET=""
ASSUME_YES=0
DRY_RUN=0
REBOOT_AFTER=0
FORCE=0

CONFIRM_WORD="APAGAR"

log()  { printf '%s [INFO]  %s\n'  "$(date +%H:%M:%S)" "$*" >&2; }
warn() { printf '%s [AVISO] %s\n'  "$(date +%H:%M:%S)" "$*" >&2; }
err()  { printf '%s [ERRO]  %s\n'  "$(date +%H:%M:%S)" "$*" >&2; }
die()  { local code="$1"; shift; err "$*"; exit "$code"; }

usage() {
    cat <<'USAGE'
james-install-to-disk.sh -- instala o James-assistant num disco interno

Uso:
  sudo james-install-to-disk.sh                     modo interativo
  sudo james-install-to-disk.sh --target /dev/sda   alvo explicito
  sudo james-install-to-disk.sh --list              lista discos candidatos

Opcoes:
  --target <dev>   disco de destino (ex.: /dev/sda). Precisa ser o DISCO,
                   nao uma particao (nao use /dev/sda1)
  --yes            nao pede confirmacao (use com cuidado)
  --dry-run        mostra o que faria, sem escrever nada
  --reboot         reinicia ao terminar
  --force          permite alvo que ja' tem tabela/particoes montadas
  --version        mostra a versao
  --help           esta ajuda

ATENCAO: o disco de destino sera' APAGADO por inteiro.
Exit: 0 ok, 1 uso, 2 pre-requisito, 3 falha, 4 alvo recusado, 5 cancelado.
USAGE
}

# ---------------------------------------------------------------------------
# argumentos
# ---------------------------------------------------------------------------
parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --target)   [ $# -ge 2 ] || die "$EXIT_USAGE" "--target exige um valor"; TARGET="$2"; shift 2 ;;
            --target=*) TARGET="${1#*=}"; shift ;;
            --yes|-y)   ASSUME_YES=1; shift ;;
            --dry-run)  DRY_RUN=1; shift ;;
            --reboot)   REBOOT_AFTER=1; shift ;;
            --force)    FORCE=1; shift ;;
            --list|-l)  LIST_ONLY=1; shift ;;
            --version|-V) printf '%s\n' "$SCRIPT_VERSION"; exit "$EXIT_OK" ;;
            --help|-h)  usage; exit "$EXIT_OK" ;;
            *)          err "opcao desconhecida: $1"; usage; exit "$EXIT_USAGE" ;;
        esac
    done
}

# ---------------------------------------------------------------------------
# descoberta de discos
# ---------------------------------------------------------------------------

# Disco (sem particao) de um device, e o numero da particao.
# /dev/sdb2 -> /dev/sdb 2 | /dev/nvme0n1p2 -> /dev/nvme0n1 2
split_dev() {
    local src="$1" part disk
    part=$(echo "$src" | sed -n 's|.*[0-9]p\([0-9][0-9]*\)$|\1|p')
    if [ -z "$part" ]; then
        part=$(echo "$src" | sed -n 's|.*[^0-9]\([0-9][0-9]*\)$|\1|p')
    fi
    disk=$(echo "$src" | sed 's|p\?[0-9][0-9]*$||')
    printf '%s %s' "$disk" "${part:--}"
}

# Disco onde o sistema em execucao mora.
source_disk() {
    local src
    src=$(findmnt -no SOURCE / 2>/dev/null || echo "")
    case "$src" in
        /dev/*) split_dev "$src" | cut -d' ' -f1 ;;
        *)
            # overlay/squashfs (live Debian/Ubuntu): a raiz nao esta' num
            # disco, entao nao ha' origem para copiar. Quem usa aquelas
            # imagens tem o instalador do Debian, nao este script.
            printf ''
            ;;
    esac
}

human_gb() {
    # tamanho em GB a partir de setores de 512 bytes. LC_ALL=C para o ponto
    # decimal nao virar virgula em pt_BR (a documentacao usa "4 GB").
    LC_ALL=C awk -v s="${1:-0}" 'BEGIN { printf "%.1f", s * 512 / 1000000000 }'
}

# Setores de 512 B de um disco. /sys e' legivel sem root; blockdev nao.
disk_sectors() {
    local dev="$1" sz
    sz=$(cat "/sys/class/block/$(basename "$dev")/size" 2>/dev/null || echo 0)
    [ "${sz:-0}" -gt 0 ] 2>/dev/null || sz=$(blockdev --getsz "$dev" 2>/dev/null || echo 0)
    printf '%s' "${sz:-0}"
}

# Todos os discos inteiros da maquina (exclui loop, ram, sr).
list_disks() {
    local d
    for d in /sys/class/block/*; do
        [ -e "$d/partition" ] && continue          # e' particao
        case "$(basename "$d")" in
            loop*|ram*|sr*|zram*|dm-*|md*) continue ;;
        esac
        [ -b "/dev/$(basename "$d")" ] || continue
        printf '%s\n' "/dev/$(basename "$d")"
    done
}

show_disks() {
    local src
    src=$(source_disk)
    printf '%-14s %10s  %-28s %s\n' "DISCO" "TAMANHO" "MODELO" "OBS"
    local d size model note
    for d in $(list_disks); do
        size=$(human_gb "$(disk_sectors "$d")")
        model=$(cat "$(readlink -f "/sys/block/$(basename "$d")")/device/model" 2>/dev/null | sed 's/ *$//')
        [ -n "$model" ] || model="-"
        note=""
        [ "$d" = "$src" ] && note="<- sistema rodando (nao usar)"
        printf '%-14s %8s GB  %-28s %s\n' "$d" "$size" "${model:--}" "$note"
    done
}

# Alguma particao (ou o proprio disco) esta' montada?
is_in_use() {
    local dev="$1" src
    while read -r src _; do
        case "$src" in
            "$dev"|"$dev"p[0-9]*|"$dev"[0-9]*) return 0 ;;
        esac
    done < /proc/mounts
    # swap ativa no disco tambem conta
    grep -q "^$dev" /proc/swaps 2>/dev/null && return 0
    return 1
}

# ---------------------------------------------------------------------------
# validacao do alvo
# ---------------------------------------------------------------------------
validate_target() {
    local target="$1" src cur

    [ -n "$target" ] || die "$EXIT_USAGE" "informe o disco de destino (--target /dev/sdX) ou use --list"

    # Aceitar o caminho como veio, mas comparar por realpath.
    [ -b "$target" ] || die "$EXIT_PREREQ" "$target nao existe ou nao e' dispositivo de bloco"

    # Precisa ser o DISCO, nao uma particao. /dev/sda1 e' particao.
    if [ -e "/sys/class/block/$(basename "$target")/partition" ]; then
        die "$EXIT_USAGE" "$target e' uma PARTICAO. Informe o disco inteiro (ex.: /dev/sda)"
    fi

    case "$(basename "$target")" in
        loop*|ram*|zram*|dm-*|md*|sr*)
            die "$EXIT_UNSAFE" "$target nao e' um disco real (loop/ram/raid/rom)" ;;
    esac

    src=$(source_disk)
    if [ -z "$src" ]; then
        die "$EXIT_PREREQ" "nao consegui descobrir de qual disco este sistema esta' rodando; use a imagem do HD (nao o live Debian/Ubuntu)"
    fi

    # O erro mais caro possivel: copiar o disco para ele mesmo.
    if [ "$(readlink -f "$target")" = "$(readlink -f "$src")" ]; then
        die "$EXIT_UNSAFE" "$target e' o disco que esta' rodando AGORA ($src). Escolha outro."
    fi

    # Disco que hospeda /boot ou a ESP tambem nao pode.
    for cur in $(awk '$2 == "/boot" || $2 == "/boot/efi" || $2 == "/efi" {print $1}' /proc/mounts 2>/dev/null); do
        case "$cur" in
            /dev/*)
                [ "$(split_dev "$cur" | cut -d' ' -f1)" = "$target" ] && \
                    die "$EXIT_UNSAFE" "$target hospeda $cur, que esta' em uso. Escolha outro."
                ;;
        esac
    done

    if is_in_use "$target"; then
        if [ "$FORCE" -eq 0 ]; then
            die "$EXIT_UNSAFE" "$target tem particao montada ou swap ativa. Desmonte (umount) ou use --force se tiver certeza."
        fi
        warn "$target esta' em uso; seguindo por causa de --force"
    fi

    # Tamanho: o destino tem que caber o sistema de origem.
    local src_sz tgt_sz
    src_sz=$(disk_sectors "$src")
    tgt_sz=$(disk_sectors "$target")
    [ "$tgt_sz" -gt 0 ] || die "$EXIT_PREREQ" "nao consegui ler o tamanho de $target"
    [ "$src_sz" -gt 0 ] || die "$EXIT_PREREQ" "nao consegui ler o tamanho de $src"

    if [ "$tgt_sz" -lt "$src_sz" ]; then
        die "$EXIT_UNSAFE" "$target ($(human_gb "$tgt_sz") GB) e' menor que o disco de origem $src ($(human_gb "$src_sz") GB); a copia nao caberia"
    fi

    TARGET="$target"
    SOURCE="$src"
    SRC_SECTORS="$src_sz"
    TGT_SECTORS="$tgt_sz"
}

confirm_destruction() {
    local tgt="$1" ans

    warn "ATENCAO: TUDO em $tgt sera' APAGADO"
    warn "  origem : $SOURCE ($(human_gb "$SRC_SECTORS") GB, sistema rodando)"
    warn "  destino: $tgt ($(human_gb "$TGT_SECTORS") GB)"
    echo "" >&2

    # Mostra o que existe hoje no destino, para o operador reconhecer o disco.
    local parts
    parts=$(sfdisk -d "$tgt" 2>/dev/null | grep -E "^/dev/" || true)
    if [ -n "$parts" ]; then
        warn "particoes que serao destruidas:"
        printf '%s\n' "$parts" | sed 's/^/         /' >&2
    else
        log "destino nao tem tabela de particoes (disco vazio ou sem formato)"
    fi
    echo "" >&2

    if [ "$ASSUME_YES" -eq 1 ]; then
        warn "--yes informado; nao vou perguntar"
        return 0
    fi

    if [ ! -t 0 ]; then
        die "$EXIT_USAGE" "sem terminal para confirmar. Use --yes se tiver certeza."
    fi

    printf 'Digite %s (em maiusculas) para continuar: ' "$CONFIRM_WORD" >&2
    read -r ans || ans=""
    [ "$ans" = "$CONFIRM_WORD" ] || { log "cancelado pelo operador"; exit "$EXIT_ABORTED"; }
    return 0
}

# ---------------------------------------------------------------------------
# copia
# ---------------------------------------------------------------------------
copy_disk() {
    local src="$1" tgt="$2"

    log "copiando $src -> $tgt ($(human_gb "$SRC_SECTORS") GB); pode levar alguns minutos"
    sync

    # busybox dd nao tem status=progress; nao usar.
    if ! dd if="$src" of="$tgt" bs=8M conv=fsync 2>&1 | tail -2; then
        die "$EXIT_FAIL" "dd falhou ao copiar $src -> $tgt"
    fi
    sync
    log "copia concluida"
}

# Depois do dd: reler a tabela e garantir que o no' da particao exista.
# Sem udev, o kernel registra em /sys mas nao cria /dev/sdX2.
refresh_partitions() {
    local tgt="$1" base part

    base=$(basename "$tgt")
    part=$(split_dev "${tgt}2" | cut -d' ' -f2)

    blockdev --rereadpt "$tgt" >/dev/null 2>&1 || partx -u "$tgt" >/dev/null 2>&1 || true
    sleep 1

    # Garante os nos existentes na tabela.
    local p mm
    for p in $(seq 1 4); do
        [ -r "/sys/class/block/${base}${p}/dev" ] || continue
        if [ ! -b "/dev/${base}${p}" ]; then
            mm=$(cat "/sys/class/block/${base}${p}/dev")
            mknod "/dev/${base}${p}" b "${mm%%:*}" "${mm##*:}" 2>/dev/null || true
            [ -b "/dev/${base}${p}" ] && log "no' criado: /dev/${base}${p} (${mm})"
        fi
    done

    if [ ! -b "/dev/${base}${part}" ]; then
        die "$EXIT_FAIL" "a particao ${part} de $tgt nao apareceu; a copia pode estar incompleta"
    fi
}

# A copia foi feita com o sistema em uso, entao o fs do destino nao esta'
# necessariamente consistente. e2fsck -f -y corrige contadores.
check_target_fs() {
    local tgt="$1" base part
    base=$(basename "$tgt")
    part=$(split_dev "${tgt}2" | cut -d' ' -f2)

    command -v e2fsck >/dev/null 2>&1 || {
        warn "e2fsck ausente; pulando a verificacao (o fs pode precisar de reparo)"
        return 0
    }
    log "e2fsck em /dev/${base}${part} (a copia foi feita com o sistema em uso)"
    # -y responde sim; nao e' fatal: se o fs estiver bom, sai 0.
    e2fsck -f -y "/dev/${base}${part}" >/tmp/james-install-e2fsck.log 2>&1 || true
    tail -3 /tmp/james-install-e2fsck.log | sed 's/^/         /' >&2
}

# Cresce particao 2 + filesystem para o disco inteiro. Mesma logica de
# scripts/growroot.sh, mas aqui o fs esta' DESMONTADO (mais seguro ainda).
grow_target() {
    local tgt="$1" base part
    base=$(basename "$tgt")
    part=$(split_dev "${tgt}2" | cut -d' ' -f2)

    command -v sfdisk >/dev/null 2>&1 || { warn "sfdisk ausente; particao fica no tamanho da imagem"; return 0; }
    command -v resize2fs >/dev/null 2>&1 || { warn "resize2fs ausente; fs fica no tamanho da imagem"; return 0; }

    local total linha start size fim restante
    total=$(blockdev --getsz "$tgt" 2>/dev/null || echo 0)
    linha=$(sfdisk -d "$tgt" 2>/dev/null | grep -E "^$tgt${part} *:" | head -1)
    [ -n "$linha" ] || { warn "nao achei a particao $part em $tgt"; return 0; }

    start=$(echo "$linha" | sed -n 's/.*start= *\([0-9]*\).*/\1/p')
    size=$(echo "$linha" | sed -n 's/.*size= *\([0-9]*\).*/\1/p')
    [ -n "$start" ] && [ -n "$size" ] || { warn "nao consegui ler start/size"; return 0; }

    fim=$((start + size))
    restante=$((total - fim))
    if [ "$restante" -lt $((1024 * 1024 * 1024 / 512)) ]; then
        log "disco nao tem espaco sobrando (particao ocupa quase tudo)"
        return 0
    fi

    log "crescendo a particao $part (+$(human_gb "$restante") GB)"
    if ! echo ",+" | sfdisk -N "$part" --force "$tgt" >/tmp/james-install-sfdisk.log 2>&1; then
        warn "sfdisk falhou; a raiz fica com $(human_gb "$size") GB"
        return 0
    fi
    blockdev --rereadpt "$tgt" >/dev/null 2>&1 || partx -u "$tgt" >/dev/null 2>&1 || true
    sleep 1

    if [ ! -b "/dev/${base}${part}" ] && [ -r "/sys/class/block/${base}${part}/dev" ]; then
        local mm
        mm=$(cat "/sys/class/block/${base}${part}/dev")
        mknod "/dev/${base}${part}" b "${mm%%:*}" "${mm##*:}" 2>/dev/null || true
    fi

    log "resize2fs em /dev/${base}${part}"
    if resize2fs "/dev/${base}${part}" >/tmp/james-install-resize.log 2>&1; then
        tail -2 /tmp/james-install-resize.log | sed 's/^/         /' >&2
    else
        warn "resize2fs falhou (ver /tmp/james-install-resize.log); a raiz fica menor"
    fi
}

# Confere que o que foi escrito realmente inicia.
verify_boot() {
    local tgt="$1" base part ok=0
    base=$(basename "$tgt")
    part=$(split_dev "${tgt}2" | cut -d' ' -f2)

    # 1) assinatura MBR (55 AA nos bytes 510-511)
    local sig
    sig=$(dd if="$tgt" bs=1 skip=510 count=2 status=none 2>/dev/null | od -An -tx1 | tr -d ' \n')
    if [ "$sig" = "55aa" ]; then
        log "MBR ok (assinatura 55aa)"
    else
        err "MBR sem assinatura 55aa ('${sig:-?}'); o BIOS nao vai iniciar"
        ok=1
    fi

    # 2) conteudo da particao raiz
    local mnt=/mnt/james-verify
    mkdir -p "$mnt" 2>/dev/null || true
    if mount -o ro "/dev/${base}${part}" "$mnt" 2>/dev/null; then
        [ -f "$mnt/boot/vmlinuz-lts" ] || { err "kernel ausente em /boot"; ok=1; }
        [ -f "$mnt/boot/extlinux/ldlinux.sys" ] || { warn "ldlinux.sys ausente; boot por BIOS pode falhar"; }
        [ -f "$mnt/etc/init.d/james-hub" ] || { err "init script do Hub ausente"; ok=1; }
        log "conteudo da raiz ok (kernel, extlinux, james-hub)"
        umount "$mnt" 2>/dev/null || true
    else
        warn "nao consegui montar /dev/${base}${part} para conferir o conteudo"
    fi

    # 3) ESP / UEFI
    if [ -b "/dev/${base}1" ] && mount -o ro "/dev/${base}1" "$mnt" 2>/dev/null; then
        if [ -f "$mnt/EFI/BOOT/BOOTX64.EFI" ]; then
            log "UEFI ok (EFI/BOOT/BOOTX64.EFI na ESP)"
        else
            warn "BOOTX64.EFI ausente; boot por UEFI pode nao funcionar"
        fi
        umount "$mnt" 2>/dev/null || true
    fi
    rmdir "$mnt" 2>/dev/null || true

    return "$ok"
}

# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
main() {
    LIST_ONLY=0
    parse_args "$@"

    if [ "${LIST_ONLY:-0}" -eq 1 ]; then
        show_disks
        return "$EXIT_OK"
    fi

    [ "$(id -u)" -eq 0 ] || die "$EXIT_PREREQ" "precisa de root (use sudo)"

    for tool in findmnt sfdisk dd blockdev; do
        command -v "$tool" >/dev/null 2>&1 || die "$EXIT_PREREQ" "$tool nao encontrado (pacote util-linux)"
    done

    SOURCE=""; SRC_SECTORS=0; TGT_SECTORS=0
    log "james-install-to-disk.sh v$SCRIPT_VERSION"

    # Modo interativo: sem --target, mostra os discos e pergunta.
    if [ -z "$TARGET" ]; then
        show_disks
        echo "" >&2
        printf 'Disco de destino (ex.: /dev/sda) ou ENTER para sair: ' >&2
        read -r TARGET || TARGET=""
        [ -n "$TARGET" ] || { log "nada a fazer"; return "$EXIT_OK"; }
    fi

    validate_target "$TARGET"
    confirm_destruction "$TARGET"

    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] copiaria %s -> %s (%s GB)\n' "$SOURCE" "$TARGET" "$(human_gb "$SRC_SECTORS")"
        printf '[dry-run] rodaria e2fsck, cresceria particao e resize2fs\n'
        printf '[dry-run] conferiria MBR, kernel e ESP\n'
        return "$EXIT_OK"
    fi

    copy_disk "$SOURCE" "$TARGET"
    refresh_partitions "$TARGET"
    check_target_fs "$TARGET"
    grow_target "$TARGET"
    verify_boot "$TARGET" || die "$EXIT_FAIL" "a copia foi feita mas a verificacao de boot falhou; NAO reinicie ainda"

    echo "" >&2
    echo "============================================================" >&2
    echo " sistema instalado em $TARGET" >&2
    echo "============================================================" >&2
    printf ' origem : %s (%s GB)\n' "$SOURCE" "$(human_gb "$SRC_SECTORS")" >&2
    printf ' destino: %s (%s GB)\n' "$TARGET" "$(human_gb "$TGT_SECTORS")" >&2
    echo "" >&2
    echo " PROXIMOS PASSOS" >&2
    echo "   1. desligue a maquina" >&2
    echo "   2. remova o pendrive" >&2
    echo "   3. ligue de novo (ajuste a ordem de boot na BIOS/UEFI se preciso)" >&2
    echo "" >&2
    echo " o pendrive NAO foi alterado; pode ficar guardado como reserva." >&2
    echo "============================================================" >&2

    if [ "$REBOOT_AFTER" -eq 1 ]; then
        warn "reiniciando em 10 s (Ctrl+C cancela) - remova o pendrive agora"
        sleep 10
        reboot
    fi
    return "$EXIT_OK"
}

main "$@"
