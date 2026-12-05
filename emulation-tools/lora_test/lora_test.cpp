// Runs the real RadioLib (7.6.0, the version the car's telemetry code uses) against the emulated SX1262 in the host relay.
// The radio settings are the ones in MilaMonorepo mila-embedded/src/LoraCommon/Driver/Config.hpp (getStandardConfig):
// 915 MHz, 500 kHz, SF8, coding rate 4/7, sync word 18, preamble 8, TCXO 1.8 V (Ebyte board). Pins as in getRadioPins().
//
// Build with LORA_ROLE_TX to send, otherwise it listens. Blocking radio.transmit()/receive() are used, which poll the DIO1 pin.
#include <stdio.h>
#include <string.h>

#include "QemuLoraHal.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const int PIN_NSS = 14, PIN_NRST = 13, PIN_DIO1 = 34, PIN_BUSY = 35;

extern "C" void app_main(void) {
    static QemuLoraHal hal(PIN_BUSY, PIN_DIO1, PIN_NRST);
    hal.init();
    static Module mod(&hal, PIN_NSS, PIN_DIO1, PIN_NRST, PIN_BUSY);
    static SX1262 radio(&mod);

#ifdef LORA_ROLE_TX
    const char* role = "TX";
#else
    const char* role = "RX";
#endif
    printf("LORA %s: starting (RadioLib begin)\n", role);
    int16_t state = radio.begin(915.0f, 500.0f, 8, 7, 18, 8, 8, 1.8f, false);
    printf("LORA %s: begin -> %d %s\n", role, state, state == RADIOLIB_ERR_NONE ? "(ok)" : "(FAILED)");
    if (state != RADIOLIB_ERR_NONE) {
        while (true) { vTaskDelay(pdMS_TO_TICKS(1000)); }
    }

#ifdef LORA_ROLE_TX
    for (int n = 0; n < 12; n++) {
        static char msg[256];
        int len = snprintf(msg, sizeof(msg), "PROVE telemetry packet %d", n);
        if (n == 11) { memset(msg + len, '#', 255 - len); len = 255; }  // one full-size telemetry packet
        int64_t t0 = esp_timer_get_time();
        state = radio.transmit((uint8_t*) msg, len);
        printf("LORA TX: packet %d (%d bytes) -> %d, %lld ms, radio time on air %.0f ms\n", n, len, state,
               (long long) ((esp_timer_get_time() - t0) / 1000), radio.getTimeOnAir(len) / 1000.0);
        vTaskDelay(pdMS_TO_TICKS(1500));
    }
    printf("LORA TX: done, %u SPI transfers\n", (unsigned) hal.transfers());
#else
    // like the car's driver: stay in continuous receive and wait for DIO1 (RadioLib's blocking receive() gives up after about a second)
    int got = 0;
    radio.startReceive();
    while (got < 6) {
        if (!hal.digitalRead(PIN_DIO1)) { vTaskDelay(1); continue; }
        uint8_t data[256] = {0};
        size_t len = radio.getPacketLength();
        state = radio.readData(data, len);
        if (state == RADIOLIB_ERR_NONE) {
            printf("LORA RX: packet %d '%.*s%s' (%d bytes) RSSI %.1f dBm SNR %.2f dB\n", got, len > 30 ? 30 : (int) len, (char*) data,
                   len > 30 ? "..." : "", (int) len, radio.getRSSI(), radio.getSNR());
            got++;
        } else {
            printf("LORA RX: readData -> %d\n", state);
        }
        radio.startReceive();  // clears the interrupt and keeps listening
    }
    printf("LORA RX: done, %u SPI transfers\n", (unsigned) hal.transfers());
#endif
    while (true) { vTaskDelay(pdMS_TO_TICKS(1000)); }
}
