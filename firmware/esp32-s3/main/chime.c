#include "chime.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "esp_log.h"
#include "esp_heap_caps.h"
#include "esp_vfs_fat.h"
#include "wear_levelling.h"

#include "audio.h"
#include "http_client.h"

static const char *TAG = "chime";

#define MOUNT_POINT "/storage"
#define PARTITION_LABEL "storage"

// 64 KB cobre 1.5 s de WAV a 24 kHz com folga confortavel. Se um arquivo passar
// disso, o cache e' recusado: guardar WAV gigante em flash nao faz sentido.
#define MAX_CACHED_BYTES (64 * 1024)

static bool s_mounted;

static void path_for(const char *name, char *buf, size_t buf_size)
{
    snprintf(buf, buf_size, "%s/%s.wav", MOUNT_POINT, name);
}

esp_err_t chime_init(void)
{
    if (s_mounted) {
        return ESP_OK;
    }

    esp_vfs_fat_mount_config_t mount_cfg = {
        .format_if_mount_failed = true,
        .max_files = 4,
        // Alocacao em unidades de 4 KB: um WAV de 20 KB usa 5 clusters, sem
        // fragmentar a particao em centenas de arquivos minusculos.
        .allocation_unit_size = 4096,
    };

    wl_handle_t wl = WL_INVALID_HANDLE;
    esp_err_t err = esp_vfs_fat_spiflash_mount_rw_wl(MOUNT_POINT, PARTITION_LABEL,
                                                     &mount_cfg, &wl);
    if (err != ESP_OK) {
        // Falha de mount nao e' fatal: o satelite continua funcionando sem
        // cache, apenas buscando no Hub a cada boot.
        ESP_LOGE(TAG, "mount FAT em %s falhou: %s", MOUNT_POINT,
                 esp_err_to_name(err));
        return err;
    }

    s_mounted = true;
    ESP_LOGI(TAG, "particao %s montada em %s", PARTITION_LABEL, MOUNT_POINT);
    return ESP_OK;
}

bool chime_have(const char *name)
{
    if (!s_mounted || name == NULL || name[0] == '\0') {
        return false;
    }
    char path[64];
    path_for(name, path, sizeof(path));

    FILE *f = fopen(path, "rb");
    if (f == NULL) {
        return false;
    }
    fclose(f);
    return true;
}

// Grava so' quando o conteudo muda. Evita um ciclo de escrita por boot na
// flash, que tem vida util contada e nao ganha nada com reescrita identica.
static esp_err_t save_if_changed(const char *name, const uint8_t *data, size_t len)
{
    if (len == 0) {
        return ESP_ERR_INVALID_ARG;
    }
    if (len > MAX_CACHED_BYTES) {
        ESP_LOGW(TAG, "%s tem %u bytes, acima do limite de cache (%d)",
                 name, (unsigned)len, MAX_CACHED_BYTES);
        return ESP_ERR_INVALID_SIZE;
    }

    char path[64];
    path_for(name, path, sizeof(path));

    // Comparacao byte a byte com o que ja' esta gravado. Barato no tamanho de
    // um chime e elimina a escrita desnecessaria.
    FILE *chk = fopen(path, "rb");
    if (chk != NULL) {
        uint8_t *old = malloc(len);
        bool same = false;
        if (old != NULL) {
            size_t got = fread(old, 1, len, chk);
            // Mesmo tamanho e mesmo conteudo, e nada depois de len.
            if (got == len && fgetc(chk) == EOF && memcmp(old, data, len) == 0) {
                same = true;
            }
            free(old);
        }
        fclose(chk);
        if (same) {
            ESP_LOGD(TAG, "%s sem mudanca; cache mantido", name);
            return ESP_OK;
        }
    }

    // Escreve em arquivo temporario e renomeia: se a energia cair no meio da
    // escrita, o cache antigo continua intacto em vez de virar WAV truncado.
    char tmp[72];
    snprintf(tmp, sizeof(tmp), "%s.tmp", path);

    FILE *f = fopen(tmp, "wb");
    if (f == NULL) {
        ESP_LOGE(TAG, "nao consegui abrir %s para escrita", tmp);
        return ESP_FAIL;
    }
    size_t written = fwrite(data, 1, len, f);
    if (written != len || fflush(f) != 0) {
        ESP_LOGE(TAG, "escrita incompleta em %s (%u/%u)", tmp,
                 (unsigned)written, (unsigned)len);
        fclose(f);
        remove(tmp);
        return ESP_FAIL;
    }
    fclose(f);

    // rename() sobre arquivo existente funciona no FATFS do IDF.
    if (rename(tmp, path) != 0) {
        ESP_LOGE(TAG, "rename %s -> %s falhou", tmp, path);
        remove(tmp);
        return ESP_FAIL;
    }

    ESP_LOGI(TAG, "%s gravado (%u bytes)", name, (unsigned)len);
    return ESP_OK;
}

