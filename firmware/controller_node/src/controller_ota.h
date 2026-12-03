#pragma once
#define HP_OTA_STR1(x) #x
#define HP_OTA_STR(x) HP_OTA_STR1(x)

namespace ota {
constexpr char version[] = "1." HP_OTA_STR(HP_OTA_MINOR);
void start();
// True only when the running image was installed by a CoreIOT OTA update that
// reported UPDATED (recorded in NVS), never for a USB flash of the same version.
bool viaOta();
// Label of the app partition running now ("app0" / "app1").
const char* runningSlot();
}
