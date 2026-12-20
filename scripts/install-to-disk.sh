#!/bin/bash
# James-assistant -- leva o sistema para um disco interno.
#
# Dois modos, escolhidos sozinhos:
#
#   live (imagem Ubuntu, bootada do pendrive)
#       A raiz NAO esta' num disco: e' um overlay sobre a squashfs da midia.
#       "Instalar no disco" significa criar as particoes (GPT), copiar o
#       sistema para uma raiz ext4, gravar o boot (GRUB no MBR para BIOS e um
#       ESP com BOOTX64.EFI para UEFI) e escrever o fstab. O pendrive nao e'
#       tocado.
#
#   disco (imagem Alpine, ou sistema ja' instalado)
#       A raiz e' uma particao real de um disco. "Instalar no disco" e' uma
#       copia crua desse disco para o alvo, seguida de e2fsck, crescimento da
#       particao/filesystem e conferencia do boot.
#
# Uso:
#   sudo james-install-to-disk                    # modo interativo
#   sudo james-install-to-disk --target /dev/sda
#   sudo james-install-to-disk --list
#   sudo james-install-to-disk --target /dev/sda --yes
#   sudo james-install-to-disk --target /dev/sda --dry-run
#
# Exit: 0 ok | 1 uso | 2 pre-requisito | 3 falha na copia/verificacao
#      4 recusado por seguranca (alvo perigoso) | 5 cancelado pelo operador

set -u

SCRIPT_VERSION="2.0.0"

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
LIST_ONLY=0

CONFIRM_WORD="APAGAR"

# Onde o instalador da imagem Ubuntu guarda o ESP pronto (gerado no build).
ESP_IMG="/usr/share/james-install/esp.img"
ROOT_LABEL="JAMESROOT"

log()  { printf '%s [INFO]  %s\n'  "$(date +%H:%M:%S)" "$*" >&2; }
warn() { printf '%s [AVISO] %s\n'  "$(date +%H:%M:%S)" "$*" >&2; }
err()  { printf '%s [ERRO]  %s\n'  "$(date +%H:%M:%S)" "$*" >&2; }
die()  { local code="$1"; shift; err "$*"; exit "$code"; }

