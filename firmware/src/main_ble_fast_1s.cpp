#include <Arduino.h>
#include <bluefruit.h>

namespace {

constexpr const char* kServiceUuid = "0000180c-0000-1000-8000-00805f9b34fb";
constexpr const char* kMoistureCharUuid = "00002a56-0000-1000-8000-00805f9b34fb";
BLEService g_service(kServiceUuid);
BLECharacteristic g_moisture_char(kMoistureCharUuid);

constexpr uint8_t kMoisturePin = A0;
constexpr uint8_t kSampleCount = 5;
constexpr uint32_t kSendIntervalMs = 1000UL;
constexpr bool kLedActiveLow = true;
constexpr const char* kDeviceName = "PNFAST1";

volatile bool g_connected = false;
uint32_t g_next_send_ms = 0;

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

uint16_t sampleMoistureRaw() {
  uint32_t sum = 0;
  for (uint8_t i = 0; i < kSampleCount; ++i) {
    sum += analogRead(kMoisturePin);
    delay(3);
  }
  return static_cast<uint16_t>(sum / kSampleCount);
}

void connectCallback(uint16_t conn_handle) {
  (void)conn_handle;
  g_connected = true;
}

void disconnectCallback(uint16_t conn_handle, uint8_t reason) {
  (void)conn_handle;
  (void)reason;
  g_connected = false;
}

void setupBle() {
  Bluefruit.begin();
  Bluefruit.autoConnLed(false);
  Bluefruit.setName(kDeviceName);
  Bluefruit.setTxPower(4);
  Bluefruit.Periph.setConnectCallback(connectCallback);
  Bluefruit.Periph.setDisconnectCallback(disconnectCallback);

  g_service.begin();

  g_moisture_char.setProperties(CHR_PROPS_READ | CHR_PROPS_NOTIFY);
  g_moisture_char.setPermission(SECMODE_OPEN, SECMODE_NO_ACCESS);
  g_moisture_char.setFixedLen(2);
  g_moisture_char.begin();
  g_moisture_char.write16(0);

  Bluefruit.Advertising.stop();
  Bluefruit.Advertising.clearData();
  Bluefruit.ScanResponse.clearData();
  Bluefruit.Advertising.addFlags(BLE_GAP_ADV_FLAGS_LE_ONLY_GENERAL_DISC_MODE);
  Bluefruit.Advertising.addService(g_service);
  Bluefruit.Advertising.addName();
  Bluefruit.Advertising.setType(BLE_GAP_ADV_TYPE_CONNECTABLE_SCANNABLE_UNDIRECTED);
  Bluefruit.Advertising.setInterval(160, 244);
  Bluefruit.Advertising.restartOnDisconnect(true);
  Bluefruit.Advertising.start(0);
}

}  // namespace

void setup() {
  Serial.begin(115200);
  delay(300);

  analogReadResolution(12);
  pinMode(kMoisturePin, INPUT);
  pinMode(LED_BUILTIN, OUTPUT);
  setStatusLed(false);
  initExtraLedsOff();

  setupBle();
  Serial.print("fast ble name=");
  Serial.println(kDeviceName);
  Serial.print("fast service uuid=");
  Serial.println(kServiceUuid);
  Serial.print("fast char uuid=");
  Serial.println(kMoistureCharUuid);
  g_next_send_ms = millis();
}

void loop() {
  const uint32_t now_ms = millis();
  if ((int32_t)(now_ms - g_next_send_ms) < 0) {
    delay(10);
    return;
  }

  g_next_send_ms = now_ms + kSendIntervalMs;
  const uint16_t raw = sampleMoistureRaw();

  g_moisture_char.write16(raw);
  if (g_connected) {
    g_moisture_char.notify16(raw);
  }

  setStatusLed(true);
  delay(20);
  setStatusLed(false);

  Serial.print("fast raw=");
  Serial.println(raw);
}
