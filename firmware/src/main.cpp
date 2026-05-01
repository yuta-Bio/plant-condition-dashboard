#include <Arduino.h>
#include <DFRobot_DHT20.h>
#include <Wire.h>
#include <bluefruit.h>
#include <nrf_soc.h>

#include "config.h"

#ifndef PLANT_NODE_ENABLE_SERIAL
#define PLANT_NODE_ENABLE_SERIAL 1
#endif

#ifndef PLANT_NODE_LOWPOWER_RTC_WAIT
#define PLANT_NODE_LOWPOWER_RTC_WAIT 0
#endif

#ifndef PLANT_NODE_FORCE_DCDC
#define PLANT_NODE_FORCE_DCDC 0
#endif

namespace {

DFRobot_DHT20 g_dht20(&Wire, plant_node::kDht20I2cAddress);
constexpr uint32_t kBleLedOnMs = 1UL * 1000UL;
constexpr bool kLedActiveLow = true;
constexpr uint8_t kAdvPayloadBytes = 10;
constexpr uint8_t kDht20InitAttempts = 4;
constexpr uint32_t kDht20InitWarmupMs = 120;
constexpr uint32_t kDht20InitRetryDelayMs = 250;

#if PLANT_NODE_LOWPOWER_RTC_WAIT
constexpr uint32_t kRtcSleepChunkMs = 8UL * 60UL * 1000UL;
constexpr uint32_t kRtcFrequencyHz = 32768UL;
constexpr uint32_t kRtcCounterMask = 0x00FFFFFFUL;
volatile bool g_rtc_compare_fired = false;
#endif
bool g_dht20_ready = false;
uint16_t g_moisture_raw = 0;
int16_t g_temperature_c_x100 = plant_node::kTemperatureMissingX100;
uint16_t g_humidity_rh_x100 = plant_node::kHumidityMissingX100;

void logLine(const __FlashStringHelper* line) {
#if PLANT_NODE_ENABLE_SERIAL
  Serial.println(line);
#else
  (void)line;
#endif
}

void setStatusLed(bool on) {
  digitalWrite(LED_BUILTIN, on ? (kLedActiveLow ? LOW : HIGH) : (kLedActiveLow ? HIGH : LOW));
}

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

#if PLANT_NODE_LOWPOWER_RTC_WAIT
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

void rtcLowPowerWaitMs(uint32_t wait_ms) {
  uint32_t remaining_ms = wait_ms;
  while (remaining_ms > 0UL) {
    const uint32_t chunk_ms = remaining_ms > kRtcSleepChunkMs ? kRtcSleepChunkMs : remaining_ms;
    uint64_t ticks64 = (static_cast<uint64_t>(chunk_ms) * kRtcFrequencyHz + 999ULL) / 1000ULL;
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
      (void)sd_app_evt_wait();
    }

    remaining_ms -= chunk_ms;
  }
}
#endif

void lowPowerWaitMs(uint32_t wait_ms) {
  (void)sd_power_mode_set(NRF_POWER_MODE_LOWPWR);

#if PLANT_NODE_LOWPOWER_RTC_WAIT
  if (wait_ms >= 5UL) {
    rtcLowPowerWaitMs(wait_ms);
    return;
  }
#endif

  const uint32_t start_ms = millis();
  while ((uint32_t)(millis() - start_ms) < wait_ms) {
    (void)sd_app_evt_wait();
  }
}

uint16_t sampleMoistureRaw() {
  uint32_t sum = 0;
  for (uint8_t i = 0; i < plant_node::kSampleCount; ++i) {
    sum += analogRead(plant_node::kMoisturePin);
    delay(3);
  }
  return static_cast<uint16_t>(sum / plant_node::kSampleCount);
}

int16_t encodeTemperatureCenti(float temperature_c) {
  const long rounded = lroundf(temperature_c * 100.0f);
  if (rounded < INT16_MIN) {
    return INT16_MIN;
  }
  if (rounded > INT16_MAX) {
    return INT16_MAX;
  }
  return static_cast<int16_t>(rounded);
}

uint16_t encodeHumidityCenti(float humidity_rh) {
  float humidity_percent = humidity_rh;
  if (humidity_percent >= 0.0f && humidity_percent <= 1.0f) {
    humidity_percent *= 100.0f;
  }

  const long rounded = lroundf(humidity_percent * 100.0f);
  if (rounded < 0L) {
    return 0;
  }
  if (rounded > 10000L) {
    return 10000;
  }
  return static_cast<uint16_t>(rounded);
}