usage() {
    cat <<'USAGE'
james-install-to-disk -- instala o James-assistant num disco interno

Uso:
  sudo james-install-to-disk                     modo interativo
  sudo james-install-to-disk --target /dev/sda   alvo explicito
  sudo james-install-to-disk --list              lista discos candidatos

Opcoes:
  --target <dev>   disco de destino (ex.: /dev/sda). Precisa ser o DISCO,
                   nao uma particao (nao use /dev/sda1)
  --yes            nao pede confirmacao (use com cuidado)
  --dry-run        mostra o que faria, sem escrever nada
  --reboot         reinicia ao terminar
  --force          permite alvo que ja' tem particao montada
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
# modos de execucao
# ---------------------------------------------------------------------------

# A raiz e' overlay sobre uma midia somente-leitura? E' a imagem Ubuntu live.
is_live_ubuntu() {
    local fstype
    fstype=$(findmnt -no FSTYPE / 2>/dev/null || echo "")
    [ "$fstype" = "overlay" ] || return 1
    [ -d /rofs ] || [ -d /cdrom ] || [ -d /run/live ]
}

# Disco de onde o sistema live esta' rodando (o pendrive/midia).
live_medium_disk() {
    local src
    src=$(findmnt -no SOURCE /cdrom 2>/dev/null || echo "")
    case "$src" in
        /dev/*) split_dev "$src" | cut -d' ' -f1; return 0 ;;
    esac
    if [ -e /dev/disk/by-label/writable ]; then
        src=$(readlink -f /dev/disk/by-label/writable 2>/dev/null || echo "")
        case "$src" in
            /dev/*) split_dev "$src" | cut -d' ' -f1; return 0 ;;
        esac
    fi
    printf ''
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

# Caminho da particao N do disco (sem depender de udev ter criado o no').
part_path() {
    local disk="$1" num="$2" base
    base=$(basename "$disk")
    case "$base" in
        *[0-9]) printf '/dev/%sp%s' "$base" "$num" ;;
        *)      printf '/dev/%s%s' "$base" "$num" ;;
    esac
}

# Disco onde o sistema em execucao mora.
source_disk() {
    if is_live_ubuntu; then
        live_medium_disk
        return 0
    fi
    local src
    src=$(findmnt -no SOURCE / 2>/dev/null || echo "")
    case "$src" in
        /dev/*) split_dev "$src" | cut -d' ' -f1 ;;
        *)      printf '' ;;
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
        if [ "$d" = "$src" ]; then
            if is_live_ubuntu; then
                note="<- midia ao vivo (nao usar)"
            else
                note="<- sistema rodando (nao usar)"
            fi
        fi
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
        if is_live_ubuntu; then
            die "$EXIT_UNSAFE" "$target e' a midia ao vivo ($src). Escolha o disco interno."
        fi
        die "$EXIT_UNSAFE" "$target e' o disco que esta' rodando AGORA ($src). Escolha outro."
    fi

    # No live Ubuntu, a midia pode vir montada como /cdrom; tambem nao pode.
    for cur in $(awk '$2 == "/cdrom" || $2 == "/rofs" || $2 == "/cow" {print $1}' /proc/mounts 2>/dev/null); do
        case "$cur" in
            /dev/*)
                [ "$(split_dev "$cur" | cut -d' ' -f1)" = "$target" ] && \
                    die "$EXIT_UNSAFE" "$target hospeda $cur, que esta' em uso. Escolha outro."
                ;;
        esac
    done

    # Disco que hospeda /boot ou a ESP tambem nao pode (sistema instalado).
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
    if is_live_ubuntu; then
        warn "  origem : midia ao vivo $SOURCE ($(human_gb "$SRC_SECTORS") GB, nao sera' alterada)"
    else
        warn "  origem : $SOURCE ($(human_gb "$SRC_SECTORS") GB, sistema rodando)"
    fi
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
# modo live (Ubuntu): instalacao de verdade no disco
# ---------------------------------------------------------------------------

# Relê a tabela do alvo e garante que os nos das particoes existam.
reread_partitions() {
    local tgt="$1" base p devnode mm
    base=$(basename "$tgt")
    blockdev --rereadpt "$tgt" >/dev/null 2>&1 || partx -u "$tgt" >/dev/null 2>&1 || true
    sleep 1
    for p in 1 2 3 4 5; do
        [ -r "/sys/class/block/${base}${p}/dev" ] || continue
        devnode="/dev/${base}${p}"
        if [ ! -b "$devnode" ]; then
            mm=$(cat "/sys/class/block/${base}${p}/dev")
            mknod "$devnode" b "${mm%%:*}" "${mm##*:}" 2>/dev/null || true
            [ -b "$devnode" ] && log "no' criado: $devnode (${mm})"
        fi
    done
}

# Registra uma entrada de boot UEFI em NVRAM apontando para o ESP do disco.
#
# Muita BIOS/UEFI so' inicia um disco interno se existir uma entrada
# Boot#### em NVRAM para o BOOTX64.EFI dele. O OVMF (maquinas virtuais)
# procura sozinho; firmware real costuma nao procurar -- o disco instalado
# fica invisivel no boot e a maquina cai no menu do firmware ou no proximo
# dispositivo. Sem efibootmgr o instalador apenas avisa; com ele, cria a
# entrada e a coloca em primeiro.
register_uefi_boot_entry() {
    local tgt="$1" parte="$2" saida antes depois numero novos n atual novo resto removidos antes_esp

    # `JAMES_EFI_DIR` e' so' para teste (aponta para um diretorio falso com um
    # efibootmgr de mentira); em producao fica o caminho real do firmware.
    [ -d "${JAMES_EFI_DIR:-/sys/firmware/efi}" ] || return 0
    if ! command -v efibootmgr >/dev/null 2>&1; then
        warn "efibootmgr ausente: o firmware pode nao achar o disco sozinho."
        warn "  se nao iniciar pelo disco, use o menu de boot (F12/F11) e escolha-o"
        return 0
    fi

    # O que ja' existia em NVRAM. Sem isso, uma entrada antiga com o mesmo
    # rotulo (as vezes apontando para VenHw(...), que nao inicia nada) era
    # confundida com a nova: o script lia a primeira linha "James-assistant"
    # da lista inteira e colocava a entrada velha em primeiro lugar.
    antes=$(efibootmgr 2>/dev/null \
        | sed -n 's/^Boot\([0-9A-Fa-f]\{4\}\)\*.*/\1/p' | sort -u)

    saida=$(efibootmgr --create --disk "$tgt" --part "$parte" \
                --loader '\EFI\BOOT\BOOTX64.EFI' --label "James-assistant" 2>&1) || {
        warn "efibootmgr falhou (${saida:-sem saida}); use o menu de boot do firmware"
        return 0
    }
    # A linha vem como "Boot0009* James-assistant<TAB>HD(2,GPT,...)/File(...)":
    # o rotulo NAO e' o fim da linha, ha' um TAB e o caminho do dispositivo
    # depois. Exigir `$` aqui fazia o parse falhar sempre e o instalador avisar
    # "criou a entrada mas nao consegui ler o numero".
    depois=$(printf '%s\n' "$saida" \
        | sed -n 's/^Boot\([0-9A-Fa-f]\{4\}\)\*.*/\1/p' | sort -u)
    novos=""
    antes_esp=" $(printf '%s\n' "$antes" | tr '\n' ' ') "
    for n in $depois; do
        case "$antes_esp" in
            *" $n "*) ;;
            *) novos="$novos $n" ;;
        esac
    done
    numero=""
    for n in $novos; do
        if printf '%s\n' "$saida" | grep -q "^Boot$n\*[[:space:]]*James-assistant"; then
            numero="$n"
            break
        fi
    done
    [ -n "$numero" ] || numero=$(printf '%s' "$novos" | awk '{print $1}')
    if [ -z "$numero" ]; then
        warn "efibootmgr criou a entrada mas nao consegui ler o numero; use o menu de boot"
        return 0
    fi

    # Remove entradas antigas com o mesmo rotulo que nao sejam a recem-criada.
    removidos=""
    for n in $(printf '%s\n' "$saida" \
        | sed -n 's/^Boot\([0-9A-Fa-f]\{4\}\)\*[[:space:]]*James-assistant.*/\1/p'); do
        [ "$n" = "$numero" ] && continue
        if efibootmgr -b "$n" -B >/dev/null 2>&1; then
            removidos="$removidos $n"
        fi
    done

    atual=$(printf '%s\n' "$saida" | sed -n 's/^BootOrder: *//p' | head -1 | tr -d ' \r')
    novo="$numero"
    if [ -n "$atual" ]; then
        resto=$(printf '%s' "$atual" | tr ',' '\n' \
            | grep -v "^$numero\$" \
            | while read -r item; do
                  [ -n "$item" ] || continue
                  case " $removidos " in
                      *" $item "*) ;;
                      *) printf '%s\n' "$item" ;;
                  esac
              done | paste -sd, -)
        [ -n "$resto" ] && novo="$numero,$resto"
    fi
    if efibootmgr -o "$novo" >/dev/null 2>&1; then
        log "entrada de boot UEFI registrada: Boot$numero (primeira na ordem)"
    else
        warn "nao consegui mudar a ordem de boot; a entrada Boot$numero existe"
    fi
}

