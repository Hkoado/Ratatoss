# Croc chỉ truyền trực tiếp · Issue #89

Bản dựng Croc v11.6.5 có thêm chính sách chỉ truyền trực tiếp theo [ADR 0003](../../spec/governance/adr/0003-direct-transfer-preference.md#thiết-kế-phiên-croc-và-chọn-ipv4ipv6). Croc upstream và Tailscale v1.104.5 chưa có cơ chế này. Profile `derp` của bản ghim mở luồng tệp trên DERP trước khi có đường UDP trực tiếp, nên việc Ratatoss đọc `path=` rồi dừng tiến trình không chứng minh được rằng không có byte tệp nào đi qua relay.

## Bản vá

| Tệp | Áp vào | Thay đổi |
| --- | --- | --- |
| [croc-direct-only.patch](patches/croc-direct-only.patch) | Nguồn Croc tại tag `v11.6.5` (commit `b97d50e`) | Cờ `--direct-only` cho cả hai đầu. Bên gửi bắt buộc dùng `--transport derp`. Feature `ratatoss-direct-only-v1` đi trong gói PAKE để báo `direct-only unsupported by peer` khi peer thiếu khả năng. Chính sách được ràng buộc vào transcript xác nhận khóa PAKE, nên peer không bật cùng chính sách sẽ thất bại trước khi mở kênh dữ liệu. Tắt mọi fallback sang croc relay. Bundle Tailcat dừng phiên khi thiếu đường trực tiếp quá 10 giây và ghi `Tailcat transport: direct path lost`. Dòng tóm tắt Tailcat thêm `derp_data_bytes`, `relay_blocked_packets` và `direct_only`. Phiên bản báo `11.6.5-ratatoss.direct.1`. |
| [magicsock-direct-only.patch](patches/magicsock-direct-only.patch) | `vendor/tailscale.com` sau `go mod vendor` | Khi bật chính sách, `endpoint.send()` chỉ gửi gói WireGuard tới địa chỉ UDP trực tiếp. Nhánh DERP và peer relay bị bỏ như mất gói, đồng thời đếm số gói bị chặn. Disco vẫn dùng DERP để dò đường. Bộ đếm `derp_data_bytes` ghi số byte WireGuard thực sự giao cho DERP, không gồm disco. |

Mỗi đầu tự thực thi chính sách trong tiến trình của mình. TX không gửi gói tệp qua relay, RX không gửi gói phản hồi qua relay. Kênh điều khiển và PAKE của Croc vẫn đi qua điểm ghép phiên TCP 9009, như ADR 0003 cho phép.

## Dựng và kiểm

Workflow [Croc direct-only](../../.github/workflows/croc-direct.yml) chạy khi thư mục này thay đổi.

1. [build.py](build.py) clone Croc tại commit đã ghim, kiểm Go `go1.27.3`, áp bản vá Croc, chạy `go mod vendor`, rồi áp bản vá magicsock vào `vendor/tailscale.com`.
2. Chạy `go vet` cho các gói đã sửa cùng test của chúng, và test Go mới cho ràng buộc chính sách PAKE và ngưỡng mất đường trực tiếp.
3. Dựng `windows-amd64/croc.exe` và `linux-amd64/croc` với `CGO_ENABLED=0 -trimpath -buildvcs=false -ldflags="-s -w -buildid="`. Ghi `manifest.json` gồm commit, toolchain, SHA-256 của bản vá và từng binary. Job `pins` chạy `build.py --check-manifest` để so manifest với bản vá trong checkout và `PINNED_SHA256`, báo lỗi khi lệch hoặc chưa ghim.
4. [e2e.py](e2e.py) chạy năm ca trên một máy Linux qua điểm ghép `1.getcroc.com:9009`: truyền trực tiếp với 0 byte WireGuard qua DERP, RX bị chặn UDP trực tiếp nên lượt thất bại mà vẫn 0 byte qua DERP, ca đối chứng không bật chính sách để chứng minh bộ đếm thấy byte relay, peer thiếu khả năng bị từ chối ở bước PAKE, và mất UDP sau khi RX đã ghi dữ liệu. Ca mất đường dùng sudo không tương tác cho iptables/ip6tables trên runner Linux, chỉ chặn cổng UDP của RX và gỡ luật khi kết thúc. Báo cáo kiểm cả hai tiến trình tự kết thúc, không reconnect và hai bộ đếm DERP bằng 0. Job này dùng dịch vụ công cộng nên không chặn PR. Báo cáo được lưu thành artifact.

Digest đã ghim của bản dựng hiện tại:

| Binary | SHA-256 | Byte |
| --- | --- | --- |
| `windows-amd64/croc.exe` | `cf97a2c0d4ad54aef53edddee703d2ffa43435e1aae693ae826d35d4c27f8944` | 24.074.752 |
| `linux-amd64/croc` | `be440f6d2fbd25003b1f0260ebc00a010fd6387e3bb80f36ea9b7681d1977060` | 23.990.396 |

Khi đổi bản vá hoặc toolchain, cập nhật `PINNED_SHA256` trong `build.py` và `DIRECT_ONLY_WINDOWS_X64_SHA256` trong `transport.py` cùng một commit.

Chạy tại chỗ trên máy có Go đúng phiên bản:

```sh
python packaging/croc-direct/build.py --work /tmp/croc-direct-src --out /tmp/croc-direct-dist --check-pins
python packaging/croc-direct/e2e.py --croc /tmp/croc-direct-dist/linux-amd64/croc --work /tmp/croc-direct-e2e --report /tmp/croc-direct-e2e.json
```

## Dùng trong adapter

`RelayProfile(..., transport="derp", direct_only=True)` yêu cầu binary có digest `DIRECT_ONLY_WINDOWS_X64_SHA256` trong [transport.py](../../ratatoss/transport.py), báo đúng phiên bản trên và có cờ `--direct-only` trong help. Adapter thêm cờ cho cả TX và RX. Một lượt chỉ được công bố khi tóm tắt báo `direct_only=true` và `derp_data_bytes=0`, tiến trình thành công và batch qua kiểm SHA-256. Mẫu `path` khi đóng chỉ dùng để chẩn đoán. Lỗi được phân loại thành `DIRECT_ONLY_UNSUPPORTED`, `DIRECT_PATH_UNAVAILABLE`, `DIRECT_PATH_LOST` hoặc `RELAY_PAYLOAD_DETECTED` để #9 hiển thị lý do cho đúng đích. Xem [runbook adapter](../../spec/operations/croc-adapter-runbook.md#profile-chỉ-truyền-trực-tiếp).

## Chưa chạy

- Các ca nghiệm thu LAN, WAN chỉ IPv4, WAN chỉ IPv6, hai họ cùng thông, cả hai không thông và mất đường giữa phiên trên máy thật. Hồ sơ #60 và #78 giữ nguyên làm mốc đối chứng.
- Tái sử dụng kết nối theo cặp (phần 2 của #89). Issue yêu cầu làm sau khi đã chứng minh đường trực tiếp trên lab. Croc CLI hiện mở một phiên cho mỗi tệp.
