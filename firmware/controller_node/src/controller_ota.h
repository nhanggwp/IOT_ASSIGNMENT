#pragma once
#define HP_OTA_STR1(x) #x
#define HP_OTA_STR(x) HP_OTA_STR1(x)

namespace ota {
constexpr char version[] = "1." HP_OTA_STR(HP_OTA_MINOR);
void start();
}
