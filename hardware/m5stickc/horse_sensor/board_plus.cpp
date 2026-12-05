// M5StickC Plus: AXP192 power, MPU6886 IMU.
#include "board.h"

#if CONFIG_IDF_TARGET_ESP32

#include <Wire.h>

static const uint8_t MPU6886_ADDR = 0x68;
static const uint8_t FIFO_COUNT_H = 0x72;
static const uint8_t FIFO_R_W = 0x74;
static const uint8_t INT_STATUS = 0x3A;
static const int FIFO_SAMPLE_BYTES = 14;  // 2 bytes each: ax,ay,az,temp,gx,gy,gz

const unsigned long SAMPLE_INTERVAL_US = 4000;  // 250 Hz = 4ms per sample

void boardBegin() {
  M5.begin(true, true, false);
  M5.IMU.Init();
  M5.IMU.SetAccelFsr(M5.IMU.AFS_16G);
  M5.IMU.enableFIFO(M5.IMU.ODR_250Hz);
  M5.IMU.resetFIFO();
}

void setScreenBrightness(int level) {
  M5.Axp.ScreenBreath(level);
}

// AXP192 power-input-status register: bit 5 = VBUS present (USB plugged in).
bool isUsbPowered() {
  return (M5.Axp.Read8bit(0x00) & 0x20) != 0;
}

// AXP192 power-operation-mode register: bit 6 = battery actively charging.
// Distinct from "plugged in but already full" — useful for accurate labeling.
bool isChargingActive() {
  return (M5.Axp.Read8bit(0x01) & 0x40) != 0;
}

float getBatteryVoltage() {
  return M5.Axp.GetBatVoltage();
}

int imuSamplesAvailable() {
  Wire1.beginTransmission(MPU6886_ADDR);
  Wire1.write(FIFO_COUNT_H);
  Wire1.endTransmission(false);
  Wire1.requestFrom((uint8_t)MPU6886_ADDR, (uint8_t)2);
  uint16_t count = (Wire1.read() << 8) | Wire1.read();
  return count / FIFO_SAMPLE_BYTES;
}

void imuReadSample(int16_t v[6]) {
  uint8_t buf[FIFO_SAMPLE_BYTES];
  Wire1.beginTransmission(MPU6886_ADDR);
  Wire1.write(FIFO_R_W);
  Wire1.endTransmission(false);
  Wire1.requestFrom((uint8_t)MPU6886_ADDR, (uint8_t)FIFO_SAMPLE_BYTES);
  for (int i = 0; i < FIFO_SAMPLE_BYTES; i++) {
    buf[i] = Wire1.read();
  }

  v[0] = (int16_t)((buf[0]  << 8) | buf[1]);
  v[1] = (int16_t)((buf[2]  << 8) | buf[3]);
  v[2] = (int16_t)((buf[4]  << 8) | buf[5]);
  // buf[6..7] = temp, skip
  v[3] = (int16_t)((buf[8]  << 8) | buf[9]);
  v[4] = (int16_t)((buf[10] << 8) | buf[11]);
  v[5] = (int16_t)((buf[12] << 8) | buf[13]);
}

bool imuOverflowed() {
  Wire1.beginTransmission(MPU6886_ADDR);
  Wire1.write(INT_STATUS);
  Wire1.endTransmission(false);
  Wire1.requestFrom((uint8_t)MPU6886_ADDR, (uint8_t)1);
  uint8_t status = Wire1.read();
  return (status >> 4) & 0x01;  // Bit 4 = FIFO overflow
}

void imuReset() {
  M5.IMU.resetFIFO();
}

float imuAccelRes() {
  return M5.IMU.aRes;
}

float imuGyroRes() {
  return M5.IMU.gRes;
}

#endif
