#pragma once
#include <Arduino.h>
#include <WebServer.h>
#include <esp_timer.h>
#include <freertos/semphr.h>

namespace signalPreview {
// A short rolling buffer in RAM, independent of the pilot flash recording.
struct Reading { uint64_t us; uint16_t ecg, gsr; };
constexpr uint32_t capacity = 192;
static Reading ring[capacity], batch[capacity];
static SemaphoreHandle_t lock;
static esp_timer_handle_t timer;
static uint32_t next, lastRequestMs;
static uint8_t ecgPin, gsrPin;
static bool active;

inline void sample(void*) {
    xSemaphoreTake(lock, portMAX_DELAY);
    if (active) {
        ring[next % capacity] = {uint64_t(esp_timer_get_time()),
            uint16_t(analogRead(ecgPin)), uint16_t(analogRead(gsrPin))};
        ++next;
    }
    xSemaphoreGive(lock);
}

inline bool start(uint8_t ecg, uint8_t gsr) {
    if (active) return true;
    if (!lock) lock = xSemaphoreCreateMutex();
    if (!lock) return false;
    if (!timer) {
        esp_timer_create_args_t config{};
        config.callback = sample;
        config.name = "setup-signals";
        config.skip_unhandled_events = true;
        if (esp_timer_create(&config, &timer) != ESP_OK) return false;
    }
    xSemaphoreTake(lock, portMAX_DELAY);
    ecgPin = ecg;
    gsrPin = gsr;
    next = 0;
    active = esp_timer_start_periodic(timer, 2000) == ESP_OK;
    xSemaphoreGive(lock);
    return active;
}

inline void stop() {
    if (!active) return;
    esp_timer_stop(timer);
    // Let an in-flight ADC read finish before handing the pins to the recorder.
    xSemaphoreTake(lock, portMAX_DELAY);
    active = false;
    xSemaphoreGive(lock);
}

inline void stopIfIdle() {
    if (active && millis() - lastRequestMs > 3000) stop();
}

inline void serve(WebServer& server, uint8_t ecg, uint8_t gsr) {
    if (!start(ecg, gsr)) {
        server.send(503, "text/plain", "Could not start signal preview.");
        return;
    }
    lastRequestMs = millis();
    const uint32_t requested = strtoul(server.arg("from").c_str(), nullptr, 10);
    xSemaphoreTake(lock, portMAX_DELAY);
    const uint32_t end = next;
    const uint32_t oldest = end > capacity ? end - capacity : 0;
    const uint32_t first = requested >= oldest && requested <= end ? requested : oldest;
    for (uint32_t i = first; i < end; ++i) batch[i-first] = ring[i % capacity];
    xSemaphoreGive(lock);

    String body;
    body.reserve(80 + (end-first)*36);
    body = "{\"first\":";
    body += first;
    body += ",\"next\":";
    body += end;
    body += ",\"points\":[";
    char row[48];
    for (uint32_t i = 0; i < end-first; ++i) {
        const auto& p = batch[i];
        snprintf(row, sizeof(row), "%s[%llu,%u,%u]", i ? "," : "",
                 (unsigned long long)p.us, unsigned(p.ecg), unsigned(p.gsr));
        body += row;
    }
    body += "]}";
    server.sendHeader("Cache-Control", "no-store");
    server.send(200, "application/json", body);
}
}
