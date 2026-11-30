# Hồ sơ chuẩn bị lab A/B/C/D · Issue #60

Ngày kiểm fixture 2026-11-26 (UTC+07:00), trên Windows, theo hồ sơ tại `49a225c`. Đã xác minh sáu fixture tại workspace. Phiên 00:30 ngày 28/11/2026 dùng bốn vai trò trên ba máy theo bố trí đã chốt. B và C đã chạy hai chiều trên cùng Mac. Lúc 00:46, A gửi sang B qua relay công cộng trong khi B gửi sang C. Lúc 01:55, A gửi sang B qua Tailcat direct IPv6 trong khi B gửi sang C. [Phiếu chạy lab](https://github.com/Hkoado/Ratatoss/blob/e62dfe2/bench/artifacts/r14-preflight/lab-session.md) · [Số đo phiên 00:30](2026-11-28-0030-bc.json) · [Số đo A→B đồng thời B→C](2026-11-28-0046-wan.json) · [Issue #60](https://github.com/Hkoado/Ratatoss/issues/60) · [Runbook thử nghiệm](../../../docs/experiments.md)

## Kiểm kê đầu mút

Vai trò dưới đây theo kịch bản demo. Chốt định danh lab, hệ điều hành, quyền và lịch với người phụ trách từng máy trước phiên đo.

| Node | Vai trò dự kiến | Định danh lab / OS và build | Quyền / lịch (kèm múi giờ) | Trạng thái và lý do |
| --- | --- | --- | --- | --- |
| A | Gửi fixture 32 MiB sang B | Khoa · Windows 11 Pro 23H2, build 22631.6199, x64 | Khoa xác nhận sẵn sàng trong phiên 00:30 UTC+7 | Đã kiểm hash fixture và TCP tới relay WAN. B nhận đủ `a-32mib.bin` từ A qua relay công cộng lúc 00:47:09 theo đồng hồ B, SHA-256 khớp. Đồng hồ A nhanh 38,9 giây. Sau khi trừ độ lệch, sender mở lúc 00:46:44 và thoát mã 0 lúc 00:47:09, khớp mốc tại B. Croc v11.6.5, SHA-256 executable khớp bản phát hành. Lệnh sender đã lược mã nằm trong số đo. [Thông tin sender A](https://github.com/Hkoado/Ratatoss/issues/60#issuecomment-7224902119) · [Số đo tại B](2026-11-28-0046-wan.json) · [Xác nhận A](https://github.com/Hkoado/Ratatoss/issues/60#issuecomment-7224477532) |
| B | Nhận từ A, gửi sang C, thu mốc RX/TX | Huy · Mac ARM64, macOS 27.0.1 (26A434), container Linux aarch64 | Huy vận hành phiên 00:30 UTC+7 | Đã gửi/nhận với C. Đã nhận từ A qua relay WAN trong lúc gửi sang C, với overlap payload 2,995 giây. [Kiểm tra tại B](https://github.com/Hkoado/Ratatoss/issues/60#issuecomment-7224498155) |
| C | Nhận từ B và gửi chiều ngược | Cùng Mac của Huy, container và thư mục nhận riêng | Huy vận hành phiên 00:30 UTC+7 | Hai chiều đã khớp fixture qua relay trên Docker bridge. |
| D | Đích cho ca bốn node | Bảo · Windows 11 Pro 25H2, build 26200.9974, x64 | Bảo đã kiểm OS/build. Giờ chạy ca bốn node và quyền cài ứng viên chờ xác nhận. | Bảo đã nhận `a-32mib.bin` bằng Croc v11.6.5 và kiểm đủ 33.554.432 byte, SHA-256 khớp manifest #3. Còn chờ cài và chạy thử ứng viên #9/#10 theo sơ đồ demo. [Kết quả tại D](https://github.com/Hkoado/Ratatoss/issues/60#issuecomment-7224595577) · [Xác nhận D](https://github.com/Hkoado/Ratatoss/issues/60#issuecomment-7224510940) |

Vị trí chạy controller xác định theo cấu hình demo #11. Xác nhận riêng quyền dùng relay và quyền xem số đếm mạng với người quản lý lab. Vị trí fixture tại mỗi đầu mút ghi ở mục [Bàn giao](#fixture-tại-từng-đầu-mút).

## Fixture đã đối chiếu

Đã đọc kích thước bằng `Get-Item` và tính SHA-256 bằng `Get-FileHash -Algorithm SHA256` trên từng file trong `fixture/` của workspace cục bộ. Sáu cặp kích thước và digest khớp [manifest #3](../../../spec/operations/croc-lab.md#fixture-tổng-hợp-tái-tạo-được). Thư mục này chứa file chưa theo dõi trong Git. Trên từng máy được cấp quyền, tạo lại bằng [script fixture](../../../scripts/make_croc_lab_fixtures.py) hoặc dùng bản sao đã cấp phát, rồi kiểm lại kích thước và hash trên máy đó.

| File | Byte | SHA-256 |
| --- | ---: | --- |
| `fixture/a-32mib.bin` | 33554432 | `25716462de562377f7c3b37dc26507d5cce2d66338af3cc3b415b956b4c2ec8a` |
| `fixture/a-64mib.bin` | 67108864 | `545a0e718c1a1584c397c853018a16581a31cd66377209041f0984778a4a6a67` |
| `fixture/a-128mib.bin` | 134217728 | `cdf2287f633d6558a33bcdbbfd6428708c8f869b3fc4ffb3cca88366703a353c` |
| `fixture/b-to-c-32mib.bin` | 33554432 | `7488ef0ec60bc1027479ca06cdce256d9465d14368e99fd005b3c6797fe62679` |
| `fixture/b-to-c-64mib.bin` | 67108864 | `69befdfa85c9f9d3283797ebe5869630fd52bd685afa52f651246357930d6c84` |
| `fixture/b-to-c-128mib.bin` | 134217728 | `f9205ac9406aed59a117658ac37648e3c85a49a9b2a37a2a349a55101750b5f8` |

Trên macOS arm64, lượt kiểm ở commit `98edb71` đã tạo lại sáu fixture rồi mở lại từng file để đo số byte và SHA-256. Hồ sơ R2.2 lưu số đo theo tên tương đối dưới `fixture/`. Vị trí và cách kiểm fixture tại từng đầu mút ghi ở mục [Bàn giao](#fixture-tại-từng-đầu-mút). [Số đo sáu fixture](../r22-preflight/fixture-hashes.json) · [Trạng thái đầu vào #12](../r22-preflight/readiness.json)

## Phiên đo B↔C

[Hồ sơ #40](../r02-preflight/README.md) dùng các tiến trình A/B/C trên một máy Windows qua IPv4 loopback. Dùng hồ sơ đó để tra pin và cách kiểm fixture. Phiên #60 dùng B/C trên Docker bridge cùng Mac theo bố trí của chủ dự án.

1. Ghi máy vật lý và môi trường Croc riêng của B và C. Ghi topology đã lược bí mật, vai trò relay, interface và quy tắc tuyến áp dụng. Trên A, B, C và máy relay được sử dụng, lưu OS/build, kết quả `croc --version` và SHA-256 của đúng executable mà lệnh chạy sẽ gọi. Trước khi chạy, lưu lệnh đã lược bí mật và khóa cấu hình theo từng phiên, gồm giới hạn upload (`--throttleUpload`), chế độ nhiều luồng (`--no-multi` nếu dùng), nén và cờ chọn đường. Áp dụng cả cho TX trên A vì nó tạo tải RX tại B. Ghi commit, thời điểm kèm múi giờ, cỡ fixture, số lượt, slot RX/TX và tải nền.
2. Chạy riêng B→C và C→B với cùng cỡ fixture, dùng thư mục nhận riêng. Sau đó chạy A→B đồng thời B→C bằng hai fixture độc lập cùng cỡ. So kích thước và SHA-256 ở hai đầu mỗi lần thử, ghi lỗi hoặc timeout và kết quả dọn phiên.
3. Trước khi chạy, kiểm tra bộ quan sát trên đường thử thực tế. Dùng một bộ thu tại B, gắn timestamp monotonic tại lúc quan sát cả hai hướng và ghép socket dữ liệu theo phiên Croc. Với capture TCP thụ động, tái lắp byte stream theo sequence TCP, loại byte truyền lại và giữ mốc quan sát của từng đoạn chứa payload. Dùng quy tắc nhận diện vị trí payload trong khung đã xác minh cho đúng phiên bản và cấu hình Croc. [Observer R0.2](../../../scripts/croc_r02_tap.py) là tham chiếu cho Croc v11.6.5 với fixture không nén trên relay loopback. Xác minh riêng quy tắc trên đường LAN và chế độ direct hoặc relay thực tế trước khi dùng số đo. Ghi phương pháp, vị trí quan sát và độ phân giải. Hiện vật chỉ giữ mốc, số byte và metadata đã lược bí mật.
4. Lấy `rx_first` và `rx_last` khi bộ thu thấy byte payload đầu và cuối của A→B tại B, và `tx_first` và `tx_last` từ B→C tại B. Loại bắt tay, header, nonce, thẻ xác thực, ping và byte điều khiển. Chỉ dùng mốc khi cả hai stream quan sát được đầy đủ, số byte payload đối chiếu được với fixture theo cấu hình đã khóa, và đích xác minh SHA-256. Tính `overlap = max(0, min(rx_last, tx_last) - max(rx_first, tx_first))` trên cùng đồng hồ ở B. Nếu thiếu mốc tin cậy, để trống overlap và ghi lý do. Thời gian sống của tiến trình không dùng để suy ra overlap payload.
5. Phân loại từng luồng payload bằng peer trên socket dữ liệu, interface và phần tăng bộ đếm relay gắn được với phiên đó. Ghi `direct` khi quan sát socket dữ liệu giữa hai đầu mút qua interface dự kiến, `relay` khi xác nhận socket dữ liệu đi qua relay, hoặc `unknown` khi không đủ bằng chứng. Bộ đếm relay tổng của ca đồng thời chỉ cung cấp bối cảnh. Lưu riêng bằng chứng socket đã lược bí mật cho A→B và B→C, cùng mốc, cấu hình và log chọn lọc. [Quy tắc thu thập bằng chứng](../../../docs/experiments.md#thu-thập-và-lưu-bằng-chứng)

| Ca | Luồng payload | Trạng thái | Loại đường | Bằng chứng socket / interface / relay | Byte nhận / SHA-256 | Mốc đầu/cuối tại B | Lý do |
| --- | --- | --- | --- | --- | --- | --- | --- |
| B→C riêng | B→C (TX tại B) | Đã chạy | relay | Docker bridge cùng Mac | 32 MiB, SHA-256 khớp | [Mốc tại B](2026-11-28-0030-bc.json) | |
| C→B riêng | C→B (RX tại B) | Đã chạy | relay | Docker bridge cùng Mac | 32 MiB, SHA-256 khớp | [Mốc tại B](2026-11-28-0030-bc.json) | |
| Đồng thời | A→B (RX tại B) | Đã chạy | relay | Relay công cộng `1.getcroc.com`, payload trên cổng 9010 | 32 MiB, SHA-256 khớp | [Mốc tại B](2026-11-28-0046-wan.json), 21,330 giây | |
| Đồng thời | B→C (TX tại B) | Đã chạy | relay | Relay Docker nội bộ trên Mac, cổng 19010 | 32 MiB, SHA-256 khớp | [Mốc tại B](2026-11-28-0046-wan.json), 2,995 giây | |

| Ca | Overlap tại B | Lý do khi thiếu số đo |
| --- | --- | --- |
| A→B đồng thời B→C | 2,995 giây (2.995.028.376 ns) | |

Trong ca đồng thời, B→C bắt đầu sau byte payload đầu tiên của A→B 0,246 giây. B→C xong trước A→B 18,09 giây, nên overlap bằng toàn bộ khoảng payload của B→C. A→B đạt khoảng 1,50 MiB/s qua relay công cộng. B→C chạy với `--throttleUpload 8M` và đạt khoảng 10,68 MiB/s. Hai số này không dùng để so tốc độ giữa hai tuyến.

Ca đồng thời dùng ba tệp trong [wan-runner/](wan-runner/). [`prepare.py`](wan-runner/prepare.py) dựng mạng Docker nội bộ và các container B, C, relay. [`observe.py`](wan-runner/observe.py) bọc [RelayTap R0.2](../../../scripts/croc_r02_tap.py) tại B: cổng 9009–9017 tới relay công cộng và cổng 19009–19010 tới relay nội bộ. [`wan.py`](wan-runner/wan.py) mở receiver A→B, rồi chỉ khởi động B→C khi observer thấy payload A→B đầu tiên. Script này kiểm kích thước và SHA-256 ở B và C, tính overlap, rồi dọn container. `prepare.py` và `observe.py` giữ nguyên byte đã chạy trên máy B và khớp digest trong [số đo](2026-11-28-0046-wan.json). `wan.py` đã được sửa cách ghi log sau ca. Bản đã chạy ghi thẳng output của Croc, gồm cả mã và `--pass` của relay nội bộ. Bản hiện tại không ghi nguyên văn dòng nào của Croc, chỉ ghi thông báo cố định: tiến độ %, `finished receiving` và loại lỗi. Số đo ghi digest của cả hai bản. Bản đã chạy xem tại [commit `f0fee2c`](https://github.com/Hkoado/Ratatoss/blob/f0fee2c/bench/artifacts/r14-preflight/wan-runner/wan.py). Mã WAN được đọc từ tệp riêng rồi xóa, nên không nằm trong repo. Đường dẫn `/private/tmp` và thư mục cache trong script là đường dẫn tạm trên máy B, cần đổi khi chạy lại.

## Chạy thử bộ đo trên Docker

Ba container A/B/C và một relay chạy trên cùng một máy Mac arm64. Mạng Docker chỉ dùng nội bộ và không publish port ra máy chủ. Đã chạy B→C, C→B và A→B đồng thời B→C. Cả bốn lượt nhận đều khớp 32 MiB và SHA-256 với fixture. Bộ quan sát tại B ghi đầu/cuối payload theo cùng đồng hồ monotonic và đếm đủ byte từng hướng. Kết quả này xác nhận quy trình thu số đo qua relay trong môi trường thử cục bộ. Số đo trên hai máy thật cho ca Windows A→Mac B đồng thời B→C nằm ở bảng phía trên. Các lượt A→B dùng Tailcat, gồm ca đồng thời 01:55 đi direct qua IPv6, nằm ở [profile Tailcat](tailcat/README.md). [Kết quả Docker](docker-rehearsal.json) · [Mã chạy thử](../../../scripts/croc_r14_rehearsal.py)

Để chạy lại trên Docker Linux ARM64, dùng bản Croc Linux ARM64 v11.6.5 và bộ fixture đã tạo bằng script của repo. SHA-256 của tệp nén là `095526c841d989ef231ce87634e9d4e1410d390d1fa7e825be9d17170286d5ef`. Script xác minh SHA-256 executable và hai fixture 32 MiB trước khi chạy. [Bản Croc v11.6.5](https://github.com/schollz/croc/releases/tag/v11.6.5)

```sh
python -B -m scripts.croc_r14_rehearsal \
  --croc /path/to/linux-arm64/croc \
  --fixtures /path/to/fixture \
  --output /path/to/new-evidence.json
```

Trước khi chạy lab, điền bảng kiểm kê ở trên cùng đầu mối cấp quyền, giờ chạy và cách truy cập từng máy. Ghi cấu hình tích hợp dự kiến cho #9, gồm vị trí controller, bản Node, đường relay và slot RX/TX. Trên tuyến thực tế, thử bộ đo với fixture đã kiểm rồi ghi loại đường và hiện vật theo từng luồng. Dùng kết quả để hoàn thiện `test-nodes` và `integration-config` cho #9, `measured-lan-bc` cho #11, và `locked-croc-network-slots` cho #12. Ca `same-installer-abcd` tiếp tục dùng ứng viên tích hợp và lịch của #11. [Quy tắc hiện vật](../../../spec/operations/issue-readiness.md#hiện-vật-dùng-cho-phép-kiểm)

## Hai phép kiểm preflight cho #11 · Issue #104

[Issue #104](https://github.com/Hkoado/Ratatoss/issues/104) tạo [trạng thái preflight](readiness.json) cho hai phép kiểm mà [#11](https://github.com/Hkoado/Ratatoss/issues/11) cần trước phiên demo. Danh sách khóa kiểm tra lấy từ [cấu hình Issue readiness](../../../.github/issue-readiness.json), quy tắc hiện vật lấy từ [hợp đồng readiness](../../../spec/operations/issue-readiness.md#hiện-vật-dùng-cho-phép-kiểm) và các bước lấy từ [checklist demo](../../../spec/operations/r14-demo-run-checklist.md). Bộ cài dùng ứng viên Windows 11 x64 kèm Croc direct-only đã merge qua PR #97. Không chạy ca này trên máy đang chạy phiên #89.

| Khóa kiểm tra | Trạng thái | Điều kiện đạt | Còn thiếu để đạt |
| --- | --- | --- | --- |
| `same-installer-abcd` | `blocked` | Cùng một SHA-256 bộ cài trên A/B/C/D; mỗi máy mở được UI loopback, ghi danh với controller và ghép với ít nhất một máy khác | Quyền cài, lịch phiên và SHA-256 bộ cài tại từng máy; hiện vật UI loopback, ghi danh và ghép hai chiều |
| `measured-lan-bc` | `blocked` | Đường B↔C đo thật theo hai chiều trên topology demo, kèm phiên bản Croc, SHA-256 executable, cấu hình relay và cờ đã khóa, cùng SHA-256 payload xác minh tại hai đầu | B và C là hai máy riêng trên LAN của ca demo; phiên đo hai chiều và hiện vật đường truyền đã lược bí mật |

Hai khóa trên chỉ chuyển sang `pass` khi có hiện vật chạy thật. Hồ sơ #60 không dùng thay thế: các lượt B↔C ở đây chạy trên cùng một Mac nên không phản ánh LAN giữa hai máy.

### Phiếu `same-installer-abcd` theo từng Node

Bảng này theo dõi phần bàn giao của tiêu chí. Mỗi ô cần hiện vật riêng đã lược bí mật; giữ trống và ghi `blocked` hoặc `not_run` khi chưa có.

| Node | Vai trò trong demo | Bộ cài và SHA-256 | UI loopback | Ghi danh | Ghép với | Trạng thái |
| --- | --- | --- | --- | --- | --- | --- |
| A | Nguồn job, chạy UI cục bộ | | | | | `not_run` |
| B | Đích nhận và chuyển tiếp | | | | | `not_run` |
| C | Đích cuối | | | | | `not_run` |
| D | Đích nhận | | | | | `not_run` |

### Ca còn hoàn từ #9

Ghi kết quả riêng cho bốn ca dưới đây thay vì gộp vào hai khóa preflight. Trạng thái hiện tại là `not_run` với lý do trong [readiness.json](readiness.json).

| Ca | Quan sát cần lưu | Trạng thái |
| --- | --- | --- |
| Chọn đích đã ghép | Danh sách đích tại A chỉ gồm thiết bị đã ghép; mốc tạo job và định danh đích | `not_run` |
| Xác nhận trước RX | Offer riêng cho từng đích, lựa chọn vị trí lưu, consent, và log controller chưa cấp assignment trước consent | `not_run` |
| Mở lại tab | Đóng rồi mở lại tab trên đích đang nhận, giữ Node chạy, mốc trước/sau và tiến độ của cùng job | `not_run` |
| Giới hạn phiên | Số phiên RX/TX theo hướng, trần hiệu lực và lý do khi chạm giới hạn | `not_run` |

### Phiếu phiên và cách sinh readiness

Ghi phiếu phiên vào một tệp JSON UTF-8 trong thư mục này, cạnh các hiện vật, rồi sinh báo cáo bằng script của repo. Script chỉ đặt `pass` khi đủ mọi điều kiện của khóa đó và từ chối hiện vật còn token, mã Croc hoặc mật khẩu chưa lược.

| Trường | Nội dung |
| --- | --- |
| `installer` | `version`, SHA-256 của bộ cài và `evidence` (manifest hoặc log `Get-FileHash` đã lược bí mật) |
| `nodes.A` … `nodes.D` | `os`, `installer_sha256` đọc tại máy, `loopback_ui`, `enrolled`, `paired_with` (định danh máy khác) và `evidence`. Mỗi Node cần ít nhất một máy trong `paired_with` cũng liệt kê lại Node đó, tức cặp được xác nhận ở cả hai đầu |
| `lan_bc` | `croc_version`, `croc_sha256`, `machine_ids` gồm `B` và `C` là định danh hai máy vật lý khác nhau, `config` gồm `relay`, `route` (`direct` hoặc `relay`) và `flags` |
| `lan_bc.directions` | `b-to-c` và `c-to-b`; mỗi chiều có `from`, `to`, `route` quan sát từ bằng chứng đường truyền của chính chiều đó (phải trùng `config.route`), `bytes`, `payload_sha256`, `elapsed_ms` hữu hạn và dương, cùng `evidence` |
| `cases` | Bốn ca ở bảng trên; mỗi ca có `status` kèm `evidence` khi `pass`, hoặc `reason` khi khác `pass` |

```powershell
python -m scripts.collect_r14_preflight `
  --session bench/artifacts/r14-preflight/session.json `
  --output bench/artifacts/r14-preflight/readiness.json
python -m scripts.collect_r14_preflight --check bench/artifacts/r14-preflight/readiness.json
```

`evidence` là đường dẫn tương đối trong cùng thư mục phiếu, không dùng `..`, không dùng đường dẫn tuyệt đối và không dùng symlink trỏ ra ngoài thư mục. `--output` phải nằm cùng thư mục với `--session`. Script băm từng tệp bằng `hashlib.file_digest(..., "sha256")` rồi ghi SHA-256 chữ thường, đúng định dạng mà `report_blocker` của [Issue readiness](../../../.github/scripts/issue_readiness.py) đối chiếu. `--check` kiểm lại báo cáo với tệp trên đĩa nên chạy trước khi mở PR.

Trạng thái dùng `pass`, `fail`, `timeout`, `blocked`, `not_run` theo [runbook thu bằng chứng](../../../docs/experiments.md#thu-thập-và-lưu-bằng-chứng). Giữ token, mã Croc, mật khẩu relay, khóa TLS và dữ liệu người dùng ngoài hiện vật; thay giá trị của từng trường bí mật bằng `<redacted>`. Script kiểm từng trường, nên một trường đã lược không che trường khác trên cùng dòng. Log văn bản phải đọc được dạng UTF-8 hoặc UTF-16; tệp văn bản không giải mã được bị chặn, còn ảnh, video và PDF không qua bước quét. Khi phiếu thiếu mục, script để khóa ở `blocked` kèm lý do thay vì suy ra số đo.

## Bàn giao

Lab gồm bốn vai trò trên ba máy theo bố trí đã chốt. **B và C chạy trên cùng một Mac**: trong profile relay, B và C là hai container trên Docker bridge; trong profile Tailcat, B và C là hai tiến trình native trên Mac. Mọi số đo B↔C vì vậy không phản ánh đường LAN giữa hai máy riêng.

### Fixture tại từng đầu mút

| Đầu mút | Fixture đang có | Cách tạo hoặc nhận | Cách đã kiểm |
| --- | --- | --- | --- |
| A · Windows (Khoa) | Sáu fixture trong `fixture/` của workspace cục bộ | Theo hồ sơ tại `49a225c`. Nguồn tạo chưa được ghi; có thể tạo lại bằng [script fixture](../../../scripts/make_croc_lab_fixtures.py) | `Get-Item` và `Get-FileHash -Algorithm SHA256` ngày 26/11, khớp [manifest #3](../../../spec/operations/croc-lab.md#fixture-tổng-hợp-tái-tạo-được) |
| B, C · Mac (Huy) | Sáu fixture trong một thư mục cache cục bộ trên Mac, ngoài repo | Tạo bằng script fixture tại `98edb71` | Đo lại byte và SHA-256 sau khi tạo. [Số đo sáu fixture](../r22-preflight/fixture-hashes.json). Mỗi lượt kiểm lại SHA-256 tại thư mục nhận của B và C |
| D · Windows (Bảo) | Chỉ có `a-32mib.bin` | Nhận từ B bằng Croc v11.6.5 | Đủ 33.554.432 byte, SHA-256 khớp manifest. [Kết quả tại D](https://github.com/Hkoado/Ratatoss/issues/60#issuecomment-7224595577). Các fixture khác cần tạo bằng script, hoặc nhận rồi kiểm lại trên D |

### Bên nhận

| Bên nhận | Có thể dùng ngay | Còn thiếu |
| --- | --- | --- |
| [#9 · Smoke tích hợp](https://github.com/Hkoado/Ratatoss/issues/9) | [Kiểm kê đầu mút](#kiểm-kê-đầu-mút) kèm OS/build của A, B, C, D. Fixture và cách kiểm tại từng đầu mút ở bảng trên. Croc v11.6.5 kèm SHA-256 executable: A Windows `1c59981c…`, B/C macOS `56d4c184…`, B/C container Linux `93648f37…` | Quyền và lịch cài, chạy ứng viên #9/#10 trên từng máy. Vị trí controller và cấu hình tích hợp. SHA-256 executable Croc tại D |
| [#11 · Demo bốn Node](https://github.com/Hkoado/Ratatoss/issues/11) | Hiện vật B↔C trên cùng Mac: [B→C và C→B lúc 00:30](2026-11-28-0030-bc.json). Ca đồng thời có overlap đo tại B: [relay WAN A→B lúc 00:46](2026-11-28-0046-wan.json) và [profile Tailcat direct IPv6 lúc 01:55 và 02:11](tailcat/README.md). Runner và hiệu chuẩn bộ đo đi kèm | Ứng viên tích hợp từ #9/#10 và lịch demo để chạy `r14 same-installer-abcd`. Nếu demo yêu cầu B và C là hai máy riêng thì cần thêm số đo B↔C trên LAN thật. Hai khóa `same-installer-abcd` và `measured-lan-bc` trong [readiness](readiness.json) đang `blocked`; mục **Hai phép kiểm preflight cho #11** ở trên ghi điều kiện đạt và phiếu phiên |
| [#12 · Đối chứng](https://github.com/Hkoado/Ratatoss/issues/12) | Digest fixture (`fixture-hash` đạt). Pin Croc và SHA-256 executable của A, B, C. Topology, relay và cờ của từng đầu cho profile relay và profile Tailcat. Bối cảnh mạng: upload của A và download của B tới Cloudflare, ghi trên [#60](https://github.com/Hkoado/Ratatoss/issues/60), chưa phải phép đo độc lập trên tuyến A→B | **Cấu hình đối chứng chờ #6/#12:** relay được duyệt, slot RX/TX theo [ngân sách #6](https://github.com/Hkoado/Ratatoss/issues/6), link rate, latency, loss và nút nghẽn đo độc lập của từng tuyến, SHA-256 executable Croc tại D, topology demo của #11. [Checklist #43](../../../spec/operations/r22-run-checklist.md) · [Trạng thái `locked-croc-network-slots`](../r22-preflight/readiness.json) |

Ứng viên demo #9/#10 và cấu hình đối chứng #6/#12 là hai đầu vào riêng. Hồ sơ này không thay thế bước khóa cấu hình của #12 và không thay thế lịch demo của #11.
