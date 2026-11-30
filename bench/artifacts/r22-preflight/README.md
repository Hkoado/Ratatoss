# Bằng chứng preflight R2.2

## Croc đã xác minh tại Node D

| Windows 11 x64 | SHA-256 executable | Phạm vi đã thử |
| --- | --- | --- |
| Croc upstream `11.6.5` | `1c59981c97f704baba20c59018c1d19047b67ed9c5a70c460e13d1eb733da22e` | A→D qua relay và phép thử loopback bên dưới |
| Croc `11.6.5-ratatoss.direct.1` | `cf97a2c0d4ad54aef53edddee703d2ffa43435e1aae693ae826d35d4c27f8944` | A→D direct-only, cả ba batch thất bại và phía D không có payload hay số đo DERP |

Ca A→D qua relay có 9/10 batch nhận thành công. Cả chín SHA-256 payload đều khớp log TX phía A. Batch 4 thất bại ở hai đầu. [Đối chiếu TX/RX #102](https://github.com/Hkoado/Ratatoss/issues/102#issuecomment-7289046625) · [Kết quả direct-only #102](https://github.com/Hkoado/Ratatoss/issues/102#issuecomment-7289228621) · [Báo cáo #103](https://github.com/Hkoado/Ratatoss/issues/103#issuecomment-7289732234)

## Phép thử Windows loopback ngày 01/12/2026 (UTC+7)

Runner R0.2 tại `417891d` chạy A/B/C trên một máy Windows qua relay IPv4 loopback. Ma trận gồm batch 32 MiB, Croc upstream 11.6.5, cờ upload `24M`, tắt nén và khoảng chờ mở sender 750 ms. Ba lượt tuần tự và ba lượt đồng thời đều đạt với SHA-256 payload khớp. Cả ba lượt đồng thời đều ghi RX/TX chồng lấp tại B. Ca timeout tái hiện đúng và dọn được tiến trình con. Ca retry và ca giảm tốc đều đạt.

| Kịch bản 32 MiB | Makespan trung vị cũ (ms) | Makespan trung vị lần này (ms) |
| --- | ---: | ---: |
| Tuần tự | 1776 | 1344 |
| Đồng thời | 2104 | 1359 |

Mỗi trung vị dùng ba lượt. Kết quả áp dụng cho transport loopback của cấu hình đã chạy. [Ma trận cũ](../r02/runs.csv) · [Lượt chạy mới](loopback-32mib/runs.csv) · [Các lần truyền mới](loopback-32mib/transfers.csv) · [Readiness phép thử](loopback-32mib/readiness.json)

Validator CSV chấp nhận 9 lượt và 12 bản ghi truyền. Tại cùng commit, 26 test planner và summarizer R2.2 đạt khi chạy `python -m unittest discover -s tests -p 'test_*r22*.py'`.

## Cổng #12

`locked-croc-network-slots` vẫn `blocked`. #102 còn thiếu số đo đồng thời đủ dài để đo uplink dùng chung của A. #104 còn thiếu xác nhận cùng bộ cài trên A/B/C/D và phép đo LAN B↔C hai chiều giữa hai máy. #11 yêu cầu ca chuẩn bị riêng để thu các bằng chứng đó trước demo. R2.2 còn cần relay đối chứng được duyệt, slot RX/TX theo #6, topology demo và số đo tốc độ đường truyền, độ trễ, mất gói và nút nghẽn theo tuyến. Chưa chạy đối chứng các chính sách của #12. [Yêu cầu chuẩn bị #11](https://github.com/Hkoado/Ratatoss/issues/11#issuecomment-7289431909) · [Readiness R2.2](readiness.json)
