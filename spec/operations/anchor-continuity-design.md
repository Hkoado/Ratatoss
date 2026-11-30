# Thiết kế anchor điều phối và bàn giao trong mạng P2P

**Đề xuất thiết kế, chưa chạy.** Tuyến chính `control`, phối hợp `node-ui`, `transport` và `integration`. Chưa có số issue riêng; thuộc phạm vi [#98](https://github.com/Hkoado/Ratatoss/issues/98) và phụ thuộc quyết định ở [ADR 0005](../governance/adr/0005-anchor-continuity.md). Mọi số liệu trong tệp này là **giá trị khởi điểm đề xuất**, không phải kết quả đo.

**Phạm vi tệp** Thiết kế triển khai cho vai trò anchor, thứ hạng dự phòng, epoch fencing, dựng lại trạng thái job, chọn tuyến và biên tự động hoá. Không sửa `docs/`, `plan/`, `openapi.json`, `controller.sql` hay `node.sql` trong PR này.

## 1. Vai trò và dữ liệu mỗi máy giữ

| Vai trò | Do ai giữ | Quyền | Dữ liệu bắt buộc |
| --- | --- | --- | --- |
| Nguồn | Máy tạo job | Tạo job, phát offer, cấp batch đã có | Manifest canonical, bản nguồn bất biến, `local_batches` |
| Đích | Máy đã `ACCEPTED` | Nhận, xác minh, chuyển tiếp nếu được phép | Consent, vị trí lưu, `local_batches`, `outbox` receipt |
| Anchor | Một thành viên job | Cấp lease, mã phiên, quyết định lịch | Ảnh chụp tổng hợp theo epoch hiện hành |
| Deputy | Thành viên còn lại | Không cấp lease; sẵn sàng claim | Như vai trò gốc của nó |
| Relay | Profile do controller cấp | Chở phần còn thiếu sau xác nhận của đích | Không áp dụng |

Nguyên tắc: **anchor không sở hữu dữ liệu nghiệp vụ**. Consent, batch và receipt thuộc về máy đã tạo ra chúng; anchor chỉ tổng hợp và cấp quyền tạm thời.

## 2. Máy trạng thái của một máy trong job

```text
MEMBER ──(anchor vắng, hạng cao nhất)──► CLAIMING ──(hết grace, không claim cao hơn)──► ACTIVE
   ▲                                        │                                            │
   │                                        └──(thấy claim hạng cao hơn)──► DEPUTY ◄────┘
   │                                                                          │
   └────────────(anchor hiện hành vắng, đến lượt mình)──────────────────────┘

ACTIVE ──(thấy epoch cao hơn)──► DEPUTY
DEPUTY ──(chờ cooldown, anchor vắng)──► CLAIMING
```

- `MEMBER`: chưa từng làm anchor trong job, hoặc đã thoái vị và hết cooldown.
- `CLAIMING`: đã phát claim epoch `n+1`, đang chờ hết `CLAIM_GRACE_S`.
- `ACTIVE`: anchor hiện hành, phát advertise mỗi 5 giây và cấp lease.
- `DEPUTY`: biết anchor khác đang giữ epoch cao hơn; không cấp lease, không phát claim.

Chuyển trạng thái chỉ dựa trên epoch và thứ hạng, không dựa trên địa chỉ mạng hay thời gian tường.

## 3. Thuật toán thứ hạng

```text
rank_key(member, job):
    if member is designated_anchor and member.online: return (4, member.device_id)
    if member is source and member.online:            return (3, member.device_id)
    if member.consent == ACCEPTED:
        if member.verified_count == job.batch_count:  return (2, member.device_id)
        return (1, member.verified_count, member.device_id)
    return (0, member.device_id)
```

- `designated_anchor` là lựa chọn của người dùng khi tạo job; mặc định rỗng, nên máy nguồn đứng đầu.
- `rank_key` được so sánh từ trái sang phải; `device_id` là khóa phá hòa cuối cùng. Không dùng IP, SSID, subnet, hostname hay độ trễ đo được.
- Chỉ thành viên `online` (heartbeat còn hạn) và đã `reconcile` trong epoch hiện hành mới vào bảng xếp hạng.
- `rank_key` được phát trong lời mời job và trong mỗi `anchor_advertise`, nên mọi máy tính ra cùng kết quả mà không cần hỏi anchor.

## 4. Trình tự claim và bàn giao

```text
t0  anchor A phát advertise epoch 3 mỗi 5s
t1  A mất mạng; B, C không nhận advertise
t2  B, C đánh dấu A vắng sau OFFLINE_AFTER_S và 2 kỳ heartbeat
t3  B (hạng cao nhất B thấy) phát claim epoch 4 {device_id, boot_id, batches, rank_key}
t4  C so claim: cùng epoch 4, chọn rank_key cao nhất; C không claim nếu thấy B cao hơn
t5  hết CLAIM_GRACE_S, B thành ACTIVE epoch 4, phát advertise
t6  B gửi yêu cầu reconcile tới B, C (và A nếu quay lại)
t7  B cấp assignment mới cho batch còn thiếu, mã Croc mới
t8  A quay lại, thấy epoch 4 > 3, chuyển DEPUTY, reconcile, không cấp lease
```

Điểm bắt buộc:

- B không cấp lease trước `t6` xong cho cả hai đầu của lease.
- Mã Croc cũ không được dùng lại; mỗi assignment có mã riêng ([Giao thức](../../docs/control-protocol.md#phân-công-và-báo-cáo)).
- Nếu A quay lại trong lúc B đang `CLAIMING` và chưa ai chuyển `ACTIVE`, B **hủy claim** và quay về `MEMBER`; tránh đổi epoch không cần thiết. Nếu A chỉ quay lại sau khi B đã `ACTIVE` epoch 4, A chuyển `DEPUTY` và không cấp lease từ epoch 3.

## 5. Fencing

Mỗi lease và assignment mang bộ định danh epoch:

```json
{
  "assignment_id": "19e49ea6-5790-44d0-a5a6-6a3e95d0f85f",
  "job_id": "d809bf2c-ad5a-4d45-a72d-937ac69b6a4c",
  "batch_id": 2,
  "role": "RX",
  "anchor_epoch": 4,
  "anchor_device_id": "c074d7d2-7181-4e04-b6ef-731decff09a5",
  "lease_expires_at": "2026-11-18T12:00:30Z",
  "lease_remaining_ms": 30000
}
```

Quy tắc kiểm ở phía nhận:

1. `anchor_epoch` phải bằng epoch cao nhất máy đó đã thấy. Thấp hơn → từ chối, trả lỗi `STALE_EPOCH`.
2. `anchor_device_id` phải là thiết bị đã phát claim cho epoch đó. Khác → từ chối, trả `NOT_ANCHOR`.
3. Lease cũ vẫn được phép chạy tới hết `lease_remaining_ms` như thiết kế hiện hành; không gia hạn, không mở phiên mới.
4. ACK từ lease cũ vẫn hợp lệ theo [quy tắc ACK muộn](../../docs/control-protocol.md#thử-lại-và-lỗi-api); anchor mới kiểm hash và chỉ thêm batch chưa có.
5. Không có nhánh "tin anchor": batch chỉ vào inventory sau khi kiểm hash tại máy đích.

## 6. Dựng lại trạng thái job khi bàn giao

```text
new_anchor.start(job):
    manifest = job_invitation.manifest          # bản canonical phát trong offer
    assert sha256(manifest) == job_invitation.manifest_sha256
    for member in reachable_members(job):
        attest = member.consent_attestation     # ký bằng khóa thiết bị (ADR 0004)
        assert attest.manifest_sha256 == job_invitation.manifest_sha256
        assert verify_device_signature(attest)
        inventory[member] = member.reconcile_snapshot.verified_batch_ids
    for batch in manifest.batches:
        if no member has batch: mark WAITING_SOURCE
    schedule_assignments(inventory, slots, paths)
```

- Consent không được tái tạo từ hash hay từ manifest: nó là attestation do chính đích ký, giữ trong `local_jobs` của đích ([schema](../db/node.sql)).
- Nếu một đích không kết nối được, anchor mới vẫn cấp việc cho các đích khác; đích vắng giữ nguyên batch đã xác minh của nó và không bị giao lại khi quay lại (trừ khi reconcile cho thấy mất).
- Nếu không còn máy nào giữ một batch, batch chuyển `WAITING_SOURCE`; không phát receipt sớm, không tuyên bố hoàn tất một phần thay cho đích đang chờ.

## 7. Chống split-brain và hậu quả

| Tình huống | Hành vi | Hậu quả chấp nhận |
| --- | --- | --- |
| Phân vùng đối xứng, hai nửa cùng claim epoch 4 | Mỗi nửa chỉ thấy anchor của mình; cả hai cấp lease cho đích trong nửa đó | Có thể truyền trùng batch; hash vẫn đúng; receipt vẫn một bản cho mỗi đích |
| Mạng liền lại | Bên thấy epoch cao hơn hoặc `rank_key` cao hơn thắng; bên kia hủy lease chưa chạy và chuyển `DEPUTY` | Byte đã truyền trùng được ghi trong telemetry, không xóa dấu |
| Hai claim cùng epoch | Chỉ claim có `rank_key` cao nhất được chấp nhận; claim kia bị từ chối và phát lại sau cooldown | Không có hai anchor `ACTIVE` trong cùng một phân vùng |
| Anchor cũ vẫn cấp lease do chưa thấy epoch mới | Đích từ chối lease có epoch thấp hơn epoch cao nhất đã thấy | Anchor cũ tự cô lập, không gây hại |

Không dùng bầu chọn đa số, không dùng đồng hồ tường, không có thành viên trung lập. Vì vậy tài liệu **không** được mô tả cơ chế này là "đồng thuận phân tán"; đây là bàn giao theo hạng với fencing, chấp nhận trùng lặp có kiểm soát.

## 8. Chọn tuyến và relay

| Bước | Hành vi | Nguồn |
| --- | --- | --- |
| 1 | Thử LAN, IPv6, rồi xuyên NAT qua kênh đã xác thực | [ADR 0003](../governance/adr/0003-direct-transfer-preference.md#thiết-kế-phiên-croc-và-chọn-ipv4ipv6) |
| 2 | Đo hoặc ước lượng goodput theo cặp; xếp hạng ETA | [PLARS](../../plan/ASTRA_PLAN.md#plars-cơ-bản) |
| 3 | Nếu không có đường trực tiếp: đích bị ảnh hưởng thấy đề nghị relay và lý do | [UX](../../docs/ux.md#tiến-độ-và-khả-năng-phục-hồi) |
| 4 | Đích xác nhận `(offer_id, relay_profile)`; lưu vào `relay_consents` | [API](../api/README.md#tệp-mẫu-theo-route) |
| 5 | Anchor cấp lease relay cho đúng profile đã xác nhận; chỉ phần còn thiếu | [ADR 0003](../governance/adr/0003-direct-transfer-preference.md#xác-nhận-khi-chuyển-qua-relay) |
| 6 | DERP chỉ mang khám phá và điều khiển; payload qua DERP bị chặn | [#89](https://github.com/Hkoado/Ratatoss/issues/89) |

Không thêm bước xác nhận nào khác, và **không** bỏ bước 4 khi chưa có ADR sửa ADR 0003.

## 9. Biên tự động hoá và thao tác người dùng

| Thao tác | Ai làm | Ghi chú |
| --- | --- | --- |
| Tạo/đọc danh tính, rà interface, cập nhật điểm kết nối | Hệ thống | Theo ADR 0004; không hỏi người dùng |
| Nhập hoặc chọn mã máy đích | Người dùng | Một lần cho mỗi đích chưa ghép |
| Bấm gửi | Người dùng | Một lần cho mỗi job |
| Xác nhận offer | Đích | Ràng buộc sản phẩm, không tự động |
| Xác nhận relay | Đích, chỉ khi không có đường trực tiếp | Một lần cho `(offer, profile)` |
| Bầu anchor, fence epoch, chọn tuyến, retry, resume | Hệ thống | Không có thao tác người dùng |

## 10. Hợp đồng API đề xuất

Các route dưới đây **chưa có** trong `spec/api/openapi.json`. Chỉ được thêm sau khi ADR 0005 được duyệt và có issue triển khai.

| Route | Ai gọi | Nội dung | Ghi chú |
| --- | --- | --- | --- |
| `POST /v1/anchor/advertise` | Anchor hiện hành | `{job_id, anchor_epoch, anchor_device_id, boot_id, manifest_sha256, lease_until, rank_key, scheduler_ok}` | Trên kênh điều khiển đã xác thực, không phải HTTP công khai |
| `POST /v1/anchor/claim` | Ứng viên | `{job_id, epoch, device_id, boot_id, rank_key, verified_batch_ids, evidence_sha256}` | Trả `ACCEPTED`, `REJECTED_RANK`, `REJECTED_EPOCH`, `JOB_CLOSED` |
| `GET /v1/jobs/{job_id}/anchor` | Mọi thành viên | `{anchor_epoch, anchor_device_id, state, claimed_at}` | Dùng cho UI và cho lần join lại sau đổi mạng |

- Thêm `anchor_epoch` và `anchor_device_id` vào snapshot assignment và response `reconcile`.
- Mã lỗi mới: `STALE_EPOCH`, `NOT_ANCHOR`, `ANCHOR_CLAIM_REJECTED`.
- Giữ nguyên toàn bộ route hiện có; không đổi ngữ nghĩa `relay-consent`, `reconcile`, `ack`, `receipt`.

## 11. Schema đề xuất

| DB | Thay đổi | Ghi chú |
| --- | --- | --- |
| Controller | `jobs.anchor_epoch INTEGER NOT NULL DEFAULT 0` | Tăng đơn điệu, không giảm |
| Controller | `anchor_claims(job_id, epoch, device_id, boot_id, rank_key, claimed_at_ms, evidence_sha256)`, khóa duy nhất `(job_id, epoch)` | Giữ lịch sử claim để đối chiếu sau phân vùng |
| Controller | `jobs.designated_anchor_id TEXT` (nullable) | Lựa chọn của người dùng khi tạo job |
| Node | `local_jobs.anchor_role TEXT CHECK (anchor_role IN ('MEMBER','CLAIMING','ACTIVE','DEPUTY'))` | Trạng thái cục bộ của máy trong job |
| Node | `local_jobs.anchor_epoch_seen INTEGER NOT NULL DEFAULT 0` | Epoch cao nhất đã thấy; dùng để từ chối lease cũ |
| Node | `anchor_claim_intent` | Ghi ý định claim trước khi phát, để phục hồi sau crash |

Phiên bản schema phải tăng và có đường nâng cấp khi mở DB cũ, theo cách đã dùng cho `relay_consents` ([DB README](../db/README.md#controller)). Không sửa trực tiếp DDL trong PR tài liệu này.

## 12. Ma trận lỗi

| Sự kiện | Phát hiện | Hành vi |
| --- | --- | --- |
| Anchor tắt máy | Thiếu advertise quá `OFFLINE_AFTER_S` + 2 kỳ heartbeat | Claim theo hạng, fence epoch |
| Anchor còn sống nhưng không cấp việc | `scheduler_ok=false` hoặc không có assignment mới trong `ANCHOR_STALL_S` (đề xuất 60 giây, **chưa hiệu chỉnh**) khi còn batch thiếu và còn đích online | Deputy claim epoch mới; anchor cũ chuyển `DEPUTY` |
| Anchor mất DB | Mở DB lỗi hoặc sai phiên bản | Không tự tạo DB mới; báo lỗi vận hành, deputy claim |
| Đích chết giữa lease | Heartbeat quá hạn | Lease hết hạn, batch trả về hàng chờ, không giao lại batch đã xác minh của đích khác |
| Relay chết | Lỗi adapter `TRANSPORT_TIMEOUT` | Kết thúc lease, thử lại đường trực tiếp trước, sau đó mới đề nghị relay lại |
| Đổi mạng ở anchor | Điểm kết nối đổi, thành viên mất advertise | Như "anchor tắt máy"; khi anchor quay lại thì làm `DEPUTY` |
| Mọi máy offline | Không có advertise và không có heartbeat | Giữ batch đã xác minh, hiện trạng thái chờ; không phát receipt |
| Lệch đồng hồ giữa máy | `lease_remaining_ms` âm hoặc quá lớn | Chỉ dùng khoảng monotonic cục bộ; bỏ qua mốc thời gian tuyệt đối |
| Firewall Windows chặn inbound | Kết nối điều khiển không mở được | Hiện lỗi và hướng dẫn mở đúng cổng; không tự tắt firewall |

## 13. Khoảng trống so với mã hiện có

- `ratatoss/controller/` đã có `api.py`, `leases.py`, `pairing.py`, `registry.py`, `schedule.py`, `service.py`, `connections.py`, `identity.py`, `idempotency.py`; controller chạy qua `ratatoss controller serve` với DB, TOML, chứng thư TLS.
- Chưa có khái niệm `anchor_epoch`, `anchor_claim`, `anchor_advertise`; chưa có đường tự khởi động controller trong tiến trình Node.
- `ratatoss/controller_client.py` mới gọi controller theo URL cố định; chưa có cơ chế đổi anchor hoặc phát hiện anchor vắng.
- Vì vậy mục 3–7 là **thiết kế mới**, không phải mô tả hành vi hiện tại. Không được trình bày là đã có.

## 14. Câu hỏi cần chủ dự án quyết

1. Có giữ xác nhận relay theo `(offer, profile)` như ADR 0003, hay cho phép pre-consent một lần khi chấp nhận offer? Đề xuất của tệp này là **giữ nguyên**.
2. Anchor chỉ định có nằm trong MVP hay chỉ mặc định máy nguồn? Đề xuất: có, nhưng chỉ chọn từ danh sách đã ghép.
3. Có đưa phần bàn giao anchor vào R1.2 và đổi phạm vi R3.2 (hiện là "controller recovery" thuộc mở rộng) hay giữ ở giai đoạn sau? Không có quyết định này thì không được triển khai.
4. Có cần giới hạn số thành viên cho bảng xếp hạng (ví dụ 32 đích theo cấu hình hiện có) hay mở rộng?

## 15. Trạng thái bằng chứng

Toàn bộ nội dung trong tệp này là **đề xuất chưa chạy**. Không có số đo thời gian bàn giao, byte truyền trùng, hay tỷ lệ claim thành công. Khi triển khai, mọi kết luận phải kèm hiện vật theo [runbook thử nghiệm](../../docs/experiments.md#thu-thập-và-lưu-bằng-chứng), và các ca chưa chạy phải ghi rõ trạng thái thay vì điền số.