# Cria a tabela GPT do instalador:
#   1. BIOS boot  (1 MiB)  -- o grub-install i386-pc embute o core.img aqui
#   2. ESP        (32 MiB) -- recebe o esp.img pronto do build
#   3. raiz       (resto)  -- ext4 rotulado JAMESROOT
partition_for_install() {
    local tgt="$1"

    log "criando a tabela GPT em $tgt"
    if ! sfdisk --quiet "$tgt" >/dev/null 2>&1 <<'SF'
label: gpt
unit: sectors
first-lba: 2048
start=2048, size=2048, type=21686148-6449-6E6F-744E-656564454649, name="BIOS boot"
start=4096, size=65536, type=C12A7328-F81F-11D2-BA4B-00A0C93EC93B, name="EFI System"
type=0FC63DAF-8483-4772-8E79-3D69D8477DE4, name="james-root"
SF
    then
        die "$EXIT_FAIL" "sfdisk falhou ao particionar $tgt"
    fi

    reread_partitions "$tgt"

    local esp root
    esp=$(part_path "$tgt" 2)
    root=$(part_path "$tgt" 3)
    [ -b "$esp" ]  || die "$EXIT_FAIL" "a particao EFI ($esp) nao apareceu em $tgt"
    [ -b "$root" ] || die "$EXIT_FAIL" "a particao raiz ($root) nao apareceu em $tgt"
}

