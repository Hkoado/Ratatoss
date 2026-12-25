# Đặc tả Ratatoss

## Chuẩn bị đặc tả

1. Đối chiếu brief, thiết kế và kế hoạch gốc để xác định phạm vi của API, cơ sở dữ liệu và vận hành.
2. Đặt đặc tả triển khai trong `spec/` và lập bộ đối chiếu SHA-256 cho toàn bộ tệp gốc trong `docs/` và `plan/`.
3. Kiểm tra tính nhất quán của đặc tả với nguồn, ghi rõ điểm chưa có bằng chứng và xác minh các tệp gốc sau khi hoàn tất.

## Tài liệu triển khai

| Mục | Phạm vi |
| --- | --- |
| [Quản trị](governance/README.md) | Thứ tự thẩm quyền, quy tắc bằng chứng, quy trình đề xuất thay đổi và kiểm tra tệp gốc |
| [Danh tính, khám phá và controller trên máy gửi](governance/adr/0004-device-identity-discovery.md) | Đề xuất cho #98: danh tính cục bộ, ghép bằng mã một lần, kênh điều khiển Tailcat, controller theo máy gửi |
| [Phân phối tệp lớn và chuyển relay](governance/adr/0003-direct-transfer-preference.md) | Gieo batch qua peer, ưu tiên theo từng đích, tái sử dụng kết nối và xác nhận relay |
| [Thứ tự tích hợp PLARS](governance/adr/0002-plars-integration-order.md) | Quyết định R1.3 → R2.1 → R1.4 → R2.2 cho bản chính thức |
| [Phạm vi phát hành](governance/adr/0001-single-release.md) | Bản chính thức có PLARS, nghiệm thu và phần mở rộng |
| [Sơ đồ hoạt động](flow-overview.md) · [PDF trước ADR 0003](../output/pdf/Ratatoss-so-do-luong-hoat-dong.pdf) | Ghép thiết bị, chọn tuyến, truyền batch và phục hồi |
| [API](api/) | Hợp đồng giao tiếp |
| [Cơ sở dữ liệu](db/) | Mô hình dữ liệu và các bất biến khi lưu trữ |
| [Vận hành](operations/) | Cấu hình, triển khai và kiểm tra vận hành |
| [Bàn giao cho nhóm](operations/team-handoff.md) | Phạm vi nền, issue, phụ thuộc và bằng chứng |
| [Lab Croc](operations/croc-lab.md) | Binary đã kiểm, fixture tái tạo và smoke loopback cho R0.1 |
| [Bộ cài Windows](operations/windows-installer.md) | Đóng gói, mở Web/CLI bằng shortcut, cập nhật và nghiệm thu trên máy sạch |
| [Tích hợp giao diện](ui-integration.md) | UI Kit v1.2, điểm mở demo và thứ tự ưu tiên khi nối giao diện với Node |
| [Anchor điều phối dự phòng](governance/adr/0005-anchor-continuity.md) | Đề xuất cho #98: một anchor mỗi job, dự phòng theo hạng, epoch fencing, lease thay thế và thời hạn chờ máy vắng |
| [Thiết kế anchor và bàn giao](operations/anchor-continuity-design.md) | Máy trạng thái, thứ hạng dự phòng, lease thay thế, thời hạn chờ, dựng lại trạng thái job, ma trận lỗi và hợp đồng đề xuất |
| [Dự phòng máy chủ trung gian](governance/adr/0006-mediation-outage-fallback.md) | Đề xuất cho #156 về điểm hẹn Croc, chế độ local trên LAN và DERP |
| [Đồng ý trước khi chuyển qua relay](governance/adr/0007-advance-relay-consent.md) | Đồng ý theo offer và profile, ngưỡng mời 30 giây và kích hoạt 60 giây |

Các mục trong `spec/` ghi rõ nguồn và phân biệt yêu cầu gốc, quyết định đã duyệt, đề xuất triển khai và kết quả đã kiểm chứng. Trước khi sử dụng hoặc sửa đặc tả, áp dụng [quy tắc quản trị](governance/README.md).
