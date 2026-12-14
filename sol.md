# L02 · Khôi phục lần gửi chưa đăng ký

Thử nghiệm cục bộ chưa có issue phân công, theo tuyến `control` và phần phục hồi của `store`. Căn cứ vào `MAPDOCS.md`, Brief v1.3 §6.2–6.3, `docs/control-protocol.md` mục Job và consent, Thử lại và lỗi API, `docs/storage-and-recovery.md` mục Khởi động lại và mất kết nối, `spec/api/README.md` mục API cục bộ, `docs/experiments.md` mục Cổng 1 và `plan/PROMPTS.md`. Tệp L02 trong lab gồm `ratatoss/agent.py`, `tests/test_sol_publication.py` và bản ghi này.

Lựa chọn của bản thử nghiệm là lưu danh sách thiết bị đích trước khi nhập bản nguồn. Khi khởi động lại, Node có cấu hình controller dùng manifest trong kho và `job_id` cũ để tạo lại cùng yêu cầu. Ý định hủy trên đĩa thay thế ý định tạo. Node có thể gửi lại yêu cầu hủy sau khi kết nối phục hồi mà không gửi lại yêu cầu tạo đã hủy. Bản ghi thiếu quyền đọc hoặc sai định dạng giữ job ở `UNPUBLISHED` với lỗi `PUBLICATION_NOT_AVAILABLE` và không cản các job khác. Node cần thông tin ghi danh đúng chủ nguồn để khôi phục. Lỗi truy cập toàn bộ thư mục ý định chặn khởi động vì không thể xác định an toàn các yêu cầu đang dở.

## Kết quả quan sát

Các lệnh được chạy bằng Python 3.14.2 từ `.venv` của workspace trên Windows, trong bản sao lab, với controller HTTP loopback, SQLite và dữ liệu tổng hợp.

| Lệnh hoặc bước | Kết quả |
| --- | --- |
| RED · `python -m unittest discover -s tests -p test_sol_publication.py` trước bản sửa đầu tiên | 3 phương thức kiểm thử, 3 lỗi xác nhận và 1 ngoại lệ. Job chờ gửi hiện `OPEN` sau restart dù controller có hoặc chưa nhận yêu cầu, hủy job chưa tồn tại trả `NOT_FOUND`, và hủy sau khi mất phản hồi để lại job `OPEN` trên controller. |
| RED bổ sung · `test_malformed_intent_does_not_block_unrelated_publication` trước xử lý lỗi đọc | 1 phương thức thoát với `JSONDecodeError` khi khởi động. |
| GREEN · `python -m unittest discover -s tests -p test_sol_publication.py` | 4 phương thức đạt. Đã đối chiếu cùng danh sách đích, payload, khóa và số offer ở cả hai trường hợp controller có hoặc chưa commit, hủy trước khi tạo, hủy khi mất kết nối sau commit và khôi phục với một bản ghi sai định dạng. |
| `python -m unittest discover -s tests -p test_node_agent.py` | 23 phương thức, 22 đạt và 1 bỏ qua theo bộ kiểm thử hiện có. |
| `python -m unittest discover -s tests -p test_paired_transfer.py` | 7 phương thức đạt. |
| `python spec/governance/verify_originals.py` | 9 tệp nguồn trong `docs/` và `plan/` khớp đường chuẩn. |

Các kiểm thử dùng lại kho Node và dựng mới agent. Ca chạy binary đóng gói, mất điện, Croc thật, WAN và nghiệm thu cổng 1 chưa chạy. Controller có thể còn hiển thị offer trong lúc yêu cầu hủy đang chờ kết nối. Chưa thử ca controller trả `404` cho yêu cầu hủy trong khi một yêu cầu tạo cũ vẫn có thể commit sau đó. Công việc dừng ở bản thử nghiệm lab.
