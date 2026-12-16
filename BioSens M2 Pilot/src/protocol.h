#pragma once
#include <stdint.h>

constexpr uint32_t SECOND = 1000000;
constexpr uint32_t BLOCK = 120 * SECOND;
constexpr uint32_t DURATION = 6 * BLOCK;
constexpr uint32_t CUE = 10 * SECOND;
constexpr uint32_t PULSE = 300000;
constexpr uint32_t PERIOD = 2000;
constexpr uint32_t PLANNED = DURATION / PERIOD;
// 1..6: block starts; 7: end; 11..13: warning starts; 101..136: prompts.
constexpr unsigned EVENT_COUNT = 6 + 1 + 3 + 36;
constexpr uint32_t WARNING = 5 * SECOND;
constexpr uint32_t HALF_BLINK = SECOND / 4;
constexpr bool warningAt(uint32_t t) {
    return t < DURATION && (t / BLOCK) % 2 == 0 && t % BLOCK >= BLOCK - WARNING;
}
static_assert(!warningAt(115 * SECOND - 1) && warningAt(115 * SECOND) &&
              warningAt(120 * SECOND - 1) && !warningAt(120 * SECOND) &&
              warningAt(355 * SECOND) && warningAt(595 * SECOND) && !warningAt(DURATION));
inline unsigned promptAt(uint32_t t) {
    unsigned block = t / BLOCK;
    if (block >= 6 || block % 2 == 0) return 0;
    return 1 + (block / 2) * 12 + (t % BLOCK) / CUE;
}