esp_err_t chime_refresh(const char *device_id)
{
    if (!s_mounted) {
        return ESP_ERR_INVALID_STATE;
    }

    // Chime e saudacao sao independentes: se um falhar, o outro ainda e'
    // atualizado. O Hub pode ter um e nao o outro (204).
    uint8_t *wav = NULL;
    size_t len = 0;

    esp_err_t chime_err = james_fetch_chime(&wav, &len);
    if (chime_err == ESP_OK && wav != NULL) {
        save_if_changed("confirm", wav, len);
    } else if (chime_err != ESP_OK) {
        ESP_LOGW(TAG, "chime nao atualizado: %s", esp_err_to_name(chime_err));
    }
    free(wav);
    wav = NULL;
    len = 0;

    esp_err_t greet_err = james_fetch_greeting(device_id, &wav, &len);
    if (greet_err == ESP_OK && wav != NULL) {
        save_if_changed("greeting", wav, len);
    } else if (greet_err != ESP_OK) {
        ESP_LOGW(TAG, "saudacao nao atualizada: %s", esp_err_to_name(greet_err));
    }
    free(wav);

    if (chime_have("confirm") || chime_have("greeting")) {
        return ESP_OK;
    }
    return ESP_FAIL;
}

esp_err_t chime_wav_parse(const uint8_t *wav, size_t len, uint32_t *rate_hz,
                          size_t *data_off, size_t *data_len)
{
    if (wav == NULL || len < 44) {
        return ESP_ERR_INVALID_ARG;
    }
    if (memcmp(wav, "RIFF", 4) != 0 || memcmp(wav + 8, "WAVE", 4) != 0) {
        ESP_LOGW(TAG, "nao e' WAV (RIFF/WAVE ausente)");
        return ESP_ERR_INVALID_ARG;
    }

    // Percorre os chunks a partir de 12. Nao assumo que "fmt " tem 16 bytes nem
    // que "data" vem imediatamente depois: gravadores inserem LIST/fact.
    size_t pos = 12;
    bool have_fmt = false;
    uint16_t channels = 0;
    uint16_t bits = 0;
    uint16_t format = 0;

    while (pos + 8 <= len) {
        const uint8_t *id = wav + pos;
        uint32_t csize = (uint32_t)wav[pos + 4]
                       | ((uint32_t)wav[pos + 5] << 8)
                       | ((uint32_t)wav[pos + 6] << 16)
                       | ((uint32_t)wav[pos + 7] << 24);
        size_t body = pos + 8;

        if (memcmp(id, "fmt ", 4) == 0 && body + 16 <= len) {
            format   = (uint16_t)(wav[body] | (wav[body + 1] << 8));
            channels = (uint16_t)(wav[body + 2] | (wav[body + 3] << 8));
            if (rate_hz != NULL) {
                *rate_hz = (uint32_t)wav[body + 4]
                         | ((uint32_t)wav[body + 5] << 8)
                         | ((uint32_t)wav[body + 6] << 16)
                         | ((uint32_t)wav[body + 7] << 24);
            }
            bits = (uint16_t)(wav[body + 14] | (wav[body + 15] << 8));
            have_fmt = true;
        } else if (memcmp(id, "data", 4) == 0) {
            if (!have_fmt) {
                ESP_LOGW(TAG, "chunk data antes de fmt");
                return ESP_ERR_INVALID_ARG;
            }
            // 1 = PCM inteiro. Qualquer outra coisa (3 = float) exigiria
            // conversao que nao esta implementada.
            if (format != 1) {
                ESP_LOGW(TAG, "WAV formato %u, esperado PCM (1)", format);
                return ESP_ERR_INVALID_ARG;
            }
            if (channels != AUDIO_CHANNELS) {
                ESP_LOGW(TAG, "WAV com %u canais, esperado %d", channels,
                         AUDIO_CHANNELS);
                return ESP_ERR_INVALID_ARG;
            }
            if (bits != AUDIO_BITS) {
                ESP_LOGW(TAG, "WAV com %u bits, esperado %d", bits, AUDIO_BITS);
                return ESP_ERR_INVALID_ARG;
            }
            if (body + csize > len) {
                // csize mentiroso: usa o que chegou de verdade em vez de ler
                // alem do buffer.
                ESP_LOGW(TAG, "data declara %u bytes, so' %u disponiveis",
                         (unsigned)csize, (unsigned)(len - body));
                csize = (uint32_t)(len - body);
            }
            if (data_off != NULL) {
                *data_off = body;
            }
            if (data_len != NULL) {
                *data_len = csize;
            }
            return ESP_OK;
        }

        // Chunk de tamanho impar tem byte de padding.
        pos = body + csize + (csize & 1u);
    }

    ESP_LOGW(TAG, "WAV sem chunk data");
    return ESP_ERR_INVALID_ARG;
}

