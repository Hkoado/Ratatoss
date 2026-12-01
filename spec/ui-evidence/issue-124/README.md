# Ảnh kiểm thử giao diện sáng và tối · #124

Ảnh chụp trong Chromium, từ trang demo dùng dữ liệu tổng hợp. Bảy ảnh desktop ở 1440 × 1050 px. Ảnh gửi tệp trên mobile ở 390 × 1050 px. Tên thiết bị, mã nhận diện, tệp và kết quả đều là dữ liệu mẫu.

| Ảnh | Nội dung |
| --- | --- |
| [Thiết bị](01-thiet-bi.png) | Máy mẫu và các cặp đang hoạt động |
| [Gửi tệp](02-gui-tep.png) | Tệp mẫu 8 MiB và hai thiết bị đã ghép được chọn |
| [Nhận lời mời](03-nhan-loi-moi.png) | Nguồn, tên tệp, dung lượng và quyết định nhận |
| [Xác nhận relay](04-xac-nhan-relay.png) | Máy nhận chọn chuyển đường hoặc tiếp tục chờ |
| [Tiến độ khi mất kết nối](05-tien-do-mat-ket-noi.png) | Máy nhận giữ 4/8 batch đã xác minh |
| [Kết quả từng đích](06-ket-qua-tung-dich.png) | Một đích có SHA-256 khớp tệp mẫu, một đích từ chối |
| [Gửi tệp trên mobile](07-gui-tep-mobile.png) | Bố cục màn hình dọc tại chiều rộng 390 px |
| [Gửi tệp ở giao diện tối](08-gui-tep-giao-dien-toi.png) | Giao diện đen–cam sau khi bấm nút chuyển giao diện |

Sáu test UI Python và ca trình duyệt đều đạt. Ca trình duyệt kiểm thử ghép, hủy ghép, chọn nhiều đích, nhận/từ chối, xác nhận relay, lỗi, tải lại trang, trạng thái từng đích và SHA-256. Chromium kiểm tra giao diện tối được giữ khi tải lại và xác nhận màn Gửi chọn Máy B đang ACTIVE từ mẫu API #126. Phiên demo không gọi API thật. Luồng truyền giữa hai thiết bị thật đang chờ hợp đồng #123.

[Cách mở demo](../../ui-integration.md#demo-ui-gửinhận-theo-thiết-bị-đã-ghép-124) · [Issue #124](https://github.com/Hkoado/Ratatoss/issues/124) · [Hợp đồng API #123](https://github.com/Hkoado/Ratatoss/issues/123)
