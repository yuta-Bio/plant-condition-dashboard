#include <Arduino.h>
#include <DFRobot_DHT20.h>
#include <Wire.h>
#include <bluefruit.h>
#include <nrf_soc.h>

#include "config.h"

namespace {

DFRobot_DHT20 g_dht20(&Wire, plant_node::kDht20I2cAddress);
constexpr uint8_t kDonePin = A1;
constexpr uint32_t kStartupDoneLowMs = 50UL;
constexpr uint32_t kBleLedOnMs = 1000UL;
constexpr uint32_t kDonePulseHighMs = 100UL;
constexpr uint32_t kDonePulseLowMs = 100UL;
constexpr bool kLedActiveLow = true;
constexpr bool kDoneActiveHigh = true;
constexpr uint8_t kAdvPayloadBytes = 10;

bool g_dht20_ready = false;
uint16_t g_moisture_raw = 0;
int16_t g_temperature_c_x100 = plant_node::kTemperatureMissingX100;
uint16_t g_humidity_rh_x100 = plant_node::kHumidityMissingX100;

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

void setDonePin(bool high) {
  digitalWrite(kDonePin, high == kDoneActiveHigh ? HIGH : LOW);
}

void setupPowerOptimizations() {
  (void)sd_power_mode_set(NRF_POWER_MODE_LOWPWR);
  (void)sd_power_dcdc_mode_set(NRF_POWER_DCDC_ENABLE);
#if defined(SD_POWER_DCDC0_MODE_SET)
  (void)sd_power_dcdc0_mode_set(NRF_POWER_DCDC_ENABLE);
#endif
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
  delay(20);
  g_dht20_ready = (g_dht20.begin() == 0);
}

void ensureDht20Ready() {
  if (!g_dht20_ready) {
    setupDht20();
  }
}

void sampleEnvironment() {
  g_temperature_c_x100 = plant_node::kTemperatureMissingX100;
  g_humidity_rh_x100 = plant_node::kHumidityMissingX100;

  ensureDht20Ready();
  if (!g_dht20_ready) {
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

void runBleWindow() {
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
    setStatusLed(false);
  }

  Bluefruit.Advertising.stop();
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

  analogReadResolution(12);
  pinMode(plant_node::kMoisturePin, INPUT);
  pinMode(LED_BUILTIN, OUTPUT);
  setStatusLed(false);
  initExtraLedsOff();

  setupDht20();
  g_moisture_raw = sampleMoistureRaw();
  sampleEnvironment();

  setupBle();
  refreshAdvertisementData();
}

void loop() {
  runBleWindow();
  pulseDoneUntilPowerCut();
}
