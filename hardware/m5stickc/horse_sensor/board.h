#ifndef BOARD_H
#define BOARD_H

// Everything that differs between stick models. Each model implements this in
// its own board_*.cpp; Arduino compiles every .cpp in the sketch folder, so
// each of those files is wrapped in a matching target check.

#include <Arduino.h>

#if CONFIG_IDF_TARGET_ESP32
#include <M5StickCPlus.h>
#else
#error "Unsupported board: add a board_*.cpp for this target"
#endif

extern const unsigned long SAMPLE_INTERVAL_US;

void boardBegin();

void setScreenBrightness(int level);

bool isUsbPowered();
bool isChargingActive();
float getBatteryVoltage();

int imuSamplesAvailable();
void imuReadSample(int16_t v[6]);  // ax, ay, az, gx, gy, gz
bool imuOverflowed();
void imuReset();
float imuAccelRes();  // g per count
float imuGyroRes();   // deg/s per count

#endif
