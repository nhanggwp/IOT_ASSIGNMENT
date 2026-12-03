# T14 – Cập nhật controller HomePilot qua CoreIOT

> **Target chính cho demo: Yolo:Bit S3 (ESP32-S3, 16 MB)** — env `yolobit_ota_usb` (1.0) và
> `yolobit_ota_wifi` (1.1), bảng phân vùng `default_16MB.csv` (hai slot app0/app1 6.25 MB + otadata).
> Title gói trên CoreIOT: `HomePilot-controller-yolobit_s3`. Tên board nằm trong title và trong
> marker nhận dạng, nên gói build cho `esp32dev` bị board S3 từ chối và ngược lại.
> Device CoreIOT riêng cho controller: `HomePilot-Controller` (profile `default`), token khác token gateway.
> Cách thay thế `ota_usb`/`ota_wifi` cho ESP32 classic vẫn giữ, nhưng đề bài yêu cầu ESP32-S3 nên demo dùng env S3.
> Đây là OTA của CoreIOT (ThingsBoard OTA updates): gói upload lên CoreIOT, board tự tải qua
> HTTPS `/api/v1/{token}/firmware` — không có web server OTA riêng hay ArduinoOTA.

Thiết bị demo là **ESP32 riêng chạy controller_node**. Theo thiết kế HomePilot, Yolo:Bit là node cảm biến. Thiết kế chỉ ghi “ESP32”, nên hai target dưới sử dụng profile `esp32dev` của repo cho ESP32 classic. Bản USB 1.0 đã có OTA client. Bản 1.1 dùng cùng mạch và chức năng, có số phiên bản khác để kiểm chứng đường cập nhật. LED RGB đã có sẵn trong firmware của nhóm. Sensor, gateway và broker MQTT nội bộ vẫn dùng luồng hiện có. T14 dùng kết nối HTTPS trực tiếp từ controller đến CoreIOT.

## Khi chỉ nộp source

Commit file mẫu `src/secrets_example.h` với giá trị minh họa. Bạn có thể tạo nhánh, commit và push ngay, kể cả khi chưa có board hoặc tài khoản CoreIOT. Các bước bên dưới dành cho hôm kiểm thử. Mục 12 của `docs/HARDWARE_TESTING.md` ghi cách lắp khác, dùng Yolo:Bit S3 làm controller. Xác nhận model trên module của controller trước khi nạp.

| Macro trong secrets.h | Lấy giá trị ở đâu |
|---|---|
| HP_WIFI_SSID / HP_WIFI_PASSWORD | Tên và mật khẩu mạng Wi-Fi mà ESP32 sẽ kết nối. |
| HP_MQTT_HOST / HP_MQTT_PORT | IP LAN của máy chạy broker Mosquitto của nhóm và cổng listener. Nếu dùng cấu hình mặc định của repo, cổng là 1883. |
| HP_MQTT_USER / HP_MQTT_PASSWORD | Tài khoản do nhóm cấu hình trên broker. Chỉ để trống nếu broker cho phép kết nối ẩn danh. |
| HP_OTA_HOST | Hostname của tenant CoreIOT, ví dụ `app.coreiot.io`. Bỏ tiền tố https:// và đường dẫn. |
| HP_OTA_TOKEN | Access token của device đại diện cho controller trên CoreIOT. Xem Devices → chọn controller → Credentials/Copy access token. Token của gateway là thông tin xác thực riêng. |

Khi chuẩn bị demo, nếu đã có `src/secrets.h`, giữ cấu hình đang dùng và bổ sung `HP_OTA_HOST`, `HP_OTA_TOKEN` từ file mẫu vào bản cục bộ. Repo đã ignore secrets.h.

## 1. Chuẩn bị trên Mac và CoreIOT

