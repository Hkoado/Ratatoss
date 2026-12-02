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

Sơ đồ vẽ theo UI Kit UI-05: mỗi node có icon, tên, vai trò, thanh tiến độ, phần trăm đã nhận
hoặc đã xác minh, chữ cái định danh và chấm trạng thái kết nối. Đường nối là SVG có mũi tên.

## Bố cục tự co giãn theo số node

Ba ảnh dưới đây chụp trang demo `?demo=paired-transfer&flow=1` với tình huống mẫu
**Mở rộng · 8 đích** và **Mở rộng · 16 đích** trong `preview/transfer-flow-demo.js`.
Tên máy và số liệu là dữ liệu mẫu, không phải kết quả chạy.

| Ảnh | Nội dung |
| --- | --- |
| [8 đích · 1440 px](scale-8-1440.png) | Nguồn ở hàng đầu, ba đích nhận trực tiếp ở tầng 2, đích nhận qua chuyển tiếp ở tầng 3. Thẻ node giữ 168 px. |
| [16 đích · 1440 px](scale-16-1440.png) | Tầng 3 có 13 node nên tự chia thành các hàng cân bằng, thẻ co xuống 153 px và canvas cao thêm. Khung Chi tiết node xuống dưới để sơ đồ chiếm toàn bộ chiều rộng. |
| [16 đích · 390 px](scale-16-390.png) | Hai cột, thẻ 141 px, không tràn trang. |
| [A/B/C/D giao diện tối](demo-dark-1440.png) | Tình huống B vừa nhận vừa chuyển tiếp ở giao diện đen–cam. |

Kiểm tra hình học bằng Chrome headless qua DevTools Protocol trên các tình huống A/B/C/D,
8 và 16 đích, ở 320, 390, 1024 và 1440 px: không có hai thẻ node chồng nhau, không thẻ nào
ra ngoài canvas, mỗi node có một thanh tiến độ và trang không cuộn ngang.

Kết quả của lượt chạy: tệp nhận ở B, C và D khớp byte với nguồn. `GET /api/state` của A
không chứa các chuỗi `token`, `secret`, `croc_code` hay `private`. ETA, loại đường và
goodput hiện Chưa đo vì controller chưa có phép đo cho các tuyến này.

Còn thiếu: ca hai máy Windows thật với Croc direct-only và sidecar thật (#125).
