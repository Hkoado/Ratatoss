<img src="ratatoss/static/ratatoss-logo.webp" alt="Logo sóc Ratatoss" width="144">

# Ratatoss

Ratatoss phân phối một tệp tới nhiều thiết bị nhận. Tệp được chia thành batch có kiểm SHA-256 rồi truyền qua Croc. Thiết bị đã nhận và xác minh xong một batch có thể chuyển tiếp batch đó cho máy khác trong khi vẫn nhận các batch còn lại. Mục tiêu là rút ngắn thời gian đến khi người nhận cuối cùng xác minh xong toàn bộ tệp.

Nhánh `main` là bản trình bày chính thức. Việc phát triển, hiện vật lab và benchmark nằm trên nhánh [`dev`](https://github.com/Hkoado/Ratatoss/tree/dev).

## Tính năng hiện có

| Nhóm | Nội dung |
| --- | --- |
| Một ứng dụng cho mọi máy | Cùng một bản cài dùng để gửi, nhận và chuyển tiếp. Giao diện web và API chỉ phục vụ tại `127.0.0.1`. |
| Ghép thiết bị | Hai máy ghép bằng mã một lần qua Croc PAKE và đối chiếu sáu chữ số. Người gửi chọn đích theo tên thiết bị đã ghép. Có thể hủy ghép. |
| Gửi và nhận | Controller chạy nhúng trên máy gửi và gửi offer riêng tới từng đích. Mỗi đích xác nhận trước khi nhận. Màn **Gửi**, **Nhận**, **Tiến độ** và dashboard **Luồng truyền**. |
| Manifest và kho batch | Manifest SHA-256 theo piece, batch và toàn tệp. Batch chỉ được công bố sau khi đã ghi bền và kiểm hash. Kho đối chiếu lại với đĩa khi khởi động lại. |
| Điều phối | Lease theo `assignment_id`, heartbeat, ACK lặp không gây tác dụng phụ. Bộ lập lịch PLARS chọn nguồn theo ETA, có cooldown và log quyết định. Nhân bản dự phòng mặc định tắt. |
| Truyền tải | Adapter Croc ghim phiên bản 11.6.5, sidecar `ratatoss-link` cho kênh điều khiển. Dữ liệu tệp chỉ đi qua relay sau khi chính đích đồng ý. Người nhận có thể đồng ý trước lúc nhận tệp; khi đó relay tự bật sau 30 giây không có dữ liệu mới. |
| Đóng gói | Bộ cài Windows 11 x64 và bộ cài đầy đủ cho macOS Apple Silicon. |

Bản này đã gửi trọn tệp 512 MiB trên bốn máy thật qua mạng trực tiếp, nhưng chưa có kết quả benchmark hoặc demo bốn máy được nghiệm thu. Các phần mở rộng như SafeExit, khôi phục controller và chữ ký manifest chưa được triển khai.

## Cài đặt

Tải bộ cài ở trang [Releases](https://github.com/Hkoado/Ratatoss/releases). Hai bộ cài chưa ký số, nên đối chiếu SHA-256 ghi trong trang phát hành trước khi mở.

**Windows 11 x64:** chạy `Ratatoss-Setup-<phiên bản>-win-x64.exe`, rồi mở **Ratatoss** từ menu Start. Ứng dụng mở giao diện trong trình duyệt.

**macOS Apple Silicon:** mở `Ratatoss-Full-<phiên bản>-macos-arm64.dmg`, kéo `Ratatoss.app` vào Applications rồi mở ứng dụng.

**Từ mã nguồn** (Python 3.11 trở lên, PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m ratatoss
```

Mở [giao diện Ratatoss](http://127.0.0.1:8765/). Dùng `Ctrl+C` để dừng. Nếu cổng mặc định đã bị ứng dụng khác dùng, chạy `python -m ratatoss serve --port 8877`.

## Dòng lệnh

```powershell
# Tạo và kiểm tra manifest của một tệp
python -m ratatoss manifest <tệp> --output <tệp>.manifest.json
python -m ratatoss verify <tệp> <tệp>.manifest.json

# Khởi tạo dữ liệu Node và controller ở thư mục riêng
python -m ratatoss init node --data-dir <thư mục>
python -m ratatoss init controller --db <đường dẫn>.sqlite3
```

Kích thước mặc định là 4 MiB mỗi piece và 64 MiB mỗi batch. `verify` trả mã 0 khi khớp, 1 khi nội dung sai và 2 khi gặp lỗi đọc hoặc manifest không hợp lệ. Biến môi trường `RATATOSS_NODE_PORT`, `RATATOSS_NODE_DATA_DIR` và `RATATOSS_CONTROLLER_DB` có tác dụng khi không truyền tham số tương ứng.

## Kiểm tra

```powershell
python -m unittest discover -s tests -v
python spec/db/validate.py
```

## Tài liệu và phát triển

Đề bài, kiến trúc, giao thức, hợp đồng API, ADR, backlog, quy trình đóng góp, hiện vật lab và benchmark nằm trên nhánh [`dev`](https://github.com/Hkoado/Ratatoss/tree/dev). Mọi PR mở vào `dev`. `main` chỉ nhận bản đã chạy được từ `dev`.
