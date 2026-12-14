# L01/U01 · Lưu lại khi trùng tên tệp

Tuyến R1.1 `store` và R1.3 `node-ui`. Nguồn đối chiếu gồm brief v1.3 §3 và §6.1, `docs/ux.md` mục Nhận và Tiến độ và khả năng phục hồi, `docs/storage-and-recovery.md` mục SQLite và thứ tự commit và Khởi động lại và mất kết nối, `spec/ui-integration.md` mục Màn Nhận và Tiến độ, cùng ca khôi phục ở Cổng 1 trong `docs/experiments.md`.

Phạm vi bản thử gồm `ratatoss/agent.py`, `ratatoss/paired_node.py`, `ratatoss/app.py`, `ratatoss/static/app.js` và `tests/test_retry_delivery.py` trong lab. Trên màn Tiến độ, người nhận nhập **Tên tệp mới** và bấm **Lưu lại** khi lượt nhận còn mở, đã đồng ý và đủ batch. API loopback dùng `POST /api/jobs/{job_id}/retry-delivery` với trường `file_name`, phiên cục bộ và CSRF hiện hành. Tên phải là một thành phần đường dẫn hợp lệ và dài tối đa 255 byte UTF-8. Đây là giới hạn của bản thử. Lần lưu dùng thư mục nhận đã ghi trong kho và cơ chế công bố nguyên tử hiện có.

Windows, Python 3.14.2 từ `D:/Ratatoss/.venv/Scripts/python.exe`, fixture tổng hợp, SQLite tạm và máy chủ HTTP thực trên loopback. Truyền batch dùng adapter Croc giả lập của bộ kiểm thử.

| Kiểm chứng | Quan sát |
| --- | --- |
| RED | 2 kiểm thử dựng được `PATH_CONFLICT`, giữ inventory và khởi động lại máy nhận. Cả hai thất bại tại route hồi phục vì trả HTTP 404 khi route còn thiếu. |
| GREEN | 2 kiểm thử đạt, gồm Node dùng controller chung và Node ghép trực tiếp. |
| Quyền và tên tệp | Thiếu CSRF trả 403. Máy gửi nhận 409. Traversal, dấu phân cách thư mục, đường dẫn ổ đĩa, tên thiết bị Windows, dấu chấm cuối và Unicode surrogate trả 400. Tên đích đã có trả 409. |
| Công bố đồng thời | Hai request chọn hai tên khác nhau trả đúng một 200 và một 409. Hai tệp đích đã có giữ nguyên byte. Chỉ tên thắng xuất hiện, SHA-256 khớp nguồn. Inventory và số lượt RX giữ nguyên. |
| Khôi phục và receipt | Máy nhận vẫn thấy `PATH_CONFLICT` sau lần restart đầu. Sau khi lưu, lỗi được xóa và tiến độ ghi nhận tệp đã xác minh cùng tên mới. Sau một lần restart nữa, đường dẫn và inventory vẫn khớp và controller còn đúng một bản ghi receipt. |
| Kiểm thử Node | 22 đạt, 1 bỏ qua do thiếu môi trường Playwright và Chromium của bộ kiểm thử. |
| Kiểm thử ghép trực tiếp | 7 đạt. |
| Bảo toàn nguồn | `Verified 9 original files in docs/ and plan/.` |
| Cú pháp JS | `node --check ratatoss/static/app.js` thoát 0. |

```powershell
& D:/Ratatoss/.venv/Scripts/python.exe -m unittest discover -s tests -p test_retry_delivery.py -v
& D:/Ratatoss/.venv/Scripts/python.exe -m unittest discover -s tests -p test_node_agent.py
& D:/Ratatoss/.venv/Scripts/python.exe -m unittest discover -s tests -p test_paired_transfer.py
& D:/Ratatoss/.venv/Scripts/python.exe spec/governance/verify_originals.py
node --check ratatoss/static/app.js
```

Ca Croc thật và ca nhiều máy chưa chạy trong bản thử này.
