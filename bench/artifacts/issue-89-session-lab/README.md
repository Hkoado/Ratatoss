# #89 · So sánh phiên Croc trên Windows loopback

Ca phát triển cho phần gom batch của [#89](https://github.com/Hkoado/Ratatoss/issues/89), dựa trên [ADR 0003 §Tái sử dụng kết nối cho tệp lớn](../../../spec/governance/adr/0003-direct-transfer-preference.md#tái-sử-dụng-kết-nối-cho-tệp-lớn) và [runbook §Thu thập và lưu bằng chứng](../../../docs/experiments.md#thu-thập-và-lưu-bằng-chứng).

## Cấu hình và cách chạy

- Một máy Windows x64, relay chỉ bind `127.0.0.1`, cho phép payload relay trong ca lab tổng hợp. Cả hai chế độ dùng cùng Croc upstream 11.6.7, SHA-256 executable, hai batch 8 MiB, giới hạn upload, cấu hình nén và điểm ghép. Báo cáo ghi các giá trị đã dùng. Bản direct-only vẫn được kiểm riêng. [Croc v11.6.7](https://github.com/schollz/croc/releases/tag/v11.6.7)
- Chạy một lệnh Croc cho mỗi batch và một lệnh Croc cho cả hai batch. Đổi thứ tự hai chế độ theo lượt để giảm ảnh hưởng thứ tự. Đo trên cùng đồng hồ đơn điệu của máy chạy lab, từ lúc chuẩn bị lượt đến lúc đối chiếu SHA-256. Các mốc này là của lab CLI. Makespan theo receipt và goodput trên đường mạng chưa đo.
- Khi receiver ghi `Successful closing` cho đúng tên fixture, runner thử đọc và đối chiếu SHA-256, ghi tiến trình RX còn sống hay đã thoát. Mã Croc ghim ghi mốc này sau khi hàm đóng file trả thành công. Runner kiểm lại sau khi dừng cây tiến trình. Mốc debug chỉ dùng làm tín hiệu đo trong lab. [Mã nhận file của Croc v11.6.7](https://github.com/schollz/croc/blob/v11.6.7/src/croc/croc.go#L3865-L3879)
- Ca `--interrupt` dừng hai tiến trình sau khi batch đầu được kiểm hash trong phiên còn mở. Sau khi xác nhận SHA-256 batch đầu vẫn đúng và batch sau chưa đủ, mở phiên mới chỉ tải batch thiếu, rồi kiểm lại cả hai.

```powershell
python -m scripts.croc_session_lab --croc $croc --work $emptyWork --report $report --interrupt
```

`--work` là thư mục lab trống và `--report` là tệp mới. Runner sinh fixture tổng hợp, giữ mã phiên và mật khẩu relay trong môi trường các tiến trình, chỉ xuất sự kiện và số đo đã lược bí mật.

## Kết quả ngày 30/11/2026

Cả ba lượt mỗi chế độ đều nhận đủ hai batch đúng SHA-256. Với một phiên gom hai batch, batch đầu khớp SHA-256 lúc RX còn sống ở cả ba lượt, sau 4,10–4,73 giây. Trung vị đến khi xác minh xong batch cuối là 8,16 giây với hai phiên và 8,15 giây với phiên gom. Lượt thứ ba của phiên gom chậm hơn lượt cùng cặp của chế độ hai phiên. [Báo cáo thô](loopback.json)

Ca ngắt phiên gom đã dừng cả hai cây tiến trình. Batch đầu giữ nguyên hash, batch sau chưa khớp. Phiên mới chỉ gửi batch sau và kết thúc với cả hai batch đúng SHA-256. [Báo cáo thô](loopback.json)

## Phạm vi nghiệm thu

- Báo cáo loopback đo khả năng gom tập batch đã biết lúc gọi Croc và quan sát từng file đóng. Chưa kiểm thêm batch vào phiên đang chạy, commit bền vững, ACK qua controller, thu hồi lease và tiếp tục job Ratatoss sau restart.
- Xác nhận payload relay và phép thử WAN của cấu hình tích hợp tiếp tục theo [#89](https://github.com/Hkoado/Ratatoss/issues/89). Việc chọn cấu hình sản phẩm cần báo cáo trên đường thực tế và giữ quyền, lease, staging, hash, commit, ACK riêng cho từng batch.
