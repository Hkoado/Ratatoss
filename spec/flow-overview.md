# Luồng hoạt động Ratatoss

[Mở bản PDF trước ADR 0003](../output/pdf/Ratatoss-so-do-luong-hoat-dong.pdf)

**Phạm vi:** Một bản chính thức có PLARS. [Phạm vi phát hành và phần mở rộng](governance/adr/0001-single-release.md)

**Thiết kế triển khai:** Luồng tệp lớn theo [ADR 0003](governance/adr/0003-direct-transfer-preference.md). Xem trạng thái tích hợp tại [#9](https://github.com/Hkoado/Ratatoss/issues/9) và [#10](https://github.com/Hkoado/Ratatoss/issues/10).

## 1. Ghép thiết bị và gửi lời mời

```mermaid
flowchart LR
    A["Ghi danh Node"] --> B["Hai bên xác nhận ghép"]
    B --> C["Nguồn chọn tệp và thiết bị đã ghép"]
    C --> D["Controller gửi offer riêng cho từng đích"]
    D --> E["Đích chọn nơi lưu và xác nhận nhận"]
    E --> F["Đích đủ điều kiện để được xét cấp việc"]
```

Quyền chuyển tiếp được bật riêng cho từng lượt gửi và mặc định tắt. [Ghi danh và ghép cặp · Job và consent](../docs/control-protocol.md)

## 2. Chọn tuyến và truyền batch

```mermaid
flowchart LR
    A["Đích còn thiếu batch"] --> B["Tìm nguồn online có batch đã xác minh"]
    B --> C["Ước lượng ETA theo goodput, tải, slot và nghẽn chung"]
    C --> D["Giữ năng lực gieo batch, ưu tiên ETA ngắn hơn khi tranh chấp phần còn lại"]
    D --> F{"Có đường trực tiếp?"}
    F -- "Có" --> E["Tái sử dụng kết nối theo cặp, truyền, kiểm hash, lưu bền và ACK từng batch"]
    F -- "Hết lựa chọn trực tiếp" --> G["Hiện lý do và đề nghị chuyển relay tại đích"]
    G -- "Đích xác nhận" --> E
    E --> A
```

Sau ACK, B có thể chuyển batch vừa xác minh cho C trong khi vẫn nhận batch khác từ A. Đích đang chờ chuyển relay có trạng thái riêng. Lịch chia chẵn/lẻ dùng làm đối chứng benchmark. [ADR 0003](governance/adr/0003-direct-transfer-preference.md)

## 3. Phục hồi và hoàn tất

```mermaid
flowchart LR
    A["Phiên lỗi"] --> C["Giữ batch hợp lệ, chỉ giao lại phần thiếu"]
    B["Đích kết nối lại hoặc khởi động lại"] --> G["Đối chiếu dữ liệu trên đĩa"]
    G --> C
    D["Đủ batch"] --> E["Ghép tệp, kiểm SHA-256 toàn tệp và lưu bền"]
    E --> F["Gửi receipt về controller"]
```

Từng đích hoàn tất khi có receipt xác minh riêng. Ghi thời gian tới receipt của từng đích. Makespan vẫn tính từ lệnh chạy sau consent đến receipt của đích cuối. [Khởi động lại và mất kết nối](../docs/storage-and-recovery.md#khởi-động-lại-và-mất-kết-nối) · [Thu thập và lưu bằng chứng](../docs/experiments.md#thu-thập-và-lưu-bằng-chứng)
