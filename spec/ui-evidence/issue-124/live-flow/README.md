# Ảnh kiểm thử Luồng truyền với dữ liệu thật · #124

Bốn Node chạy trên một máy, mỗi Node có app loopback, SQLite và controller nhúng thật.
A ghép với B, C và D, rồi gửi `demo-3-dich.bin` (24 MiB, 6 batch 4 MiB) tới cả ba qua
`POST /api/jobs/upload`. B, C và D chấp nhận qua API loopback. Kênh ghép (`Rendezvous`)
và đường dữ liệu Croc là bản mô phỏng của bộ kiểm thử (`FakeCroc`, thêm trễ 1,2 giây mỗi
batch để chụp được lúc đang chạy). Chưa chạy Croc thật, sidecar `ratatoss-link` thật hay
nhiều máy. Ảnh chụp bằng Chrome headless ở chiều rộng 1440 px, đọc `jobs[].transfer_flow`
trong `GET /api/state`.

| Ảnh | Nội dung |
| --- | --- |
| [A đang gửi](flow-a-running-1440.png) | Nguồn thấy cả ba đích, batch đã xác minh, tuyến A → D đang truyền và dòng sự kiện. |
| [B đang nhận](flow-b-running-1440.png) | Đích chỉ thấy nguồn và chính mình theo tên. Hai đích chưa ghép với B hiện “Thiết bị khác …” kèm 6 ký tự cuối định danh. |
| [A hoàn tất](flow-a-complete-1440.png) | 3/3 đích đã xác minh, sự kiện xác minh toàn tệp của từng đích. |
| [Tổng quan của A](overview-a-running-1440.png) | Sơ đồ thu nhỏ và tiến độ trung bình của lượt đang chạy. |

Kết quả của lượt chạy: tệp nhận ở B, C và D khớp byte với nguồn. `GET /api/state` của A
không chứa các chuỗi `token`, `secret`, `croc_code` hay `private`. ETA, loại đường và
goodput hiện Chưa đo vì controller chưa có phép đo cho các tuyến này.

Còn thiếu: ca hai máy Windows thật với Croc direct-only và sidecar thật (#125).
