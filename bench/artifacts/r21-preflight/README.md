# R2.1 preflight · Issue #102

Hiện vật chuẩn bị cho #10 gồm quan sát theo tuyến (`goodput-samples`) và hồ sơ nhóm nghẽn (`bottleneck-groups`). Ca chạy đêm 01/12/2026 (UTC+7) với A (Khoa, Windows 11 x64), B (Huy, macOS arm64), C (container Linux arm64 trên cùng Mac với B) và D (Bảo, Windows 11 x64). Trao đổi và đối chiếu nằm trong [#102](https://github.com/Hkoado/Ratatoss/issues/102).

## Trạng thái

| Phép kiểm | Trạng thái | Căn cứ |
| --- | --- | --- |
| `goodput-samples` | `blocked` | A→B/C/D có lượt TX/RX khớp SHA-256. Log chỉ có mốc thanh tiến độ Croc. [Báo cáo](goodput-samples.json) |
| `bottleneck-groups` | `blocked` | [bottleneck-groups.json](bottleneck-groups.json): chưa có lượt đồng thời chồng đủ lâu, LAN B↔C chưa đo trên hai máy |

**Quyết định của chủ dự án (01/12/2026).** Cổng mở #10 chỉ còn yêu cầu `goodput-samples` ([cấu hình](../../../.github/issue-readiness.json)). `bottleneck-groups` vẫn giữ `blocked` trong báo cáo này và chuyển thành điều kiện nghiệm thu của #10: scheduler nhận năng lực nhóm nghẽn từ số đo hoặc cấu hình đã khóa cho ca thử, như AGENTS.md quy định. Không giá trị năng lực nào được suy ra từ ca đo này. Ca đồng thời `--repeat 30` đã hủy, nên số đo cho phần đó cần lấy trong nghiệm thu #10, cùng LAN B↔C hai máy (#104).

## Profile đã khóa

- Croc 11.6.5. SHA-256 executable theo nền tảng:
  - Windows x64 (A, D): `1c59981c97f704baba20c59018c1d19047b67ed9c5a70c460e13d1eb733da22e`
  - macOS arm64 (B): `56d4c1845f2638217c6e8fe2464e3db19db518a0772b570aafbe61af0125a54b`
  - Linux arm64 (C, B↔C): `93648f374ef5dcdb9e64d78ca9729f13af3e723312db44278970695be877f2d2`
- Tuyến A→B, A→C, A→D đi qua relay công cộng mặc định của Croc (`--no-local`, `--no-compress`). B↔C đi qua relay Croc riêng trên Docker internal bridge ([profile](received/docker-bc-profile.json)).
- Batch 8.000.000 byte dữ liệu ngẫu nhiên tổng hợp. Slot 1 RX/1 TX, mỗi tuyến một transfer tại một thời điểm.
- Thử đường trực tiếp: bản dựng `croc-direct` của #89 (`11.6.5-ratatoss.direct.1`, Windows x64 SHA-256 `cf97a2c0d4ad54aef53edddee703d2ffa43435e1aae693ae826d35d4c27f8944`) với `--transport derp --direct-only`.

## Kết quả