int16_t applyTemperatureCalibration(int16_t temperature_c_x100) {
  if (temperature_c_x100 == plant_node::kTemperatureMissingX100) {
    return temperature_c_x100;
  }

  const int32_t corrected =
      static_cast<int32_t>(temperature_c_x100) + plant_node::kTemperatureCalibrationOffsetX100;
  if (corrected < INT16_MIN) {
    return INT16_MIN;
  }
  if (corrected > INT16_MAX) {
    return INT16_MAX;
  }
  return static_cast<int16_t>(corrected);
}

uint16_t applyHumidityCalibration(uint16_t humidity_rh_x100) {
  if (humidity_rh_x100 == plant_node::kHumidityMissingX100) {
    return humidity_rh_x100;
  }

  const int32_t corrected =
      static_cast<int32_t>(humidity_rh_x100) + plant_node::kHumidityCalibrationOffsetX100;
  if (corrected < 0) {
    return 0;
  }
  if (corrected > 10000) {
    return 10000;
  }
  return static_cast<uint16_t>(corrected);
}

void setupDht20() {
  Wire.begin();
  delay(kDht20InitWarmupMs);

  int result = -1;
  g_dht20_ready = false;
  for (uint8_t attempt = 1; attempt <= kDht20InitAttempts; ++attempt) {
    result = g_dht20.begin();
    g_dht20_ready = (result == 0);
#if PLANT_NODE_ENABLE_SERIAL
    Serial.print(F("dht20 init attempt="));
    Serial.print(attempt);
    Serial.print(F("/"));
    Serial.print(kDht20InitAttempts);
    Serial.print(F(" result="));
    Serial.println(result);
#else
    (void)attempt;
#endif
    if (g_dht20_ready) {
      break;
    }
    delay(kDht20InitRetryDelayMs);
  }
}

void ensureDht20Ready() {
  if (g_dht20_ready) {
    return;
  }

  setupDht20();
}

void sampleEnvironment() {
  g_temperature_c_x100 = plant_node::kTemperatureMissingX100;
  g_humidity_rh_x100 = plant_node::kHumidityMissingX100;

  ensureDht20Ready();
  if (!g_dht20_ready) {
    logLine(F("dht20 unavailable"));
    return;
  }

  const float temperature_c = g_dht20.getTemperature();
  const float humidity_rh = g_dht20.getHumidity();

  if (isfinite(temperature_c)) {
    g_temperature_c_x100 = applyTemperatureCalibration(encodeTemperatureCenti(temperature_c));
  }
  if (isfinite(humidity_rh)) {
    g_humidity_rh_x100 = applyHumidityCalibration(encodeHumidityCenti(humidity_rh));
  }

#if PLANT_NODE_ENABLE_SERIAL
  Serial.print(F("temperature_c_x100="));
  Serial.println(g_temperature_c_x100);
  Serial.print(F("humidity_rh_x100="));
  Serial.println(g_humidity_rh_x100);
#endif
}

void setupPowerOptimizations() {
  (void)sd_power_mode_set(NRF_POWER_MODE_LOWPWR);

#if PLANT_NODE_FORCE_DCDC
  (void)sd_power_dcdc_mode_set(NRF_POWER_DCDC_ENABLE);
#if defined(SD_POWER_DCDC0_MODE_SET)
  (void)sd_power_dcdc0_mode_set(NRF_POWER_DCDC_ENABLE);
#endif
#endif

#if PLANT_NODE_LOWPOWER_RTC_WAIT
  initRtcSleepTimer();
#endif
}

