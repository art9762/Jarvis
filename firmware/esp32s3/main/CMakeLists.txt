idf_component_register(
    SRCS "main.c" "audio.c" "wav.c" "network.c" "jarvis_api.c"
    INCLUDE_DIRS "."
    PRIV_REQUIRES esp_driver_gpio esp_driver_i2s esp_event esp_http_client esp_netif
                  esp_timer esp_wifi json nvs_flash
)
set(jarvis_ca "${PROJECT_DIR}/private/jarvis_ca.pem")
if(EXISTS "${jarvis_ca}")
    target_add_binary_data(${COMPONENT_LIB} "${jarvis_ca}" TEXT)
    target_compile_definitions(${COMPONENT_LIB} PRIVATE JARVIS_LOCAL_CA=1)
endif()
