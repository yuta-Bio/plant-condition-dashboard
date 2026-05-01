#include <Arduino.h>

namespace {

constexpr uint8_t kDonePin = A1;
constexpr uint32_t kStartupDoneLowMs = 50UL;
constexpr uint32_t kLedOnMs = 1000UL;
constexpr uint32_t kDonePulseHighMs = 100UL;
constexpr uint32_t kDonePulseLowMs = 100UL;
constexpr bool kLedActiveLow = true;
constexpr bool kDoneActiveHigh = true;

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

void setDonePin(bool high) {
  digitalWrite(kDonePin, high == kDoneActiveHigh ? HIGH : LOW);
}

void pulseDoneUntilPowerCut() {
  while (true) {
    setDonePin(true);
    delay(kDonePulseHighMs);
    setDonePin(false);
    delay(kDonePulseLowMs);
  }
}

}  // namespace

void setup() {
  pinMode(kDonePin, OUTPUT);
  setDonePin(false);
  delay(kStartupDoneLowMs);

  pinMode(LED_BUILTIN, OUTPUT);
  setStatusLed(false);
  initExtraLedsOff();

  configureLowPowerMode();

  setStatusLed(true);
  delay(kLedOnMs);
  setStatusLed(false);
}

void loop() {
  pulseDoneUntilPowerCut();
}