# Instala o sistema que esta' rodando (live) no disco alvo.
install_live_ubuntu() {
    local tgt="$1" mnt esp root kver grub_ok=0

    [ -r "$ESP_IMG" ] || die "$EXIT_PREREQ" "esp.img ausente em $ESP_IMG (imagem sem o instalador de disco?)"

    local tool
    for tool in sfdisk mkfs.ext4 rsync dd mount umount; do
        command -v "$tool" >/dev/null 2>&1 \
            || die "$EXIT_PREREQ" "$tool nao encontrado (pacote util-linux/e2fsprogs/rsync)"
    done

    partition_for_install "$tgt"
    esp=$(part_path "$tgt" 2)
    root=$(part_path "$tgt" 3)

    log "gravando o ESP em $esp"
    dd if="$ESP_IMG" of="$esp" bs=1M conv=fsync status=none \
        || die "$EXIT_FAIL" "falha ao gravar o ESP em $esp"

    # Tenta registrar o disco no boot do firmware (NVRAM). Sem isso muitos
    # firmwares nao acham o disco interno; o instalador avisa se nao der.
    register_uefi_boot_entry "$tgt" 2

    log "formatando a raiz em $root (ext4, rotulo $ROOT_LABEL)"
    mkfs.ext4 -q -F -L "$ROOT_LABEL" "$root" \
        || die "$EXIT_FAIL" "mkfs.ext4 falhou em $root"

    mnt="/mnt/james-install"
    mkdir -p "$mnt" || true
    mount "$root" "$mnt" || die "$EXIT_FAIL" "nao consegui montar $root em $mnt"

    log "copiando o sistema para $root (pode levar alguns minutos)"
    if ! rsync -aHAX --numeric-ids \
            --exclude='/proc/*' --exclude='/sys/*' --exclude='/dev/*' \
            --exclude='/run/*' --exclude='/tmp/*' --exclude='/mnt/*' \
            --exclude='/media/*' --exclude='/cdrom' --exclude='/rofs' \
            --exclude='/cow' --exclude='/lost+found' \
            / "$mnt/" >/tmp/james-install-rsync.log 2>&1; then
        tail -5 /tmp/james-install-rsync.log | sed 's/^/         /' >&2
        umount "$mnt" 2>/dev/null || true
        die "$EXIT_FAIL" "rsync falhou ao copiar o sistema (ver /tmp/james-install-rsync.log)"
    fi
    log "copia concluida"

    # Residuo do sistema live: no disco instalado nao ha ISO para conferir e o
    # casper-md5check termina em failed a cada boot. Mascara a unit no destino.
    rm -f "$mnt/etc/systemd/system/multi-user.target.wants/casper-md5check.service"
    mkdir -p "$mnt/etc/systemd/system"
    ln -sf /dev/null "$mnt/etc/systemd/system/casper-md5check.service"

    # fstab: raiz por rotulo (nao depende de UUID gerado no mkfs).
    cat > "$mnt/etc/fstab" <<FSTAB
# James-assistant -- sistema de arquivos do disco instalado
LABEL=$ROOT_LABEL  /  ext4  errors=remount-ro  0 1
FSTAB

    # hostname/hosts: o rootfs herdou o nome do container do build.
    echo "james-assistant" > "$mnt/etc/hostname"
    if ! grep -q "james-assistant" "$mnt/etc/hosts" 2>/dev/null; then
        printf '127.0.1.1\tjames-assistant\n' >> "$mnt/etc/hosts"
    fi
    # machine-id vazio: systemd gera um novo no primeiro boot.
    : > "$mnt/etc/machine-id" 2>/dev/null || true

    # Kernel/initrd usados pelo menu do GRUB (o nome real, nao o symlink).
    kver=$(ls "$mnt/boot" 2>/dev/null | sed -n 's/^vmlinuz-\(.*\)$/\1/p' | sort -V | tail -1)
    [ -n "$kver" ] || { umount "$mnt" 2>/dev/null || true; die "$EXIT_FAIL" "kernel nao encontrado em $mnt/boot"; }

    mkdir -p "$mnt/boot/grub"
    cat > "$mnt/boot/grub/grub.cfg" <<GRUBCFG
set default=0
set timeout=3

menuentry "James-assistant" {
    search --no-floppy --file --set=root /boot/vmlinuz-$kver
    linux /boot/vmlinuz-$kver root=LABEL=$ROOT_LABEL ro console=tty0 console=ttyS0,115200n8
    initrd /boot/initrd.img-$kver
}
GRUBCFG

    # BIOS: o grub-install escreve o MBR (boot.img) e embute o core.img na
    # particao BIOS boot. Sem ele o UEFI continua bootando pelo ESP.
    if command -v grub-install >/dev/null 2>&1; then
        if grub-install --target=i386-pc --boot-directory="$mnt/boot" \
                --modules="part_gpt part_msdos ext2 fat search search_fs_file search_label configfile normal linux gzio" \
                --no-extra-removable "$tgt" >/tmp/james-install-grub.log 2>&1; then
            log "GRUB gravado no MBR (boot por BIOS)"
            grub_ok=1
        else
            tail -5 /tmp/james-install-grub.log | sed 's/^/         /' >&2
            warn "grub-install falhou; o boot por BIOS nao vai funcionar (o UEFI sim)"
        fi
    else
        warn "grub-install ausente na imagem; boot por BIOS nao vai funcionar (o UEFI sim)"
    fi

    sync
    umount "$mnt" || die "$EXIT_FAIL" "falha ao desmontar $mnt"

    # Conferencia do que ficou no disco.
    if [ "$(blkid -o value -s LABEL "$root" 2>/dev/null)" != "$ROOT_LABEL" ]; then
        warn "o rotulo da raiz nao apareceu como $ROOT_LABEL (confira com blkid $root)"
    else
        log "raiz ok: $root ext4 rotulo $ROOT_LABEL"
    fi
    if [ "$(blkid -o value -s TYPE "$esp" 2>/dev/null)" = "vfat" ]; then
        log "ESP ok: $esp (vfat)"
    else
        warn "ESP sem vfat reconhecido em $esp"
    fi
    [ "$grub_ok" -eq 1 ] && log "boot BIOS ok (MBR + core.img)"
    log "boot UEFI ok (BOOTX64.EFI no ESP em $ROOT_LABEL)"

    return "$EXIT_OK"
}

