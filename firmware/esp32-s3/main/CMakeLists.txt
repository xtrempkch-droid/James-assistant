# Componente principal. `fatfs` e `esp_timer` nao estao na lista original do
# projeto, mas sao necessarios: o cache de chime/saudacao vive numa particao
# FAT (esp_vfs_fat_*) e chime.c/http_client.c medem tempo com esp_timer.
idf_component_register(
    SRCS "main.c" "config.c" "wifi.c" "audio.c" "wake_word.c"
         "http_client.c" "chime.c"
    INCLUDE_DIRS "."
    REQUIRES nvs_flash esp_wifi esp_http_client json mbedtls esp_sr driver
             fatfs esp_timer
)
