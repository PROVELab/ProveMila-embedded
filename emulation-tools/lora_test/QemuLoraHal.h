// RadioLib hardware layer for QEMU: instead of driving a real SX1262 over SPI and GPIO pins, it sends every SPI transfer and
// pin event to a host program (emulation-tools/lora_relay.py) over UART2. The host runs the emulated chip
// (sx1262_emulator.py) and answers. It has the same shape as src/LoraCommon/Driver/EspHal.h of the car's telemetry code
// (MilaMonorepo), which is where this would be swapped in under QEMU_BUILD.
//
// Wire format, both directions:  0xA7 | type | length high | length low | payload[length] | xor of everything after 0xA7
//   firmware -> host   0x01 SPI transfer (payload = bytes to send)   host answers 0x81 (received bytes, then one pin byte)
//                      0x02 NRST level (payload = 0 or 1)            host answers 0x82 (pin byte)
//                      0x03 read the pins                            host answers 0x83 (pin byte)
//   host -> firmware   0x90 DIO1 changed (pin byte), sent by the host on its own
// Pin byte: bit 0 = BUSY, bit 1 = DIO1.
#pragma once

#include <RadioLib.h>
#include <stdio.h>
#include <string.h>

#include "driver/gpio.h"
#include "driver/uart.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

#define HAL_LOW     (0x0)
#define HAL_HIGH    (0x1)
#define HAL_INPUT   (0x01)
#define HAL_OUTPUT  (0x03)
#define HAL_RISING  (0x01)
#define HAL_FALLING (0x02)

class QemuLoraHal : public RadioLibHal {
  public:
    static constexpr uart_port_t kUart = UART_NUM_2;
    static constexpr uint8_t kSync = 0xA7;
    static constexpr uint8_t kReqSpi = 0x01, kReqNrst = 0x02, kReqPins = 0x03;
    static constexpr uint8_t kRspSpi = 0x81, kRspNrst = 0x82, kRspPins = 0x83, kEvtDio1 = 0x90;

    QemuLoraHal(int busyPin, int dio1Pin, int nrstPin)
        : RadioLibHal(HAL_INPUT, HAL_OUTPUT, HAL_LOW, HAL_HIGH, HAL_RISING, HAL_FALLING),
          busyPin_(busyPin), dio1Pin_(dio1Pin), nrstPin_(nrstPin) {}

    void init() override {
        if (started_) { return; }
        uart_config_t cfg = {};
        cfg.baud_rate = 115200;
        cfg.data_bits = UART_DATA_8_BITS;
        cfg.parity = UART_PARITY_DISABLE;
        cfg.stop_bits = UART_STOP_BITS_1;
        cfg.flow_ctrl = UART_HW_FLOWCTRL_DISABLE;
        cfg.source_clk = UART_SCLK_DEFAULT;
        uart_driver_install(kUart, 2048, 2048, 0, NULL, 0);
        uart_param_config(kUart, &cfg);
        uart_set_pin(kUart, 17, 16, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE);
        mutex_ = xSemaphoreCreateMutex();
        reply_ = xSemaphoreCreateBinary();
        xTaskCreate(readerTask, "lora_hal_rx", 4096, this, configMAX_PRIORITIES - 2, NULL);
        started_ = true;
    }
    void term() override {}

    // --- GPIO: the pins live in the host's emulated chip ----------------------------------------------------------------
    void pinMode(uint32_t, uint32_t) override {}
    void digitalWrite(uint32_t pin, uint32_t value) override {
        if (pin == (uint32_t) nrstPin_) {
            uint8_t level = value ? 1 : 0;
            request(kReqNrst, &level, 1, NULL, 0);
        }  // the chip select is implied by one SPI transfer = one transaction
    }
    uint32_t digitalRead(uint32_t pin) override {
        if (pin == (uint32_t) busyPin_) { return pins_ & 0x01; }
        if (pin == (uint32_t) dio1Pin_) { return (pins_ >> 1) & 0x01; }
        return 0;
    }
    void attachInterrupt(uint32_t pin, void (*cb)(void), uint32_t) override {
        if (pin == (uint32_t) dio1Pin_) { isr_ = cb; }
    }
    void detachInterrupt(uint32_t pin) override {
        if (pin == (uint32_t) dio1Pin_) { isr_ = NULL; }
    }