Số liệu sinh bằng [runner/summarize.py](runner/summarize.py) từ log thô. Bộ tổng hợp ghép TX/RX theo tuyến, profile, độ dài và SHA-256 payload. Bảng dùng các lượt chạy một mình qua relay có hai đầu đều `ok`. Runner cũ tính setup ước lượng từ lúc mở Croc tới cập nhật thanh tiến độ đầu tiên, và tốc độ ước lượng từ mốc đó tới lúc tiến trình thoát. Các trường timing chuẩn để trống theo runbook khi thiếu mốc byte đầu và byte cuối. [Quy tắc lưu bằng chứng](../../../docs/experiments.md#thu-thập-và-lưu-bằng-chứng)

`received/` gồm mọi log RX đã gửi trên #102. Mỗi tệp được đối chiếu với SHA-256 người gửi công bố trước khi lưu. Log của D được gửi theo CRLF và lưu LF theo `.gitattributes`. SHA-256 CRLF của bản 17, 27 và 30 dòng đều khớp giá trị Bảo công bố. A→D giảm từ 12,8 xuống 6,45 Mbit/s khi có đủ log: ba lượt tuần tự đầu ca nhanh hơn các lượt `--repeat` sau đó, và số mới khớp các số đo riêng của D trên #102. [B sequential](https://github.com/Hkoado/Ratatoss/issues/102#issuecomment-7287708670) · [B repeat 2](https://github.com/Hkoado/Ratatoss/issues/102#issuecomment-7288699516) · [B repeat 3](https://github.com/Hkoado/Ratatoss/issues/102#issuecomment-7288895170) · [B direct-only](https://github.com/Hkoado/Ratatoss/issues/102#issuecomment-7289539174) · [D 17](https://github.com/Hkoado/Ratatoss/issues/102#issuecomment-7288661154) · [D 27](https://github.com/Hkoado/Ratatoss/issues/102#issuecomment-7288827729) · [D 30](https://github.com/Hkoado/Ratatoss/issues/102#issuecomment-7289228621)

| Tuyến | Lượt khớp | Setup RX ước lượng | Tốc độ TX ước lượng | Khoảng tốc độ ước lượng |
| --- | ---: | ---: | ---: | --- |
| A→B | 46 | 3.800 ms | 30,7 Mbit/s | 15,8–39,9 Mbit/s |
| A→C | 1 | 9.377 ms | 23,9 Mbit/s | một mẫu |
| A→D | 19 | 4.137 ms | 6,45 Mbit/s | 3,6–17,1 Mbit/s |
| B→C | 3 | 560 ms | 5,72 Gbit/s | `same-host-docker` |
| C→B | 3 | 559 ms | 4,18 Gbit/s | `same-host-docker` |

- A→C và B↔C chạy trên cùng Mac với B. Số B↔C không đại diện LAN hai máy, phần đó thuộc #104.
- **Đường trực tiếp từ A**: 3/3 lượt A→D và 3/3 lượt A→B chạy `--direct-only` đều kết thúc với `DIRECT_PATH_UNAVAILABLE`. B dùng bản `croc-direct` darwin-arm64 tự dựng (SHA-256 `a4f22182501c09c88e76a3b944dde79150d86c66ffc64369c9ec192ffde19747`, chưa ghim). Hai tuyến cùng hỏng, nên trong ca này A không xuyên được NAT. Bản dựng đã chặn đúng việc lùi về relay. Các lượt này không có setup hay goodput. Log RX phía B ([A-B-receive-direct.jsonl](received/A-B-receive-direct.jsonl)) ghi 6 batch, đều `failed` và không có payload: batch 1 báo `DIRECT_PATH_UNAVAILABLE`, batch 2–6 chạy sau khi sender A đã dừng. Trong sản phẩm, relay vẫn là đường dự phòng sau khi chính đích xác nhận, theo [ADR 0003](../../../spec/governance/adr/0003-direct-transfer-preference.md#xác-nhận-khi-chuyển-qua-relay).
- Lượt ghi `failed` hoặc thiếu log RX vẫn nằm trong log thô và trong `rows` của từng tuyến, không được tính vào trung vị.

## Lượt loại bỏ

Croc 11.6.5 chọn phòng relay theo bốn ký tự đầu của mã. Trước commit `27574e1`, mọi mã đều bắt đầu bằng `r21-`, nên các tuyến dùng chung một phòng và các lượt "đồng thời" bị xếp nối tiếp. Các lượt có nhãn `concurrent-*` bắt đầu trước 18:42Z được giữ làm bằng chứng thô và gắn `excluded-shared-relay-room`. Từ `27574e1`, mã của từng batch có tiền tố HMAC riêng theo tuyến và lượt.

## Còn thiếu cho `bottleneck-groups`

- **Uplink A dùng chung** chỉ có hai cặp batch A→B × A→D chồng nhau theo cửa sổ ước lượng từ thanh tiến độ, tổng khoảng 2,8 s. `capacity_bps` để `null`. Mọi mẫu A đều qua relay công cộng, nên giới hạn chung có thể nằm ở relay.
- **LAN B↔C**: chưa đo trên hai máy cùng LAN (#104).
- **Máy nhận dùng chung B/C**: chưa chạy A→B và A→C đồng thời.
- **Slot**: mới có cấu hình 1 RX/1 TX, chưa có số đo.

Ca đồng thời `--repeat 30` (nhãn `concurrent-AB-direct-AD-relay`) đã hủy giữa chừng ngày 01/12/2026. Hồ sơ chỉ lưu phần A→B `--direct-only` của ca này, và không batch nào có payload nhận. Báo cáo này chốt từ dữ liệu đã có, không chạy thêm ca nào. Số đo cho các mục trên thuộc phần nghiệm thu của #10.

## Chạy lại

```
python bench/artifacts/r21-preflight/runner/r21_croc.py send    --croc <croc> --route A-D --mode relay [--repeat N] [--transport derp --direct-only]
python bench/artifacts/r21-preflight/runner/r21_croc.py receive --croc <croc> --route A-D --mode relay [--repeat N] [--transport derp --direct-only]
python bench/artifacts/r21-preflight/runner/summarize.py
```

Hai đầu nhập chung mã qua `CROC_SECRET` hoặc lời nhắc không hiện ký tự. Đầu ra Croc được rút về thông điệp cố định. `.gitattributes` giữ LF cho thư mục này để SHA-256 trong `readiness.json` khớp sau khi checkout.

Để bổ sung mẫu timing, lưu các lượt TX/RX có mốc thực từ bộ đo đã khóa dưới cùng định dạng JSONL. Đặt `timing_method` là `payload-byte-markers` và ghi `session_started_monotonic_ms`, `first_payload_byte_monotonic_ms`, `last_payload_byte_monotonic_ms` trên đồng hồ của từng đầu. Lưu bằng chứng cho các mốc quan sát được. Bộ tổng hợp chỉ mở `goodput-samples` khi có cặp hợp lệ ở cả A→B, A→C, A→D trên đúng pin Croc và profile relay đã khóa.