esp_err_t chime_play_wav(const uint8_t *wav, size_t len)
{
    uint32_t rate = 0;
    size_t off = 0;
    size_t dlen = 0;

    esp_err_t err = chime_wav_parse(wav, len, &rate, &off, &dlen);
    if (err != ESP_OK) {
        return err;
    }
    if (dlen == 0) {
        return ESP_ERR_INVALID_SIZE;
    }

    // O Kokoro pode devolver taxa diferente de 24 kHz conforme a voz. Reprograma
    // em vez de tocar na taxa errada (o que soaria como fita acelerada).
    if (rate != 0) {
        esp_err_t rerr = audio_set_playback_rate(rate);
        if (rerr != ESP_OK) {
            ESP_LOGW(TAG, "nao consegui usar %u Hz; tocando na taxa atual",
                     (unsigned)rate);
        }
    }

    return audio_play_pcm(wav + off, dlen);
}

esp_err_t chime_play_cached(const char *name)
{
    if (!s_mounted || name == NULL || name[0] == '\0') {
        return ESP_ERR_INVALID_STATE;
    }

    char path[64];
    path_for(name, path, sizeof(path));

    FILE *f = fopen(path, "rb");
    if (f == NULL) {
        return ESP_ERR_NOT_FOUND;
    }

    if (fseek(f, 0, SEEK_END) != 0) {
        fclose(f);
        return ESP_FAIL;
    }
    long size = ftell(f);
    if (size <= 0 || size > MAX_CACHED_BYTES) {
        ESP_LOGW(TAG, "%s com tamanho suspeito (%ld)", path, size);
        fclose(f);
        return ESP_ERR_INVALID_SIZE;
    }
    rewind(f);

    uint8_t *buf = malloc((size_t)size);
    if (buf == NULL) {
        fclose(f);
        return ESP_ERR_NO_MEM;
    }
    size_t got = fread(buf, 1, (size_t)size, f);
    fclose(f);
    if (got != (size_t)size) {
        ESP_LOGW(TAG, "leitura curta de %s (%u/%ld)", path, (unsigned)got, size);
        free(buf);
        return ESP_FAIL;
    }

    ESP_LOGI(TAG, "tocando %s (%ld bytes)", name, size);
    esp_err_t err = chime_play_wav(buf, got);
    free(buf);
    return err;
}