    // --- timing ---------------------------------------------------------------------------------------------------------
    void delay(unsigned long ms) override { vTaskDelay(ms ? (ms + portTICK_PERIOD_MS - 1) / portTICK_PERIOD_MS : 0); }
    void delayMicroseconds(unsigned long us) override {
        uint64_t start = esp_timer_get_time();
        while ((esp_timer_get_time() - start) < us) {}
    }
    void yield() override { vTaskDelay(1); }
    unsigned long millis() override { return (unsigned long) (esp_timer_get_time() / 1000ULL); }
    unsigned long micros() override { return (unsigned long) esp_timer_get_time(); }
    long pulseIn(uint32_t, uint32_t, unsigned long) override { return 0; }

    // --- SPI ------------------------------------------------------------------------------------------------------------
    void spiBegin() {}
    void spiEnd() {}
    void spiBeginTransaction() override {}
    void spiEndTransaction() override {}
    void spiTransfer(uint8_t* out, size_t len, uint8_t* in) override {
        if (len == 0) { return; }
        memset(in, 0, len);
        request(kReqSpi, out, len, in, len);
    }

    uint32_t transfers() const { return transfers_; }
    uint32_t events() const { return events_; }

  private:
    // send one request and wait for its answer; the answer's bytes (without the pin byte) go to `in`
    void request(uint8_t type, const uint8_t* payload, size_t len, uint8_t* in, size_t inMax) {
        xSemaphoreTake(mutex_, portMAX_DELAY);
        uint8_t frame[4 + 300 + 1];  // an SPI transfer is at most 2 + 255 bytes
        frame[0] = kSync;
        frame[1] = type;
        frame[2] = (uint8_t) (len >> 8);
        frame[3] = (uint8_t) (len & 0xFF);
        memcpy(frame + 4, payload, len);
        uint8_t x = type ^ frame[2] ^ frame[3];
        for (size_t i = 0; i < len; i++) { x ^= payload[i]; }
        frame[4 + len] = x;
        wantType_ = type | 0x80;
        uart_write_bytes(kUart, frame, len + 5);  // one call, so requests never interleave
        if (xSemaphoreTake(reply_, pdMS_TO_TICKS(5000)) == pdTRUE) {
            if (in != NULL && replyLen_ >= 1) {
                size_t n = replyLen_ - 1;
                memcpy(in, replyBuf_, n < inMax ? n : inMax);
            }
            transfers_++;
        } else {
            printf("QemuLoraHal: no answer from the host for request %02x\n", type);
        }
        xSemaphoreGive(mutex_);
    }

    static void readerTask(void* arg) {
        QemuLoraHal* self = static_cast<QemuLoraHal*>(arg);
        uint8_t state = 0, type = 0, x = 0, buf[300];
        uint16_t len = 0, got = 0;
        while (true) {
            uint8_t b;
            if (uart_read_bytes(kUart, &b, 1, portMAX_DELAY) != 1) { continue; }
            switch (state) {
                case 0: state = (b == kSync) ? 1 : 0; break;
                case 1: type = b; x = b; state = 2; break;
                case 2: len = (uint16_t) b << 8; x ^= b; state = 3; break;
                case 3: len |= b; x ^= b; got = 0; state = (len && len <= sizeof(buf)) ? 4 : (len ? 0 : 5); break;
                case 4: buf[got++] = b; x ^= b; if (got == len) { state = 5; } break;
                case 5:
                    state = 0;
                    if (b == x && len >= 1) { self->onFrame(type, buf, len); }
                    break;
            }
        }
    }

    void onFrame(uint8_t type, const uint8_t* data, uint16_t len) {
        bool wasHigh = (pins_ >> 1) & 1;
        pins_ = data[len - 1];  // every message from the host ends with the pin byte
        bool high = (pins_ >> 1) & 1;
        if (type == kEvtDio1) {
            events_++;
            if (high && !wasHigh && isr_ != NULL) { isr_(); }  // like a rising edge on DIO1
        } else if (type == wantType_) {
            memcpy(replyBuf_, data, len);
            replyLen_ = len;
            xSemaphoreGive(reply_);
        }
    }

    int busyPin_, dio1Pin_, nrstPin_;
    volatile uint8_t pins_ = 0;
    volatile uint8_t wantType_ = 0;
    uint8_t replyBuf_[300];
    volatile size_t replyLen_ = 0;
    void (*isr_)(void) = NULL;
    SemaphoreHandle_t mutex_ = NULL, reply_ = NULL;
    bool started_ = false;
    volatile uint32_t transfers_ = 0, events_ = 0;
};
