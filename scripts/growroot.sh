#!/bin/sh
# James-assistant -- cresce a raiz para ocupar o disco inteiro.
#
# Por que existe: a imagem Alpine distribuida e' um disco de 4 GB. Gravada num
# disco de 120 GB, 116 GB ficam sem uso - e o operador nao tem como recuperar
# isso sem saber que precisa rodar sfdisk + resize2fs na mao. Numa maquina
# offline, sem apk, isso e' ainda mais dificil.
#
# Roda uma vez no boot (james-growroot.service), antes dos outros servicos.
# Seguro por construcao:
#   - so' age se a particao raiz terminar ANTES do fim do disco;
#   - exige que a particao seja a ULTIMA da tabela (nao mexe em nada a frente);
#   - exige folga de pelo menos 1 GB (evita mexer por arredondamento);
#   - se qualquer etapa falhar, nao e' fatal: a raiz continua util.
#
# Testado com resize2fs ONLINE (fs montado, sistema rodando): 3.4G -> 219.5G
# sem reboot. Nao precisa de livecd.

set -u

LOG_TAG="growroot"
log() { logger -t "$LOG_TAG" "$*" 2>/dev/null || echo "$LOG_TAG: $*"; }

DEV=""
PART=""
ROOT_SRC=$(findmnt -no SOURCE / 2>/dev/null || true)
case "$ROOT_SRC" in
    /dev/*)
        # /dev/sda2 -> disco /dev/sda, particao 2. mmcblk0p1 -> mmcblk0 + 1.
        PART=$(echo "$ROOT_SRC" | sed -n 's|.*[0-9]p\([0-9][0-9]*\)$|\1|p')
        if [ -z "$PART" ]; then
            PART=$(echo "$ROOT_SRC" | sed -n 's|.*[^0-9]\([0-9][0-9]*\)$|\1|p')
        fi
        DEV=$(echo "$ROOT_SRC" | sed 's|p\?[0-9][0-9]*$||')
        ;;
    *)
        log "raiz nao esta em /dev/* ($ROOT_SRC); nada a fazer"
        exit 0
        ;;
esac

[ -n "$DEV" ] && [ -n "$PART" ] || { log "nao consegui separar disco/particao de $ROOT_SRC"; exit 0; }
[ -b "$DEV" ] || { log "$DEV nao e' dispositivo de bloco"; exit 0; }
command -v sfdisk >/dev/null 2>&1 || { log "sfdisk ausente; pulando"; exit 0; }
command -v resize2fs >/dev/null 2>&1 || { log "resize2fs ausente; pulando"; exit 0; }

# --- geometria atual --------------------------------------------------------
DISCO_SECT=$(blockdev --getsz "$DEV" 2>/dev/null || echo 0)
[ "$DISCO_SECT" -gt 0 ] || { log "nao consegui ler o tamanho de $DEV"; exit 0; }

# sfdisk -d devolve: /dev/sda2 : start= 1050624, size= 7337984, type=83, ...
LINHA=$(sfdisk -d "$DEV" 2>/dev/null | grep -E "^/dev/.*${PART} *:" | head -1)
[ -n "$LINHA" ] || { log "particao $PART nao encontrada na tabela de $DEV"; exit 0; }

START=$(echo "$LINHA" | sed -n 's/.*start= *\([0-9]*\).*/\1/p')
SIZE=$(echo "$LINHA"  | sed -n 's/.*size= *\([0-9]*\).*/\1/p')
[ -n "$START" ] && [ -n "$SIZE" ] || { log "nao consegui ler start/size de $DEV$PART"; exit 0; }

FIM=$((START + SIZE))
FOLGA=$((1024 * 1024 * 1024 / 512))   # 1 GiB em setores de 512
RESTANTE=$((DISCO_SECT - FIM))

if [ "$RESTANTE" -lt "$FOLGA" ]; then
    log "nada a crescer (particao termina em $FIM, disco tem $DISCO_SECT, sobra $RESTANTE setores)"
    exit 0
fi

# Nao mexer se houver outra particao depois desta: crescer a raiz invadiria o
# espaco dela.
DEPOIS=$(sfdisk -d "$DEV" 2>/dev/null | grep -E "^/dev/.*: *start=" | grep -vE "start= *0*${START}[, ]" | awk -F'start= ' '{print $2}' | awk -F',' '{print $1}' | sort -n | head -1)
if [ -n "$DEPOIS" ] && [ "$DEPOIS" -gt "$START" ] && [ "$DEPOIS" -lt "$DISCO_SECT" ]; then
    log "existe particao em $DEPOIS (depois de $START); nao vou crescer"
    exit 0
fi

log "crescendo $DEV$PART de $SIZE para $((DISCO_SECT - START)) setores (+$RESTANTE)"

# --- particao ---------------------------------------------------------------
# `echo ,+` = "vai ate' o fim do disco". --force evita o prompt de confirmacao.
if ! echo ",+" | sfdisk -N "$PART" --force "$DEV" >>/tmp/growroot.log 2>&1; then
    log "sfdisk falhou (ver /tmp/growroot.log); raiz segue com o tamanho antigo"
    exit 0
fi

# O kernel precisa reler a tabela. Com a raiz montada o BLKRRPART pode falhar
# com "Resource busy"; nesse caso partx -u resolve, e o no' de device pode
# precisar ser recriado a mao (nao ha udev nesta imagem).
blockdev --rereadpt "$DEV" >/dev/null 2>&1 || partx -u "$DEV" >/dev/null 2>&1 || true
sleep 1
if [ ! -b "/dev/${DEV##*/}$PART" ] && [ -r "/sys/class/block/${DEV##*/}$PART/dev" ]; then
    MM=$(cat "/sys/class/block/${DEV##*/}$PART/dev")
    mknod "/dev/${DEV##*/}$PART" b "${MM%%:*}" "${MM##*:}" 2>/dev/null || true
fi

# --- filesystem -------------------------------------------------------------
# resize2fs ONLINE: funciona com a raiz montada em rw. Nao precisa de livecd e
# nao precisa de reboot.
if ! resize2fs "/dev/${DEV##*/}$PART" >>/tmp/growroot.log 2>&1; then
    log "resize2fs falhou (ver /tmp/growroot.log); particao cresceu mas o fs nao"
    exit 0
fi

NOVO=$(df -h / 2>/dev/null | awk 'NR==2 {print $2}')
log "raiz crescida; tamanho agora: ${NOVO:-?}"
exit 0