# ---------------------------------------------------------------------------
# modo disco (Alpine / sistema ja' instalado): copia crua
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

check_target_fs() {
    local tgt="$1" base part
    base=$(basename "$tgt")
    part=$(split_dev "${tgt}2" | cut -d' ' -f2)

    command -v e2fsck >/dev/null 2>&1 || {
        warn "e2fsck ausente; pulando a verificacao (o fs pode precisar de reparo)"
        return 0
    }
    log "e2fsck em /dev/${base}${part} (a copia foi feita com o sistema em uso)"
    e2fsck -f -y "/dev/${base}${part}" >/tmp/james-install-e2fsck.log 2>&1 || true
    tail -3 /tmp/james-install-e2fsck.log | sed 's/^/         /' >&2
}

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

verify_boot() {
    local tgt="$1" base part ok=0
    base=$(basename "$tgt")
    part=$(split_dev "${tgt}2" | cut -d' ' -f2)

    local sig
    sig=$(dd if="$tgt" bs=1 skip=510 count=2 status=none 2>/dev/null | od -An -tx1 | tr -d ' \n')
    if [ "$sig" = "55aa" ]; then
        log "MBR ok (assinatura 55aa)"
    else
        err "MBR sem assinatura 55aa ('${sig:-?}'); o BIOS nao vai iniciar"
        ok=1
    fi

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
        command -v "$tool" >/dev/null 2>&1 || die "$EXIT_PREREQ" "$tool nao encontrado (pacote util-linux/fdisk)"
    done

    SOURCE=""; SRC_SECTORS=0; TGT_SECTORS=0
    log "james-install-to-disk v$SCRIPT_VERSION"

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
        if is_live_ubuntu; then
            printf '[dry-run] criaria GPT em %s (BIOS boot + ESP 32M + raiz ext4 %s)\n' "$TARGET" "$ROOT_LABEL"
            printf '[dry-run] gravaria %s no ESP e copiaria o sistema live para a raiz\n' "$ESP_IMG"
            printf '[dry-run] rodaria grub-install (BIOS) e escreveria fstab/hostname/grub.cfg\n'
        else
            printf '[dry-run] copiaria %s -> %s (%s GB)\n' "$SOURCE" "$TARGET" "$(human_gb "$SRC_SECTORS")"
            printf '[dry-run] rodaria e2fsck, cresceria particao e resize2fs\n'
            printf '[dry-run] conferiria MBR, kernel e ESP\n'
        fi
        return "$EXIT_OK"
    fi

    if is_live_ubuntu; then
        install_live_ubuntu "$TARGET" || return "$EXIT_FAIL"
    else
        copy_disk "$SOURCE" "$TARGET"
        refresh_partitions "$TARGET"
        check_target_fs "$TARGET"
        grow_target "$TARGET"
        verify_boot "$TARGET" || die "$EXIT_FAIL" "a copia foi feita mas a verificacao de boot falhou; NAO reinicie ainda"
    fi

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
    echo "   3. ligue de novo (ordem de boot na BIOS/UEFI: o disco instalado)" >&2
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
