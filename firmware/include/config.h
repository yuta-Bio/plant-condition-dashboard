#pragma once

#include <Arduino.h>

namespace plant_node {

#ifndef PLANT_NODE_DEVICE_NAME
#define PLANT_NODE_DEVICE_NAME "PNFAST1"
#endif

constexpr const char* kDeviceName = PLANT_NODE_DEVICE_NAME;
constexpr uint16_t kManufacturerCompanyId = 0xFFFF;
constexpr uint8_t kAdvPayloadVersion = 1;
constexpr uint8_t kAdvFlagTemperatureValid = 0x01;
constexpr uint8_t kAdvFlagHumidityValid = 0x02;

#ifdef PLANT_NODE_WAKE_INTERVAL_MS
constexpr uint32_t kWakeIntervalMs = PLANT_NODE_WAKE_INTERVAL_MS;
#else
constexpr uint32_t kWakeIntervalMs = 60UL * 60UL * 1000UL;  // 1 hour
#endif
constexpr uint32_t kAdvWindowMs = 3UL * 1000UL;             // keep the XIAO visible long enough for the Pi scan/decode cycle
constexpr uint16_t kAdvTimeoutSeconds = 3;                  // keep Bluefruit timeout aligned with the firmware-side advertising window

constexpr uint8_t kSampleCount = 5;
constexpr uint8_t kMoisturePin = A0;
constexpr uint8_t kDht20I2cAddress = 0x38;
constexpr int16_t kTemperatureMissingX100 = INT16_MIN;
constexpr uint16_t kHumidityMissingX100 = 0xFFFF;
constexpr int16_t kTemperatureCalibrationOffsetX100 = -138;
constexpr int16_t kHumidityCalibrationOffsetX100 = 594;

}  // namespace plant_node
