# L04/L05 · Outbox của Node

Tuyến R1.2 control, giao với R1.3 agent. Nguồn đối chiếu gồm brief v1.3 §6.2–6.3, `docs/control-protocol.md` mục Thử lại và lỗi API, `spec/db/README.md` mục Node quy tắc 5, `spec/api/README.md` mục API loopback của Node và `docs/experiments.md` mục Cổng 1. Phạm vi bản thử gồm `ratatoss/agent.py`, `tests/test_neon_outbox.py` và `tests/test_carbon_retry.py`.

L04 giữ khóa riêng từng job trong suốt thao tác đọc đầu hàng, gửi và xử lý kết quả. L05 kiểm lại thời hạn đợi sau khi lấy khóa. Lỗi mạng, 429 và 5xx thiếu `Retry-After` dùng jitter đều từ 1 đến 3 giây quanh giá trị cũ 2 giây. Header dạng số giây điều khiển thời hạn, gồm cả 0 và 90 giây. Đồng hồ kiểm thử được điều khiển trực tiếp. Các lần thử lại dùng cùng nội dung và khóa idempotency trên hàng đợi SQLite.

Windows, Python 3.14.2 từ `.venv`, fixture tổng hợp và `NodeStore` SQLite tạm. Transport được điều khiển trong 5 kiểm thử tập trung. Bộ kiểm thử Node chạy HTTP loopback và dùng Croc giả lập.

| Kiểm chứng | Quan sát |
| --- | --- |
| L04, RED | Hai lượt gửi đồng thời cho cùng một job và một job khác tạo 3 lần gọi thay vì 2. |
| L04, GREEN | 2 kiểm thử đạt. Job thứ hai hoàn tất trong khi job thứ nhất đang chờ. Hai lượt cùng job gửi mỗi đầu hàng đúng một lần, theo thứ tự, kể cả snapshot bổ sung trong lúc đang gửi. |
| L05, RED | `Retry-After` 90 giây bị giới hạn còn 30, 0 giây thành 2. Lượt chờ gửi lặp ngay sau lần đầu bị giới hạn. Lỗi 503 bị gửi lại trước thời hạn qua đường gọi trực tiếp. Lỗi mạng thiếu thời hạn đợi. |
| L05, GREEN | 3 kiểm thử đạt. Lượt chờ tôn trọng backoff, đợi đủ 90 giây trước khi gửi lại cùng request, chấp nhận 0 giây và có jitter với lỗi HTTP 503 hoặc lỗi mạng. |
| Luồng Node | 22 đạt, 1 bỏ qua do thiếu Playwright và Chromium. Bao gồm ca controller restart/reconcile và luồng 3 Node trên loopback với transport giả lập. |
| Bảo toàn nguồn | `Verified 9 original files in docs/ and plan/.` |

```powershell
python -m unittest discover -s tests -p 'test_neon_outbox.py' -v
python -m unittest discover -s tests -p 'test_carbon_retry.py' -v
python -m unittest discover -s tests -p 'test_node_agent.py' -v
python spec/governance/verify_originals.py
```

Đề xuất Neon được đối chiếu với khóa theo job, kiểm lại thời hạn sau khi lấy khóa, và ca snapshot sau khi request đầu đang gửi. Kiểm thử địa phương được viết khi đầu ra Gemini chưa sẵn sàng. Tác vụ tạo kiểm thử Carbon hết thời gian và không trả về mã kiểm thử.

Ca thử nhiều máy và Croc thật chưa chạy. Thời hạn thử lại chỉ được giữ trong tiến trình ở bản thử này. Dữ liệu hàng đợi và khóa idempotency do kho SQLite hiện hành quản lý.