void buildAdvertisementPayload(uint8_t (&payload)[kAdvPayloadBytes]) {
  uint8_t flags = 0;
  if (g_temperature_c_x100 != plant_node::kTemperatureMissingX100) {
    flags |= plant_node::kAdvFlagTemperatureValid;
  }
  if (g_humidity_rh_x100 != plant_node::kHumidityMissingX100) {
    flags |= plant_node::kAdvFlagHumidityValid;
  }

  payload[0] = static_cast<uint8_t>(plant_node::kManufacturerCompanyId & 0xFF);
  payload[1] = static_cast<uint8_t>((plant_node::kManufacturerCompanyId >> 8) & 0xFF);
  payload[2] = plant_node::kAdvPayloadVersion;
  payload[3] = flags;
  payload[4] = static_cast<uint8_t>(g_moisture_raw & 0xFF);
  payload[5] = static_cast<uint8_t>((g_moisture_raw >> 8) & 0xFF);
  payload[6] = static_cast<uint8_t>(static_cast<uint16_t>(g_temperature_c_x100) & 0xFF);
  payload[7] = static_cast<uint8_t>((static_cast<uint16_t>(g_temperature_c_x100) >> 8) & 0xFF);
  payload[8] = static_cast<uint8_t>(g_humidity_rh_x100 & 0xFF);
  payload[9] = static_cast<uint8_t>((g_humidity_rh_x100 >> 8) & 0xFF);
}

void refreshAdvertisementData() {
  uint8_t payload[kAdvPayloadBytes];
  buildAdvertisementPayload(payload);

  Bluefruit.Advertising.stop();
  Bluefruit.Advertising.clearData();
  Bluefruit.ScanResponse.clearData();
  Bluefruit.Advertising.addFlags(BLE_GAP_ADV_FLAGS_LE_ONLY_GENERAL_DISC_MODE);
  Bluefruit.Advertising.addName();
  Bluefruit.Advertising.addManufacturerData(payload, sizeof(payload));
  Bluefruit.Advertising.setType(BLE_GAP_ADV_TYPE_NONCONNECTABLE_SCANNABLE_UNDIRECTED);
  Bluefruit.Advertising.setInterval(160, 320);
  Bluefruit.Advertising.restartOnDisconnect(false);
}

void setupBle() {
  Bluefruit.begin();
  Bluefruit.autoConnLed(false);
  setupPowerOptimizations();
  Bluefruit.setName(plant_node::kDeviceName);
  Bluefruit.setTxPower(0);
  refreshAdvertisementData();
}

void runOneCycle() {
  const uint32_t cycle_start_ms = millis();

  logLine(F("boot/wake"));
  g_moisture_raw = sampleMoistureRaw();
  sampleEnvironment();
  refreshAdvertisementData();
#if PLANT_NODE_ENABLE_SERIAL
  Serial.print(F("moisture raw="));
  Serial.println(g_moisture_raw);
#endif

  logLine(F("adv start"));
  Bluefruit.Advertising.start(plant_node::kAdvTimeoutSeconds);
  setStatusLed(true);
  const uint32_t led_on_start_ms = millis();
  bool led_is_on = true;

  const uint32_t adv_start_ms = millis();
  while ((uint32_t)(millis() - adv_start_ms) < plant_node::kAdvWindowMs) {
    if (led_is_on && (uint32_t)(millis() - led_on_start_ms) >= kBleLedOnMs) {
      setStatusLed(false);
      led_is_on = false;
    }

    (void)sd_app_evt_wait();
  }

  if (led_is_on) {
    const uint32_t elapsed_led_ms = millis() - led_on_start_ms;
    if (elapsed_led_ms < kBleLedOnMs) {
      lowPowerWaitMs(kBleLedOnMs - elapsed_led_ms);
    }
    setStatusLed(false);
  }

  Bluefruit.Advertising.stop();
  logLine(F("adv stop"));

  logLine(F("sleep enter"));
  const uint32_t elapsed_ms = millis() - cycle_start_ms;
  const uint32_t sleep_ms = (elapsed_ms >= plant_node::kWakeIntervalMs)
                                ? 1000UL
                                : (plant_node::kWakeIntervalMs - elapsed_ms);
  lowPowerWaitMs(sleep_ms);
}

}  // namespace

void setup() {
#if PLANT_NODE_ENABLE_SERIAL
  Serial.begin(115200);
  const uint32_t serial_wait_start = millis();
  while (!Serial && (millis() - serial_wait_start < 1500UL)) {
    delay(10);
  }
#else
  Serial.end();
#endif

  analogReadResolution(12);
  pinMode(plant_node::kMoisturePin, INPUT);
  pinMode(LED_BUILTIN, OUTPUT);
  setStatusLed(false);
  initExtraLedsOff();
  setupDht20();

  setupBle();
}

void loop() {
  runOneCycle();
}
