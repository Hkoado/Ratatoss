# Ảnh kiểm thử thanh gạt giao diện

Chrome headless chụp trang mô phỏng `index.html?demo=paired-transfer&flow=1`. Tên máy và số liệu là dữ liệu mẫu.

| Trạng thái | Ảnh |
| --- | --- |
| Tắt, giao diện sáng mặc định | [Desktop 1440 px](sang-1440.png) |
| Bật, giao diện đen–cam | [Desktop 1440 px](toi-1440.png) |
| Tiêu điểm bàn phím trên thanh gạt | [Cận cảnh](thanh-gat-tieu-diem.png) |

Kiểm thử qua DevTools Protocol xác nhận bấm chuột đổi `aria-checked` từ `false` sang `true`, lưu `dark` vào `localStorage`, giữ trạng thái sau khi tải lại và phím Space bật tắt được thanh gạt khi có tiêu điểm.

[Thanh gạt trong UI Kit](../../ui-kit/docs/COMPONENT_DIMENSIONS.md) · [Giao diện Node](../../ui-integration.md#giao-diện-node)
