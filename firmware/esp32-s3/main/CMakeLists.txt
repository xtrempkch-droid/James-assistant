# Componente principal.
#
# `fatfs` e `esp_timer` nao estao na lista original do projeto, mas sao
# necessarios: o cache de chime/saudacao vive numa particao FAT
# (esp_vfs_fat_*) e chime.c/http_client.c medem tempo com esp_timer.
#
# esp-sr NAO aparece aqui de proposito. O componente gerenciado se registra no
# build como `espressif__esp-sr`, e o IDF ja' injeta as dependencias declaradas
# em idf_component.yml nas requirements deste componente. Escrever `esp_sr`
# (ou `esp-sr`) na lista faz o CMake falhar com "Failed to resolve component".
idf_component_register(
    SRCS "main.c" "config.c" "wifi.c" "audio.c" "wake_word.c"
         "http_client.c" "chime.c"
    INCLUDE_DIRS "."
    REQUIRES nvs_flash esp_wifi esp_http_client json mbedtls driver
             fatfs esp_timer
)