1. Xác nhận đúng board trên bàn và sơ đồ chân theo `docs/HARDWARE_WIRING.md`. Hai target OTA kế thừa pin của `esp32dev`, dùng bảng phân vùng Arduino `min_spiffs.csv` có hai app slot. Nếu board thực tế là Yolo:Bit hoặc ESP32-S3, cần chọn lại pin, kích thước flash, tên gói tương ứng và kiểm tra trước khi flash. Nạp USB có thể thay thế firmware và bảng phân vùng đang có. Sao lưu chương trình/dữ liệu cần giữ.
2. Mở CoreIOT của lớp, chọn hoặc tạo một **device riêng cho controller OTA**, có device profile phù hợp. Vào thông tin xác thực của device và sao chép Access Token. Để trống mục firmware được gán cho device và profile trước khi chạy bản 1.0. Gateway có thể giữ nguyên device/token riêng.
3. Từ thư mục gốc repo, chạy các lệnh dưới. Nếu Mac đã có PlatformIO trong VS Code, mở PlatformIO Core CLI, hoặc dùng `export PATH="$HOME/.platformio/penv/bin:$PATH"`. Nếu chưa cài và đã có Homebrew, dùng `brew install platformio`.

~~~bash
cd firmware/controller_node
cp -n src/secrets_example.h src/secrets.h
open -e src/secrets.h
~~~

4. Điền Wi-Fi 2.4 GHz, mật khẩu, cấu hình MQTT LAN đang dùng, `HP_OTA_HOST` (hostname, mặc định `app.coreiot.io`) và `HP_OTA_TOKEN`. Nếu secrets.h cũ chưa có hai macro OTA, thêm từ file mẫu. HTTPS cần phân giải DNS, đồng bộ giờ qua NTP và xác thực chứng chỉ. Firmware dùng CA bundle của SDK nếu có. Khi cần CA riêng, lấy **root CA** từ quản trị viên hoặc chuỗi chứng chỉ đã xác minh trên Mac. Khai báo trong secrets.h như sau, thay dòng minh họa bằng dữ liệu PEM đầy đủ.

~~~cpp
static const char coreiotRoot[] = R"PEM(-----BEGIN CERTIFICATE-----
...base64 cua root CA...
-----END CERTIFICATE-----)PEM";
#define HP_OTA_CA_PEM coreiotRoot
~~~

5. Build cả hai target với cùng secrets và kiểm tra kết quả trước khi nạp. Secrets thực được nhúng trong firmware. Giữ file BIN trong tenant của nhóm, che token khi quay video, chỉ đưa mã nguồn và file cấu hình mẫu lên GitHub.

~~~bash
pio run -e ota_usb -e ota_wifi
shasum -a 256 .pio/build/ota_wifi/firmware.bin
wc -c < .pio/build/ota_wifi/firmware.bin
pio device list
~~~

## 2. Nạp bản gốc bằng USB

1. Cắm đúng controller qua USB. Đóng Serial Monitor khác đang dùng cổng. Điền cổng thực từ `pio device list` nếu Mac có nhiều board.

~~~bash
pio run -e ota_usb -t upload
pio device monitor -b 115200
~~~

2. Tìm dòng `HomePilot controller node 1.0` và log OTA có `version=1.0` với telemetry HTTP 2xx. Trên CoreIOT → device → Latest telemetry, chụp `current_fw_title`, `current_fw_version=1.0`. Dùng IP ghi ở Serial để mở `http://<IP-board>/status`, kiểm tra trường `firmware`. Mac và ESP32 phải cùng LAN khi dùng đường dẫn này.
3. Để chứng minh cập nhật không dây, đóng monitor, rút cáp dữ liệu và cấp nguồn board bằng adapter/power bank, hoặc giữ USB chỉ để thu log. Xác nhận controller đã kết nối lại trước khi gán gói mới.

## 3. Gán bản mới và đo

Trong CoreIOT, mở **OTA updates / OTA packages**, chọn thêm gói và điền:

| Trường | Giá trị |
|---|---|
| Type | Firmware |
| Device profile | Cùng profile với controller |
| Title | `HomePilot-controller-esp32dev` |
| Version | `1.1` |
| File | `firmware/controller_node/.pio/build/ota_wifi/firmware.bin` tính từ gốc repo |
| Checksum | SHA256 của đúng file trên. Nếu giao diện tự tính, đối chiếu với `shasum` |

Trong mục firmware của **device controller**, chọn gói vừa tạo và lưu. Ghi lại thời điểm gán. Controller kiểm tra khoảng 30 giây một lần. Nó so khớp title, chỉ chấp nhận bản mới hơn trong dải 1.N, kiểm tra kích thước, SHA256, dấu nhận dạng board/version trong binary và tính hợp lệ của ESP image. Firmware được ghi vào slot còn lại. Chỉ sau các kiểm tra mới đổi slot khởi động. Phiên bản dự kiến được giữ trong NVS qua reboot.

