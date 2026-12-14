# L03/U01 · Dung lượng nhận và lưu lại từ batch đã xác minh

Tuyến R1.1 `store` và R1.3 `node-ui`. Nguồn gồm brief v1.3 §6.1, `docs/ux.md` mục Nhận và Tiến độ và khả năng phục hồi, `docs/storage-and-recovery.md` mục SQLite và thứ tự commit, và `spec/db/README.md` mục Node. Các tệp backend trong bản thử gồm `ratatoss/receive_capacity.py`, `ratatoss/agent.py` và `ratatoss/paired_node.py`.

Kiểm tra dung lượng sau khi xác minh manifest và trước khi tạo thư mục, lưu chấp nhận hay gửi consent mới. API trạng thái trả vị trí thư mục, số byte cần và còn trống theo volume cho offer đang chờ. Trạng thái dung lượng chưa xác định được biểu diễn bằng `null`. Nếu phép đo thiếu hoặc không đủ, điểm vào chấp nhận trả `507 NO_SPACE` và offer còn chờ.

Phép dự trù tính một bản dữ liệu cho RX và kho batch. `CrocAdapter` dùng hard link đưa dữ liệu RX vào staging cùng filesystem và store công bố batch từ staging. Ghép tệp tạo một bản riêng trên volume đích. Cùng volume cần hai lần kích thước payload. Khác volume cần một lần trên mỗi volume. Đây là dự trù theo byte payload tại thời điểm kiểm tra, chưa bao gồm metadata filesystem hay dự trữ dung lượng cho các lượt nhận đồng thời.

Nếu ghép gặp `ENOSPC`, tiến độ có `NO_SPACE` và cho phép `POST /api/jobs/{job_id}/retry-delivery` với `{"file_name":""}`. Lưu lại dùng batch đang giữ và đường dẫn đã chọn. Lỗi `PATH_CONFLICT` vẫn cần tên tệp hợp lệ khác. Chọn 5 giây làm khoảng chờ tối thiểu giữa các lần ghép tự động sau `NO_SPACE` trong bản thử để tránh vòng lặp khi chưa có chỗ trống. Yêu cầu lưu lại của người nhận có thể chạy ngay. Khoảng chờ được giữ trong tiến trình.

Môi trường Windows, Python 3.14.2 từ `D:/Ratatoss/.venv/Scripts/python.exe`, HTTP loopback thật, SQLite tạm, payload tổng hợp và adapter Croc giả lập. Nhánh khác volume mô phỏng định danh `st_dev` và số byte trống. Ca hết chỗ khi ghép đưa `ENOSPC` vào điểm vào ghép tệp, không làm đầy ổ thật.

| Kiểm chứng | Quan sát |
| --- | --- |
| RED | 3 ca thất bại trước triển khai. Hai chế độ thiếu `offer.space` và job `NO_SPACE` chưa cho phép lưu lại. |
| Dung lượng cùng volume | Đúng ngưỡng trả đủ. Giảm một byte hoặc làm phép đo lỗi sau snapshot khiến chấp nhận trả 507. Offer còn `PENDING`, chưa tạo thư mục, job hoặc assignment. Khôi phục dung lượng rồi chấp nhận thành công. |
| Dung lượng khác volume ở Node ghép trực tiếp | Hai bản ghi volume riêng. Thiếu riêng ở một trong hai volume đều chặn chấp nhận. Đủ cả hai thì chấp nhận thành công. |
| Lưu lại sau `ENOSPC` | Màn trạng thái báo `NO_SPACE`. Không lặp ghép trong một giây quan sát có nhiều lần poll. Yêu cầu lưu lại khi vẫn thiếu chỗ trả 507. Khi hết lỗi, cùng đường dẫn nhận được đúng nội dung, giữ inventory và số lượt RX, xóa lỗi, tạo một receipt cho đúng máy nhận. |
| Hồi quy đổi tên | 2 ca đạt. Tên rỗng bị từ chối khi `PATH_CONFLICT`. Hai request chọn tên khác nhau chỉ công bố một kết quả. Các tệp đã có giữ nguyên. |
| Hồi quy lưu trữ | 10 ca Sonnet đạt, gồm `ENOSPC` trước và sau ghi dở, và không ghi đè khi tên đích bị chiếm trước lúc thử lại. |
| Bảo toàn nguồn | `Verified 9 original files in docs/ and plan/.` |

```powershell
& D:/Ratatoss/.venv/Scripts/python.exe -B -m unittest discover -s tests -p test_receive_capacity.py -v
& D:/Ratatoss/.venv/Scripts/python.exe -B -m unittest discover -s tests -p test_retry_delivery.py -v
& D:/Ratatoss/.venv/Scripts/python.exe -B -m unittest discover -s tests -p test_sonnet_delivery.py -v
& D:/Ratatoss/.venv/Scripts/python.exe spec/governance/verify_originals.py
```

Ca nhiều máy, Croc thật và hai volume vật lý chưa chạy trong bản thử này.
