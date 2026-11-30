# R2.1 preflight · Issue #102

Đầu vào đo cho #10: mẫu setup và goodput theo tuyến (`goodput-samples`) và hồ sơ nhóm nghẽn (`bottleneck-groups`) mà [cấu hình readiness](../../../.github/issue-readiness.json) yêu cầu. Ca đo chạy đêm 01/12/2026 (UTC+7) với A (Khoa, Windows 11 x64), B (Huy, macOS arm64), C (container Linux arm64 trên cùng Mac với B) và D (Bảo, Windows 11 x64). Trao đổi và đối chiếu nằm trong [#102](https://github.com/Hkoado/Ratatoss/issues/102).

## Trạng thái

| Phép kiểm | Trạng thái | Căn cứ |
| --- | --- | --- |
| `goodput-samples` | `pass` | [goodput-samples.json](goodput-samples.json) và log thô trong `runs/`, `received/` |
| `bottleneck-groups` | `blocked` | [bottleneck-groups.json](bottleneck-groups.json): chưa có lượt đồng thời chồng đủ lâu, LAN B↔C chưa đo trên hai máy |

**Quyết định của chủ dự án (01/12/2026).** Cổng mở #10 chỉ còn yêu cầu `goodput-samples` ([cấu hình](../../../.github/issue-readiness.json)). `bottleneck-groups` vẫn giữ `blocked` trong báo cáo này và chuyển thành điều kiện nghiệm thu của #10: scheduler nhận năng lực nhóm nghẽn từ số đo hoặc cấu hình đã khóa cho ca thử, như AGENTS.md quy định. Không giá trị năng lực nào được suy ra từ ca đo này. Ca đồng thời `--repeat 30` và LAN B↔C hai máy (#104) là nguồn số đo cho phần đó.

## Profile đã khóa

- Croc 11.6.5. SHA-256 executable theo nền tảng:
  - Windows x64 (A, D): `1c59981c97f704baba20c59018c1d19047b67ed9c5a70c460e13d1eb733da22e`
  - macOS arm64 (B): `56d4c1845f2638217c6e8fe2464e3db19db518a0772b570aafbe61af0125a54b`
  - Linux arm64 (C, B↔C): `93648f374ef5dcdb9e64d78ca9729f13af3e723312db44278970695be877f2d2`
- Tuyến A→B, A→C, A→D đi qua relay công cộng mặc định của Croc (`--no-local`, `--no-compress`). B↔C đi qua relay Croc riêng trên Docker internal bridge ([profile](received/docker-bc-profile.json)).
- Batch 8.000.000 byte dữ liệu ngẫu nhiên tổng hợp. Slot 1 RX/1 TX, mỗi tuyến một transfer tại một thời điểm.
- Thử đường trực tiếp: bản dựng `croc-direct` của #89 (`11.6.5-ratatoss.direct.1`, Windows x64 SHA-256 `cf97a2c0d4ad54aef53edddee703d2ffa43435e1aae693ae826d35d4c27f8944`) với `--transport derp --direct-only`.

## Kết quả

Số liệu sinh bằng [runner/summarize.py](runner/summarize.py) từ log thô. Goodput lấy theo mốc phía A (TX), setup lấy theo phía nhận (RX). Chỉ tính các lượt chạy một mình qua relay, có payload SHA-256 khớp giữa TX và RX.

| Tuyến | Mẫu dùng | Setup RX trung vị | Goodput TX trung vị | Khoảng goodput |
| --- | ---: | ---: | ---: | --- |
| A→B | 17 | 3.806 ms | 27,3 Mbit/s | 15,8–39,2 Mbit/s |
| A→C | 1 | 9.377 ms | 23,9 Mbit/s | một mẫu |
| A→D | 3 | 4.480 ms | 12,8 Mbit/s | 8,9–17,1 Mbit/s |
| B→C | 3 | 560 ms | 5,72 Gbit/s | `same-host-docker` |
| C→B | 3 | 559 ms | 4,18 Gbit/s | `same-host-docker` |

- A→C và B↔C chạy trên cùng Mac với B. Số B↔C không đại diện LAN hai máy, phần đó thuộc #104.
- **Đường trực tiếp từ A**: 3/3 lượt A→D và 3/3 lượt A→B chạy `--direct-only` đều kết thúc với `DIRECT_PATH_UNAVAILABLE`. B dùng bản `croc-direct` darwin-arm64 tự dựng (SHA-256 `a4f22182501c09c88e76a3b944dde79150d86c66ffc64369c9ec192ffde19747`, chưa ghim). Hai tuyến cùng hỏng, nên trong ca này A không xuyên được NAT. Bản dựng đã chặn đúng việc lùi về relay. Các lượt này không có setup hay goodput. Trong sản phẩm, relay vẫn là đường dự phòng sau khi chính đích xác nhận, theo [ADR 0003](../../../spec/governance/adr/0003-direct-transfer-preference.md#xác-nhận-khi-chuyển-qua-relay).
- Lượt ghi `failed` hoặc thiếu log RX vẫn nằm trong log thô và trong `rows` của từng tuyến, không được tính vào trung vị.

## Lượt loại bỏ

Croc 11.6.5 chọn phòng relay theo bốn ký tự đầu của mã. Trước commit `27574e1`, mọi mã đều bắt đầu bằng `r21-`, nên các tuyến dùng chung một phòng và các lượt "đồng thời" bị xếp nối tiếp. Các lượt có nhãn `concurrent-*` bắt đầu trước 18:42Z được giữ làm bằng chứng thô và gắn `excluded-shared-relay-room`. Từ `27574e1`, mã của từng batch có tiền tố HMAC riêng theo tuyến và lượt.

## Còn thiếu cho `bottleneck-groups`

- **Uplink A dùng chung**: sau khi sửa phòng relay, chỉ hai cặp batch A→B × A→D chồng nhau, tổng khoảng 2,8 s. Một cặp chồng một phần không đủ để suy ra năng lực nhóm, nên `capacity_bps` để `null`. Mọi mẫu A đều qua relay công cộng, nên giới hạn chung có thể nằm ở relay chứ không ở uplink A.
- **LAN B↔C**: chưa đo trên hai máy cùng LAN (#104).
- **Máy nhận dùng chung B/C**: chưa chạy A→B và A→C đồng thời.
- **Slot**: mới có cấu hình 1 RX/1 TX, chưa có số đo.

Ca tiếp theo đề xuất: A→B và A→D cùng chạy `--repeat 30` (mỗi tuyến 3–6 phút) để hai tuyến chắc chắn chồng nhau mà không phải canh giờ. Ưu tiên đường trực tiếp khi lập được. Nếu không, ghi rõ `path=relay`.

## Chạy lại

```
python bench/artifacts/r21-preflight/runner/r21_croc.py send    --croc <croc> --route A-D --mode relay [--repeat N] [--transport derp --direct-only]
python bench/artifacts/r21-preflight/runner/r21_croc.py receive --croc <croc> --route A-D --mode relay [--repeat N] [--transport derp --direct-only]
python bench/artifacts/r21-preflight/runner/summarize.py
```

Mã Croc đi qua `CROC_SECRET` và không được ghi xuống đĩa. Đầu ra Croc được rút về thông điệp cố định, dòng thô không được lưu. `.gitattributes` giữ LF cho thư mục này để SHA-256 trong `readiness.json` khớp sau khi checkout.