Theo dõi telemetry `fw_state`: DOWNLOADING → DOWNLOADED → VERIFIED → UPDATING → UPDATED. Trạng thái UPDATED do firmware báo **sau reboot** khi version khớp với bản dự kiến. Latest telemetry thường chỉ hiện mẫu cuối; xem lịch sử để lấy từng mốc. Mở lại /status, chụp `firmware = 1.1`, thử điều khiển đèn hoặc quạt qua giao diện sẵn có. Thời gian từ lúc gán đến UPDATED bao gồm thời gian chờ poll; ghi rõ hai mốc khi so sánh.

## 4. Bằng chứng cho báo cáo

| Kịch bản | Kết quả cần quan sát | Kết quả đo |
|---|---|---|
| Trước OTA | CoreIOT và /status cùng hiện 1.0 | Điền sau demo |
| Gán đúng gói 1.1 | Có reboot, CoreIOT báo UPDATED, /status hiện 1.1 | Ghi thời điểm gán, UPDATED và thời gian chênh lệch |
| Giữ nguyên gói đã cài | Sau ít nhất hai lần poll, board vẫn ở 1.1, không reboot thêm | Ghi uptime/log |
| Mất mạng trong lúc tải (thử trước ca thành công) | Nếu tải chưa xong, bản cũ vẫn chạy; khi có mạng lại, client thử lại | Ghi version và log thực tế |
| Điều khiển sau OTA | LED/quạt phản hồi lệnh như trước | Ghi kết quả quan sát |

Nếu thấy HTTP 401, kiểm tra token/tenant. Nếu không thấy log telemetry, kiểm tra Wi-Fi, đồng bộ giờ, cấu hình TLS và RAM. Nếu metadata trả 200 nhưng không tải, kiểm tra assignment, title và version. Lỗi checksum, sai nhãn binary hoặc thiếu slot sẽ xuất hiện ở Serial/telemetry. Sau lỗi cài đặt, chu kỳ thử lại khoảng 150 giây. Chưa có cơ chế tự phục hồi khi firmware mới boot được nhưng chức năng ứng dụng bị lỗi; có thể nạp lại bản gốc bằng USB.

Trong mẫu báo cáo, điền T14 ở bảng phân công, bảng tự đánh giá, mục 2.4 và 3.6.3. Đưa số đo, ảnh/log/video thật vào Chương 4, trỏ Chương 6 tới hướng dẫn này. Theo đề bài, ghi rõ AI đã hỗ trợ viết mã và hướng dẫn, cùng phần thành viên tự kiểm tra. Video của nhóm nên có cảnh gán gói, board chỉ dùng nguồn và phiên bản sau cập nhật.

## Tài liệu

- [ThingsBoard – OTA Updates](https://thingsboard.io/docs/user-guide/ota-updates/)
- [ThingsBoard – HTTP Device API](https://thingsboard.io/docs/reference/http-api/)
- [Espressif – OTA API](https://docs.espressif.com/projects/esp-idf/en/stable/esp32s3/api-reference/system/ota.html)

## Chuẩn bị cấu hình trước khi demo

Cấu hình chạy thực tế được lưu trong
`firmware/controller_node/src/secrets.h` trên máy của người nạp board.

- Nếu chưa có `secrets.h`, sao chép từ `secrets_example.h`.
- Nếu đã có `secrets.h`, bổ sung các macro OTA còn thiếu từ file mẫu.
- `HP_WIFI_SSID` và `HP_WIFI_PASSWORD` là thông tin Wi-Fi của ESP32.
- `HP_MQTT_HOST` là IP LAN của máy chạy broker MQTT của nhóm.
- `HP_OTA_HOST` là hostname CoreIOT, ví dụ `app.coreiot.io`.
- `HP_OTA_TOKEN` là access token của device controller trên CoreIOT.

Repo đã bỏ qua `secrets.h` bằng `.gitignore`. Chỉ commit cấu hình mẫu.

Khi kiểm thử, ghi lại phiên bản trước và sau cập nhật, trạng thái
`UPDATED` trên CoreIOT và thời gian cập nhật thực tế.
