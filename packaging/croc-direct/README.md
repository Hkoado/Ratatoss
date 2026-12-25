# Croc chỉ truyền trực tiếp · Issue #89

Thư mục này còn dựng sidecar kênh điều khiển `ratatoss-link` của #98, xem [mục riêng](#sidecar-kênh-điều-khiển-ratatoss-link--98).

Bản dựng Croc v11.6.5 có thêm chính sách chỉ truyền trực tiếp theo [ADR 0003](../../spec/governance/adr/0003-direct-transfer-preference.md#thiết-kế-phiên-croc-và-chọn-ipv4ipv6). Croc upstream và Tailscale v1.104.5 chưa có cơ chế này. Profile `derp` của bản ghim mở luồng tệp trên DERP trước khi có đường UDP trực tiếp, nên việc Ratatoss đọc `path=` rồi dừng tiến trình không chứng minh được rằng không có byte tệp nào đi qua relay.

## Bản vá

| Tệp | Áp vào | Thay đổi |
| --- | --- | --- |
| [croc-direct-only.patch](patches/croc-direct-only.patch) | Nguồn Croc tại tag `v11.6.5` (commit `b97d50e`) | Cờ `--direct-only` cho cả hai đầu. Bên gửi bắt buộc dùng `--transport derp`. Feature `ratatoss-direct-only-v1` đi trong gói PAKE để báo `direct-only unsupported by peer` khi peer thiếu khả năng. Chính sách được ràng buộc vào transcript xác nhận khóa PAKE, nên peer không bật cùng chính sách sẽ thất bại trước khi mở kênh dữ liệu. Tắt mọi fallback sang croc relay. Bundle Tailcat dừng phiên khi thiếu đường trực tiếp quá 10 giây và ghi `Tailcat transport: direct path lost`. Khi có hoặc đổi đường trực tiếp, bundle ghi `Tailcat transport: path=direct family=v4` hoặc `family=v6`, không ghi địa chỉ. Khi mở đường, bên nhận gửi lại lời chào `meow` mỗi giây trong hạn 10 giây sẵn có, các luồng của một phiên dùng chung nhịp này, và hai bên báo lại địa chỉ mỗi 2 giây trong tối đa 30 giây cho tới khi có đường trực tiếp. Bản gốc chỉ gửi mỗi gói này một lần qua DERP nên mất một gói là hỏng cả phiên. Dòng `Tailcat path setup:` chỉ ghi số đếm của bước này. Tailcat gốc bỏ phần xin router mở cổng (UPnP, NAT-PMP, PCP) của Tailscale, bản vá nối lại phần này và chỉ xin cổng có hạn 15 phút, không xin cổng vĩnh viễn. Dòng tóm tắt Tailcat thêm `derp_data_bytes`, `relay_blocked_packets` và `direct_only`. Phiên bản báo `11.6.5-ratatoss.direct.6`. |
| [magicsock-direct-only.patch](patches/magicsock-direct-only.patch) | `vendor/tailscale.com` sau `go mod vendor` | Khi bật chính sách, `endpoint.send()` chỉ gửi gói WireGuard tới địa chỉ UDP trực tiếp. Nhánh DERP và peer relay bị bỏ như mất gói, đồng thời đếm số gói bị chặn. Disco vẫn dùng DERP để dò đường. Bộ đếm `derp_data_bytes` ghi số byte WireGuard thực sự giao cho DERP, không gồm disco. |

Mỗi đầu tự thực thi chính sách trong tiến trình của mình. TX không gửi gói tệp qua relay, RX không gửi gói phản hồi qua relay. Kênh điều khiển và PAKE của Croc vẫn đi qua điểm ghép phiên TCP 9009, như ADR 0003 cho phép.

## Dựng và kiểm

Workflow [Croc direct-only](../../.github/workflows/croc-direct.yml) chạy khi thư mục này thay đổi.

1. [build.py](build.py) clone Croc tại commit đã ghim, kiểm Go `go1.27.3`, áp bản vá Croc, chạy `go mod vendor`, rồi áp bản vá magicsock vào `vendor/tailscale.com`.
2. Chạy `go vet` cho các gói đã sửa cùng test của chúng, và test Go mới cho ràng buộc chính sách PAKE và ngưỡng mất đường trực tiếp.
3. Dựng `windows-amd64/croc.exe`, `linux-amd64/croc` và `darwin-arm64/croc` với `CGO_ENABLED=0 -trimpath -buildvcs=false -ldflags="-s -w -buildid="`. Ghi `manifest.json` gồm commit, toolchain, SHA-256 của bản vá và từng binary. Job `pins` chạy `build.py --check-manifest` để so manifest với bản vá trong checkout và `PINNED_SHA256`, báo lỗi khi lệch hoặc chưa ghim.
4. Sau khi dựng xong Croc, chép `ratatoss-link/*.go` vào `cmd/ratatoss-link` và `ratatoss-link/tailcat/ratatoss_link.go` vào `internal/tailcat` của cùng cây nguồn, chạy `go vet` và `go test`, rồi dựng `ratatoss-link` cho `windows-amd64`, `linux-amd64` và `darwin-arm64` với cùng cờ dựng. Tệp nguồn sidecar được chép sau khi dựng Croc. Manifest ghi thêm khóa `ratatoss_link` gồm phiên bản, SHA-256 từng tệp nguồn và từng binary. `--check-manifest` so cả ba với `LINK_VERSION`, nguồn trong checkout và `PINNED_LINK_SHA256`.
5. [e2e.py](e2e.py) chạy sáu ca trên một máy Linux qua điểm ghép `1.getcroc.com:9009`: truyền trực tiếp một hoặc hai batch với 0 byte WireGuard qua DERP, RX bị chặn UDP trực tiếp nên lượt thất bại mà vẫn 0 byte qua DERP, ca đối chứng không bật chính sách để chứng minh bộ đếm thấy byte relay, peer thiếu khả năng bị từ chối ở bước PAKE, và mất UDP sau khi RX đã ghi dữ liệu. Ca mất đường dùng sudo không tương tác cho iptables/ip6tables trên runner Linux, chỉ chặn cổng UDP của RX và gỡ luật khi kết thúc. Báo cáo kiểm cả hai tiến trình tự kết thúc, không reconnect và hai bộ đếm DERP bằng 0. Job này dùng dịch vụ công cộng nên không chặn PR. Báo cáo được lưu thành artifact.

Digest đã ghim của bản dựng hiện tại:

| Binary | SHA-256 | Byte |
| --- | --- | --- |
| `windows-amd64/croc.exe` | `ada16913caaa225c2718dbda4879edb4087def4e2d3a252abca738530d06bb9b` | 24.342.016 |
| `linux-amd64/croc` | `801f1107658f8ad42888f5588a0b3adb46b84c2a67179820f847954cd430937d` | 24.256.636 |
| `darwin-arm64/croc` | `659e4bdb7414cfe10bc6dc721e851ceaac1aea5e6c11d8763c6616776ab5dd97` | 22.463.970 |
| `ratatoss-link/windows-amd64/ratatoss-link.exe` | `bdfc61cb55796d990ea24e8b0f7288e3693e99e70fb461c27a93dbd598e23995` | 20.908.032 |
| `ratatoss-link/linux-amd64/ratatoss-link` | `dd470ee9bbeff81c945761b054088d271000333eb4d3c5f0f0eb72880431c716` | 20.865.148 |
| `ratatoss-link/darwin-arm64/ratatoss-link` | `80aa829944106cd43cd253528ed14efa74e409e8034cfa8d6025d92575626777` | 19.225.906 |

Khi đổi bản vá hoặc toolchain, cập nhật `PINNED_SHA256` trong `build.py` cùng digest tương ứng trong `transport.py`.

Khi đổi nguồn `ratatoss-link`, bản vá hoặc toolchain, cập nhật `PINNED_LINK_SHA256` trong `build.py`, `LINK_WINDOWS_X64_SHA256` trong [link.py](../../ratatoss/link.py) và bảng trên cùng một commit. Đổi `Version` trong `main.go` thì đổi `LINK_VERSION` ở cả `build.py` và `link.py`.

Chạy tại chỗ trên máy có Go đúng phiên bản:

```sh
python packaging/croc-direct/build.py --work /tmp/croc-direct-src --out /tmp/croc-direct-dist --check-pins
python packaging/croc-direct/e2e.py --croc /tmp/croc-direct-dist/linux-amd64/croc --work /tmp/croc-direct-e2e --report /tmp/croc-direct-e2e.json
python packaging/croc-direct/link_e2e.py --link /tmp/croc-direct-dist/ratatoss-link/linux-amd64/ratatoss-link --work /tmp/ratatoss-link-e2e --report /tmp/ratatoss-link-e2e.json
python packaging/croc-direct/pairing_e2e.py --croc <croc 11.6.5> --link /tmp/croc-direct-dist/ratatoss-link/linux-amd64/ratatoss-link --work /tmp/pairing-e2e --report /tmp/pairing-e2e.json
```

## Dùng trong adapter

`RelayProfile(..., transport="derp", direct_only=True)` yêu cầu binary khớp digest của nền tảng trong [transport.py](../../ratatoss/transport.py), báo đúng phiên bản trên và có cờ `--direct-only` trong help. Adapter thêm cờ cho cả TX và RX. Một lượt chỉ được công bố khi tóm tắt báo `direct_only=true` và `derp_data_bytes=0`, tiến trình thành công và batch qua kiểm SHA-256. Mẫu `path` khi đóng chỉ dùng để chẩn đoán. Lỗi được phân loại thành `DIRECT_ONLY_UNSUPPORTED`, `DIRECT_PATH_UNAVAILABLE`, `DIRECT_PATH_LOST` hoặc `RELAY_PAYLOAD_DETECTED` để #9 hiển thị lý do cho đúng đích. Xem [runbook adapter](../../spec/operations/croc-adapter-runbook.md#profile-chỉ-truyền-trực-tiếp).

### Đo đường dữ liệu trên bản cài · #153

Bản Full dùng cùng Croc đã vá cho truyền trực tiếp và truyền qua relay Croc sau khi đích đồng ý. Chỉ tiến trình nhận bật `--ratatoss-measure`. Croc gửi cho adapter loại đường và thời gian từ lúc RX yêu cầu các chunk của batch đến khi ghi xong chunk cuối, không kèm địa chỉ, token hay mã Croc. Controller tính số bit payload đã xác minh chia cho thời gian này và ghi mẫu mới nhất theo cặp có hướng và theo loại đường.

Với đường trực tiếp, Magicsock chỉ xét nguồn UDP của gói dữ liệu đã qua xác thực WireGuard. Nguồn nằm trong mạng kết nối trực tiếp với máy nhận được ghi `lan`, nguồn ngoài các mạng đó được ghi `wan`. Croc bỏ mẫu khi thấy nhiều loại đường trong phiên hoặc khi phải nối lại. Với đường relay, Croc dựa vào kênh dữ liệu đã chọn và bản cài tắt dò relay cục bộ cho phiên đo. Sidecar tiếp tục phục vụ kênh điều khiển.

## Sidecar kênh điều khiển `ratatoss-link` · #98

[ADR 0004 §2](../../spec/governance/adr/0004-device-identity-discovery.md#quyết-định) đặt kênh điều khiển giữa các Node trên Tailcat. Gói `internal/tailcat` của Croc không import được từ ngoài module, nên sidecar được dựng ngay trong cây nguồn Croc đã vá. Nguồn ở [ratatoss-link/](ratatoss-link/), phía Node ở [ratatoss/link.py](../../ratatoss/link.py).

- **Khởi động.** Trước lần chạy đầu tiên, `LinkSidecar.start()` và `pick_region()` gọi `verify_link_executable()`: trên Windows bắt buộc digest ghim, nơi khác kiểm digest khi caller đưa vào và luôn kiểm phiên bản. `ratatoss-link serve` đọc một dòng JSON trên stdin gồm khóa nghe, khóa quay số, vùng DERP ghim và token API ngẫu nhiên của lần chạy. Khóa riêng không nằm trên dòng lệnh hay log. Sidecar in một dòng sẵn sàng gồm địa chỉ API loopback, hai khóa công khai, vùng và phiên bản. Node kiểm dòng này khớp danh tính của mình. Khi stdin đóng (Node thoát), sidecar tự dừng.
- **Listener.** Listener Tailcat dùng khóa nghe và chỉ có vùng DERP ghim trong DERP map. Sidecar kiểm điều này khi khởi động. Allowlist luôn có một khóa canh vô chủ, vì allowlist rỗng của Tailcat cho mọi client vào. Kết nối vào chỉ được chuyển tiếp khi cổng đường hầm có trong bảng dịch vụ (đích bắt buộc là loopback) và khóa quay số của đầu kia còn trong danh sách cho phép. Gỡ một khóa thì cắt ngay kết nối đang mở của nó và từ chối kết nối mới, kể cả khi peer WireGuard cũ còn trong Tailcat.
- **Quay số.** Mỗi cặp (khóa nghe của đầu kia, vùng) dùng một client Tailcat với khóa quay số của thiết bị, và mỗi cổng đường hầm có một cổng loopback riêng. Client chỉ đăng ký với listener ở lần dùng đầu, nên khi lần quay số đầu thất bại, sidecar dựng client mới và thử lại một lần. Cổng bị từ chối nghĩa là đường hầm vẫn chạy, nên sidecar giữ nguyên client và các kết nối đang mở. Client cũ được đóng hẳn cả netstack trước khi thay, vì `Close` của Tailcat bỏ sót phần này và mỗi lần gọi hỏng sẽ giữ bộ nhớ mãi (#189).
- **API loopback** (`Authorization: Bearer <token>`): `GET /v1/status`, `PUT /v1/allowed`, `PUT /v1/services`, `POST /v1/dials`, `DELETE /v1/dials?peer=…`, `POST /v1/shutdown`. Status ghi đường đi của từng peer (`direct`, `derp`, `idle`) cùng họ địa chỉ, không ghi IP, kèm bộ đếm `derp_data_bytes` của cả tiến trình. Bộ đếm này lấy từ bản vá magicsock, đếm mọi byte WireGuard giao cho DERP. Sidecar không bật direct-only, vì ADR 0004 cho phép lưu lượng điều khiển đi DERP.
- **Vùng nhà.** `ratatoss-link pick-region` đo độ trễ tới DERP map Tailcat một lần. `ensure_derp_home_region()` ghi kết quả vào `device-identity.json` bằng `pin_derp_home_region()`, giữ nguyên hai khóa từng byte. Tệp khóa `.device-identity.json.lock` tuần tự hóa việc ghim giữa các tiến trình; bên ghim trước giữ vùng của mình. Vùng đã ghim không bị thay ở đây. DERP map được cache ở `link-derpmap.json` trong thư mục dữ liệu Node.

[link_e2e.py](link_e2e.py) chạy nhiều sidecar trên một máy qua DERP công cộng, mỗi sidecar có danh tính riêng cùng ghim một vùng: listener chỉ có vùng ghim, khóa được phép đi vòng tròn qua dịch vụ loopback khớp SHA-256 và ghi đường cùng họ địa chỉ, listener từ chối chính khóa của mình, khóa lạ và cổng không phục vụ không nhận được byte nào, gỡ khóa thì cắt kết nối đang mở, ca chặn UDP trực tiếp vẫn đi được qua DERP với bộ đếm dương, một khóa quay số tới được hai listener cùng vùng, listener khởi động lại giữ khóa và vùng còn đầu kia nối lại không cần cấu hình lại, đóng stdin thì sidecar dừng. Job `e2e` của workflow chạy script này sau các ca Croc.

Node chạy sidecar khi người dùng mở hoặc nhập mã ghép trực tiếp (PR 3 của #98, [ratatoss/pairing.py](../../ratatoss/pairing.py)): ghim vùng nhà, bật listener với cổng đường hầm `7100` trỏ tới endpoint ghép trên loopback, rồi giữ sidecar tới khi Node tắt.

### Ghép trực tiếp · #98 PR 3

- Máy mở phiên tạo mã `XXXX-XXXX-XXXX` và chạy `croc send` thẻ của mình (tên, hai khóa công khai, vùng ghim, bí mật ghép 256 bit) qua relay `1.getcroc.com:9009`. Mã nằm trong `CROC_SECRET`, đầu ra của Croc bị bỏ. Máy nhập mã nhận thẻ đó rồi gửi lại thẻ của mình bằng mã chiều về suy ra từ bí mật ghép. Một lần PAKE thất bại làm cả hai đầu Croc thoát, phiên kết thúc và lần mở sau có mã mới.
- Hai máy hiện tên, mã nhận diện của nhau và cùng sáu chữ số tính bằng HMAC của bí mật ghép trên hai khóa nghe. Máy nhập mã quay số tới khóa nghe vừa nhận qua sidecar và gửi quyết định mỗi giây, mỗi thông điệp có HMAC theo bí mật ghép. Máy mở phiên chỉ cho khóa quay số đó vào trong lúc chờ xác nhận. Câu trả lời của máy mở phiên mang trạng thái thật của phiên: quyết định cục bộ khi còn chờ, hoặc `ACTIVE`, `EXPIRED`, `FAILED`, `REJECT`. `ACTIVE` chỉ có sau khi máy đó đã lưu cặp. Máy nhập mã chỉ lưu cặp khi nhận `ACTIVE` cho đúng request mang `CONFIRM` của mình, trước khi phiên của chính nó hết hạn. Việc cập nhật allowlist của sidecar được tuần tự hóa, nên một danh sách cũ không ghi đè được lần hủy ghép mới hơn.
- Khi cặp `ACTIVE`, mỗi Node cấp cho máy kia một token theo cặp 256 bit (ADR 0004 mục 5) trong chính các thông điệp xác nhận có HMAC. Bên cấp chỉ lưu SHA-256 trong bảng `pair_tokens`, bên nhận lưu Bearer trong `pair-credentials.json` quyền `0600`. Hủy ghép xóa token đã cấp trong cùng giao dịch, rồi báo máy kia qua `POST /v1/pair/revoke` trên endpoint ghép bằng Bearer máy kia đã cấp. Thông báo chưa tới được thì nằm trong hàng đợi và được gửi lại mỗi 60 giây. Node có cặp `ACTIVE` hoặc thông báo đang chờ thì bật listener ngay khi khởi động.
- [pairing_e2e.py](pairing_e2e.py) chạy hai Node trên một máy với Croc upstream 11.6.5 và `ratatoss-link` thật: hai bên xác nhận rồi cùng `ACTIVE` với đúng khóa và vùng của nhau; chỉ một bên hủy ghép và thông báo hủy làm bên kia hủy theo, rồi ghép lại; máy mở phiên từ chối; mã sai khác phòng relay chỉ làm hỏng phía nhập mã, mã sai cùng phòng làm hỏng cả hai và phiên sau có mã mới. Job `e2e` tải Croc Linux đã ghim SHA-256 để chạy script này.

## Chưa chạy

- Các ca nghiệm thu LAN, WAN chỉ IPv4, WAN chỉ IPv6, hai họ cùng thông, cả hai không thông và mất đường giữa phiên trên máy thật. Hồ sơ #60 và #78 giữ nguyên làm mốc đối chứng.
- Tái sử dụng kết nối theo cặp (phần 2 của #89). Issue yêu cầu làm sau khi đã chứng minh đường trực tiếp trên lab. Croc CLI hiện mở một phiên cho mỗi tệp.
- `ratatoss-link` trên hai máy, hai mạng khác nhau hay sau CGNAT. Hiện mới chạy nhiều sidecar trên cùng một máy macOS arm64.

### Phiên Croc nhiều batch

Bản vá `.4` có cờ `--ratatoss-multi` ở cả hai đầu. Ratatoss gửi thư mục staging chứa các tên batch tổng hợp. Khi đóng tệp, Croc báo tên batch, loại đường đo được, trạng thái direct-only và số byte dữ liệu mà WireGuard đã gửi qua DERP. Adapter kiểm kích thước, SHA-256 và bằng chứng đường truyền trước khi cho phép ACK sớm. Node giữ batch cuối đến khi Croc kiểm tra xong chính sách cả phiên.
