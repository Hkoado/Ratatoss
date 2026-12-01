# Ảnh kiểm thử Luồng truyền UI-05 · #129

Chromium chụp trang mô phỏng A/B/C/D với hai chiều rộng. Tên máy, tên tệp, mã lượt
và các mốc đều là dữ liệu mẫu.

| Tình huống | Desktop 1440 px | Mobile 390 px |
| --- | --- | --- |
| B vừa nhận vừa chuyển tiếp | [Desktop](forwarding-1440.png) | [Mobile](forwarding-390.png) |
| C mất kết nối, giữ 24 MiB đã xác minh | [Desktop](offline-1440.png) | [Mobile](offline-390.png) |
| C quay lại, đối chiếu kho và phát hiện batch cần tải lại | [Desktop](reconcile-1440.png) | [Mobile](reconcile-390.png) |
| C nhận tiếp và tăng lên 32 MiB đã xác minh | [Desktop](resume-1440.png) | [Mobile](resume-390.png) |
| C xác minh toàn tệp, D đang chờ xác minh | [Desktop](verified-1440.png) | [Mobile](verified-390.png) |
| Tổng quan và sơ đồ thu nhỏ | [Desktop](overview-1440.png) | [Mobile](overview-390.png) |
| B chuyển tiếp ở giao diện đen–cam | [Desktop](forwarding-dark-1440.png) | |

Sáu test UI Python đều đạt. Kiểm thử Chromium xác nhận thao tác chọn node bằng bàn phím,
tuyến đang chạy đứng yên khi bật giảm chuyển động, tiến độ được giữ khi C ngắt mạng và
hai khung nhìn vừa chiều rộng. Renderer đọc mẫu theo hợp đồng #131. Kiểm thử Chromium cũng thử trực tiếp fixture #131, gồm giá trị chưa đo và cạnh đứng yên khi không có mốc snapshot. Tích hợp API thật thuộc phần sau của #123.

[Cách mở demo](../../ui-integration.md#demo-luồng-truyền-ui-05-129) · [Issue #129](https://github.com/Hkoado/Ratatoss/issues/129)
