idf_component_register(SRCS "lora_test.cpp"
                    INCLUDE_DIRS "."
                    REQUIRES driver esp_timer)
if(LORA_ROLE STREQUAL "TX")
    target_compile_definitions(${COMPONENT_LIB} PRIVATE LORA_ROLE_TX=1)
endif()
target_compile_options(${COMPONENT_LIB} PRIVATE -Wno-error=overloaded-virtual -Wno-overloaded-virtual)
