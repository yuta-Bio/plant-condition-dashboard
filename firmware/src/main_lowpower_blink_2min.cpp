#include <Arduino.h>

namespace {

constexpr uint32_t kBlinkIntervalMs = 2UL * 60UL * 1000UL;
constexpr uint32_t kBlinkOnMs = 1000UL;
constexpr bool kLedActiveLow = true;
constexpr uint32_t kRtcFrequencyHz = 32768UL;
constexpr uint32_t kRtcCounterMask = 0x00FFFFFFUL;

volatile bool g_rtc_compare_fired = false;

void initExtraLedsOff() {
#ifdef LED_RED
  pinMode(LED_RED, OUTPUT);
  digitalWrite(LED_RED, HIGH);
#endif
#ifdef LED_GREEN
  pinMode(LED_GREEN, OUTPUT);
  digitalWrite(LED_GREEN, HIGH);
#endif
#ifdef LED_BLUE
  pinMode(LED_BLUE, OUTPUT);
  digitalWrite(LED_BLUE, HIGH);
#endif
}

void configureLowPowerMode() {
  NRF_POWER->TASKS_LOWPWR = 1UL;
}

void setStatusLed(bool on) {
  digitalWrite(LED_BUILTIN, on ? (kLedActiveLow ? LOW : HIGH) : (kLedActiveLow ? HIGH : LOW));
}

extern "C" void RTC2_IRQHandler(void) {
  if (NRF_RTC2->EVENTS_COMPARE[0] != 0) {
    NRF_RTC2->EVENTS_COMPARE[0] = 0;
    g_rtc_compare_fired = true;
  }
}

void initRtcSleepTimer() {
  NRF_RTC2->TASKS_STOP = 1UL;
  NRF_RTC2->TASKS_CLEAR = 1UL;
  NRF_RTC2->PRESCALER = 0UL;
  NRF_RTC2->EVTENSET = RTC_EVTENSET_COMPARE0_Msk;
  NRF_RTC2->INTENSET = RTC_INTENSET_COMPARE0_Msk;
  NRF_RTC2->EVENTS_COMPARE[0] = 0;
  NVIC_ClearPendingIRQ(RTC2_IRQn);
  NVIC_SetPriority(RTC2_IRQn, 6);
  NVIC_EnableIRQ(RTC2_IRQn);
  NRF_RTC2->TASKS_START = 1UL;
}

void lowPowerWaitMs(uint32_t wait_ms) {
  uint64_t ticks64 = (static_cast<uint64_t>(wait_ms) * kRtcFrequencyHz + 999ULL) / 1000ULL;
  if (ticks64 == 0ULL) {
    ticks64 = 1ULL;
  }
  if (ticks64 >= kRtcCounterMask) {
    ticks64 = kRtcCounterMask - 1UL;
  }

  const uint32_t counter = NRF_RTC2->COUNTER & kRtcCounterMask;
  const uint32_t target = (counter + static_cast<uint32_t>(ticks64)) & kRtcCounterMask;

  g_rtc_compare_fired = false;
  NRF_RTC2->CC[0] = target;
  NRF_RTC2->EVENTS_COMPARE[0] = 0;
  NVIC_ClearPendingIRQ(RTC2_IRQn);

  while (!g_rtc_compare_fired) {
    waitForEvent();
  }
}

}  // namespace

void setup() {
  pinMode(LED_BUILTIN, OUTPUT);
  setStatusLed(false);
  initExtraLedsOff();
  configureLowPowerMode();
  initRtcSleepTimer();
}

void loop() {
  setStatusLed(true);
  lowPowerWaitMs(kBlinkOnMs);
  setStatusLed(false);
  lowPowerWaitMs(kBlinkIntervalMs - kBlinkOnMs);
}
