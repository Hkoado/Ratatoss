# Smoke phát triển R1.3 trên một máy Windows

[#9](https://github.com/Hkoado/Ratatoss/issues/9) · R1.3 · `node-ui`. Ca lịch cố định theo [ADR 0002](../../../spec/governance/adr/0002-plars-integration-order.md) và [hồ sơ đầu vào #69](../r13-preflight/README.md). Các lượt ngày 30/11/2026 chạy trên Windows 11 build 22631 và Python 3.14.2.

Controller dùng HTTPS loopback, các Node A/B/C dùng API HTTP loopback, mỗi Node có kho riêng và 1 slot RX, 1 slot TX. Cấu hình tối đa hai phiên, Croc v11.6.5 Windows x64 qua relay loopback, hồ sơ ngân sách R0.2 64 MiB và fixture tổng hợp 128 MiB gồm hai batch. Trình thử xác nhận relay riêng cho các vai trò thử B/C và gửi quyết định nhận qua API cục bộ của từng đích. Báo cáo chỉ lưu bí danh, hash và mã kết quả.

| Lượt | Kết quả |
| --- | --- |
| [Smoke ban đầu](windows-loopback-before-fix.json) | B và C khớp SHA-256. Controller ghi các lần giao lỗi và chưa có chặng B → C được ghi ACKED. |
| [Chẩn đoán trước khi sửa](windows-loopback-diagnostic.json) | Croc TX thoát 0, sau đó Agent mở lại cùng ID đang chờ ACK và adapter trả `ATTEMPT_ALREADY_USED`. B và C khớp SHA-256 qua ACK đến muộn. |
| [Smoke qua CLI sau khi sửa](windows-loopback-source.json) | Controller ghi đủ 4 ACK, gồm B → C cho batch 0. B và C khớp SHA-256 và phiên tab mới vẫn thấy kết quả đã xác minh. |
| [Khởi động Node B đóng gói lần đầu](windows-loopback-packaged-initial.json) | Node B chưa mở cổng với thư mục dữ liệu được tạo trước bởi trình thử. Lượt kế tiếp dùng thư mục mới do launcher tạo. |
| [Smoke với Node B đóng gói](windows-loopback-packaged-b.json) | Launcher khởi động B từ bản `onedir`. B dùng Croc đi kèm để nhận và chuyển tiếp batch 0. Controller ghi đủ 4 ACK, SHA-256 đích B/C khớp và phiên tab mới vẫn thấy kết quả. |

[Manifest bộ cài Windows](windows-installer-manifest.json) ghi phiên bản đầu vào build, SHA-256 và trạng thái chữ ký. Bản build dùng commit `dfd96e2`. Đã đối chiếu SHA-256 file bộ cài với manifest. Trên cùng commit, `python -m unittest discover -s tests -v` đạt 303 ca. Các ca cài trên máy sạch, LAN/WAN nhiều máy và xác nhận relay trong sản phẩm theo [ADR 0003](../../../spec/governance/adr/0003-direct-transfer-preference.md) còn chờ.

Các lượt Croc thật ở trên ghi nhận hành vi của commit trước khi khóa relay trong ứng dụng. Khóa hiện hành là xác nhận relay theo từng đích theo ADR 0003: link không khai `direct_only` chỉ được cấp lượt cho đích đã xác nhận. Ca tích hợp hiện hành dùng adapter mô phỏng. Các phép kiểm qua API ở [`test_node_agent.py`](../../../tests/test_node_agent.py) kiểm tra controller không cấp hay cho `ready` lượt relay chưa được xác nhận, kể cả lease cũ, và Node từ chối mở adapter khi controller cũ cấp việc trên link relay.
