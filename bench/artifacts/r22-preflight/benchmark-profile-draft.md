# Bản nháp cấu hình đối chứng R2.2 · #103

Phiếu này tập hợp bằng chứng hiện có để điền cấu hình #12 trước khi lập ma trận chạy. `locked-croc-network-slots` vẫn `blocked`.

## Đầu vào đã có

- `fixture-hash` đã `pass`. Khi chọn fixture cho từng kịch bản, ghi tên, số byte, SHA-256 và cỡ batch hiệu lực. [Danh sách fixture](https://github.com/Hkoado/Ratatoss/blob/main/bench/artifacts/r22-preflight/fixture-hashes.json)
- Node D Windows 11 x64 đã dùng Croc upstream `11.6.5` với SHA-256 `1c59981c97f704baba20c59018c1d19047b67ed9c5a70c460e13d1eb733da22e` và bản direct-only `11.6.5-ratatoss.direct.1` với SHA-256 `cf97a2c0d4ad54aef53edddee703d2ffa43435e1aae693ae826d35d4c27f8944`. Ghi pin của executable thực dùng cho từng chế độ trên từng máy khi chốt ứng viên. [Bằng chứng Node D](https://github.com/Hkoado/Ratatoss/blob/218663675da8f35286eba5413ca8d54413da49bc/bench/artifacts/r22-preflight/README.md)
- Bản ghi lịch sử #102 tại `fd8e633` ghi tốc độ TX trung vị theo mốc tiến độ A→B 27,27 Mbit/s, A→C 23,85 Mbit/s, A→D 12,82 Mbit/s qua relay công cộng với batch 8.000.000 byte. Số mẫu tương ứng là 17, 1 và 3. B↔C trong hồ sơ #102 dùng Docker trên cùng máy, mỗi chiều có 3 mẫu. Báo cáo đã merge ghi các giá trị theo mốc tiến độ và chưa có mẫu WAN đủ mốc byte để tính goodput. Dùng các số lịch sử để tham chiếu. Để trống tốc độ đường truyền, độ trễ, mất gói và sức chứa nhóm nghẽn trong cấu hình đối chứng. [Số liệu lịch sử #102](https://github.com/Hkoado/Ratatoss/blob/fd8e6334a8e539b77b4634e784acbfdf39414f6b/bench/artifacts/r21-preflight/goodput-samples.json) · [Báo cáo #102 đã merge](../r21-preflight/goodput-samples.json)

## Phiếu cấu hình chờ chốt

| Mục | Giá trị | Nguồn cần điền |
| --- | --- | --- |
| Commit ứng viên, topology và quyền A/B/C/D | Chờ chốt | Ứng viên và hồ sơ demo #11 |
| Fixture, byte, SHA-256, batch | Chờ chọn cho từng kịch bản | Danh sách fixture và profile #6 |
| Phiên bản và SHA-256 Croc tại A/B/C/D | Đã có bằng chứng Node D cho các lượt đã chạy | Manifest từng nền tảng và executable của ứng viên |
| Relay đối chứng, ID profile, transport và cờ | Chờ duyệt | Cấu hình dùng chung của ca đối chứng |
| Slot RX/TX theo từng Node và ngân sách lease theo tuyến | Chờ chốt | Ngân sách #6 và cấu hình Node/Controller |
| Tốc độ đường truyền, độ trễ, mất gói và nhóm nghẽn | Chờ chốt | Hồ sơ theo từng chiều và tuyến, gồm uplink A dùng chung từ #102 |
| B→C và C→B giữa hai máy trên LAN demo | Chờ bằng chứng | Preflight #104 và topology #11 |

## Ma trận sau khi chốt cấu hình

- Dùng cùng fixture, Croc, topology, quyền, slot và ngân sách cho Direct, Gateway nguyên file, Fixed Split, Gateway pipeline, PLARS và lịch tĩnh khớp điều kiện PLARS.
- Chuẩn bị các kịch bản WAN dùng chung/LAN nhanh, peer lệch tốc, C rớt mạng, D có đường A tốt và bão hòa. Ghi seed, chạy warmup riêng và ít nhất 5 lượt đo cho mỗi tổ hợp.
- Ghi receipt SHA-256 từng đích, makespan trên đồng hồ monotonic của Controller, byte nguồn, byte WAN/relay, setup và retry. Để trống makespan nếu thiếu receipt hợp lệ của bất kỳ đích nào. Giữ cả lượt lỗi và thông số còn thiếu.
- Giữ mã phiên và thông tin xác thực ngoài phiếu, log và GitHub.

[Issue #103](https://github.com/Hkoado/Ratatoss/issues/103) · [Checklist R2.2](https://github.com/Hkoado/Ratatoss/blob/main/spec/operations/r22-run-checklist.md) · [Readiness R2.2](https://github.com/Hkoado/Ratatoss/blob/main/bench/artifacts/r22-preflight/readiness.json)
