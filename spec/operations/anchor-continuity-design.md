# Thiết kế anchor điều phối và bàn giao

**Đề xuất, chưa chạy.** Thuộc phạm vi [#98](https://github.com/Hkoado/Ratatoss/issues/98), phụ thuộc [ADR 0005](../governance/adr/0005-anchor-continuity.md). Mọi con số là giá trị khởi điểm, không phải số đo.

## 1. Vai trò và dữ liệu

| Vai trò | Quyền | Dữ liệu giữ |
| --- | --- | --- |
| Nguồn | Tạo job, phát offer, cấp batch, phát danh sách thành viên | Manifest, bản nguồn, `local_batches` |
| Đích | Nhận, xác minh, chuyển tiếp nếu được phép | Consent, xác nhận relay, vị trí lưu, `local_batches`, `outbox`, token theo job |
| Anchor | Cấp lease, mã phiên, quyết định lịch | Ảnh chụp tổng hợp theo epoch |
| Deputy | Không cấp lease, sẵn sàng claim | Như vai trò gốc |

Anchor không sở hữu consent, batch hay receipt.

## 2. Trạng thái

```text
MEMBER ──(anchor vắng quá OFFLINE_AFTER_S, hạng cao nhất)──► CLAIMING ──(hết CLAIM_GRACE_S, không claim cao hơn)──► ACTIVE
CLAIMING ──(thấy claim cao hơn hoặc anchor cũ quay lại)──► MEMBER
ACTIVE ──(thấy (epoch, rank_key) cao hơn)──► DEPUTY
DEPUTY ──(hết ANCHOR_COOLDOWN_S và anchor vắng)──► CLAIMING
```

## 3. Xếp hạng

```text
rank(member) = (designated && online, source && online,
                full_verified, verified_count, device_id)
```

Chỉ xét thành viên online, còn quyền theo job, có phiên bản danh sách đã phát chứa chính mình (ADR 0004) và đã reconcile trong epoch hiện hành, gồm nguồn, đích `ACCEPTED` và đích `VERIFIED` đã đồng ý chuyển tiếp khi job còn mở. `full_verified` đúng khi thành viên có toàn bộ batch đã xác minh, bất kể `ACCEPTED` hay `VERIFIED`; thứ tự giống bảng hạng ở ADR 0005 mục 2. Không dùng IP, SSID hay độ trễ.

## 4. Trình tự bàn giao

1. Không nhận advertise quá `OFFLINE_AFTER_S` (20 giây) → chuyển `CLAIMING`. Anchor nối lại sớm hơn, kể cả sau khi đổi mạng, thì giữ nguyên.
2. Ứng viên hạng cao nhất phát claim `epoch + 1` kèm `rank_key` và danh sách batch.
3. Chờ `CLAIM_GRACE_S` (đề xuất 5 giây, chưa hiệu chỉnh); không có claim cao hơn thì `ACTIVE` và phát advertise.
4. Thu `reconcile` của từng thành viên (batch đã xác minh, lease đang chạy kèm `lease_remaining_ms`, consent và xác nhận relay của chính đích), kiểm `manifest_sha256`, dựng inventory.
5. Cấp assignment và mã Croc mới cho batch còn thiếu sau khi đích reconcile theo cặp mới và điều kiện lease ở §5 được đáp ứng.
6. Anchor cũ quay lại trong `PEER_RETURN_TIMEOUT_S` → `DEPUTY`, reconcile theo epoch mới, rồi chỉ nhận hoặc cấp tiếp phần còn thiếu. Không lấy lại vai trò điều phối trong job đang chạy.
7. Anchor cũ quay lại khi chưa ai `ACTIVE` → ứng viên hủy claim, tránh đổi epoch vô ích.
8. Thành viên vắng quá `PEER_RETURN_TIMEOUT_S` → xử lý theo §6.

## 5. Fencing và lease thay thế

- Lease mang `anchor_epoch` và `anchor_device_id`. Thứ tự anchor so theo `(anchor_epoch, rank_key)` của claim đã thắng. Thành viên lưu bền cặp cao nhất đã thấy và nạp lại khi khởi động. Lease từ anchor có cặp thấp hơn → `STALE_EPOCH`, kể cả khi cùng epoch; sai thiết bị → `NOT_ANCHOR`.
- Anchor `ACTIVE` thấy advertise có cặp cao hơn thì xuống `DEPUTY`, ngừng cấp lease và hủy lease chưa chạy. Lease đang chạy của nó được bên thắng coi là lease cũ theo quy tắc lease thay thế dưới đây.
- Thành viên thấy cặp cao hơn thì chặn assignment và `ready` của anchor thấp hơn, dừng lượt cũ, xóa mã Croc chưa dùng và bỏ staging chưa commit, rồi báo đã chặn qua reconcile. Anchor cũ thấy cặp cao hơn thì từ chối `ready` và mọi chuyển trạng thái lease, kể cả khi scheduler bị stall nhưng API còn chạy. Anchor mới chỉ cấp assignment sau khi nhận reconcile của đích theo cặp mới.
- Áp dụng [ADR 0005 mục 5](../governance/adr/0005-anchor-continuity.md#quyết-định) cho từng `(job, đích, batch)`. Ảnh chụp lease cũ chỉ được coi là đầy đủ nếu bao phủ mọi anchor cũ có thể đã cấp lease, được lấy sau khi các anchor đó ngừng cấp lease và xử lý `ready`, và gồm cả lease `OFFERED` lẫn `RUNNING`. Khi ảnh chụp xác nhận không còn lease cũ, hoặc hai đầu của mọi lease cũ đã xác nhận dừng, có thể cấp ngay. Với lease `RUNNING` đã biết và chưa xác nhận dừng, hạn bảo thủ của riêng lease đó là lúc anchor mới nhận báo cáo cộng `lease_remaining_ms`. Báo cáo trống của một hoặc nhiều thành viên không chứng minh ảnh chụp đầy đủ.
- Nếu không có ảnh chụp đầy đủ hoặc còn lease `OFFERED` chưa xác nhận dừng, đếm `PREPARE_LEASE_MS` cộng `lease_ms` lớn nhất trong các profile mà anchor cũ có thể dùng, theo đồng hồ đơn điệu, từ lúc nhận reconcile của đích xác nhận đã lưu bền cặp mới và chặn `ready` cũ. Cận này bao gồm cả `ready` đã gửi ngay trước khi đích chặn, kể cả khi phản hồi bị mất. Nếu chưa biết cận cấu hình, chờ đủ bằng chứng từ ảnh chụp và hai đầu hoặc hạn của lease `RUNNING`.
- Ngoại lệ duy nhất là phân vùng mạng (§8), cần duyệt.
- ACK muộn giữ quy tắc hiện hành ([giao thức](../../docs/control-protocol.md#thử-lại-và-lỗi-api)); batch chỉ vào inventory khi hash khớp.

## 6. Thời hạn chờ máy vắng

```text
offline_elapsed = thời gian đã vắng tính từ mốc đánh dấu OFFLINE
                  thành viên thường: từ mốc anchor đánh dấu OFFLINE
                  anchor cũ: từ lần advertise cuối + OFFLINE_AFTER_S
remaining       = PEER_RETURN_TIMEOUT_S − offline_elapsed   (đề xuất 600 giây)
```

| Khi hết hạn | Hành vi |
| --- | --- |
| Thành viên vắng là đích | Offer của nó sang `CANCELED`, lý do `PEER_TIMEOUT`; đích khác chạy tiếp |
| Một batch còn thiếu và tập ứng viên gửi theo §7 rỗng | Offer còn thiếu batch đó sang `CANCELED`, lý do `SOURCE_TIMEOUT`. Khi tập ứng viên còn thành viên vắng trong hạn hoặc chưa reconcile, giữ `WAITING_SOURCE` theo §7 |
| Mọi offer đã kết thúc | Job đóng, kết quả theo quy tắc hiện hành; batch đã xác minh giữ cho lần gửi lại |
| Thiết bị quay lại sau khi job đóng | Lỗi job đã đóng, UI hiện "đã hết hạn", không cấp lease |

Chuyển mốc qua bàn giao và khởi động lại:

- Anchor phát `offline_elapsed_ms` của từng thành viên vắng trong mỗi advertise. Mọi thành viên giữ bản sao mới nhất kèm mốc nhận theo đồng hồ đơn điệu của mình.
- Anchor mới: `offline_elapsed = giá trị trong advertise gần nhất + thời gian đã trôi từ lúc nhận`. Qua nhiều lần bàn giao, mỗi anchor tiếp tục phát giá trị đã cộng dồn.
- Node lưu bản sao vào DB. Sau khởi động lại không cộng khoảng giờ hệ thống đã trôi, vì đồng hồ có thể nhảy và không xác minh được. Ưu tiên bản sao còn đếm liên tục của thành viên online trong advertise kế tiếp; không có thì dùng giá trị đã lưu, không cộng khoảng máy tắt.
- Thiếu mọi bằng chứng: đặt `offline_elapsed = 0` khi anchor mới lần đầu xác nhận thành viên ở trạng thái `OFFLINE`. Hạn có thể dài hơn chính sách. Ghi lý do vào log và telemetry.

Quay lại trước hạn thì xóa mốc offline và giao tiếp phần thiếu. Khi mọi máy cùng offline, job dừng và người dùng có thể hủy. Khôi phục hạn theo quy tắc trên khi có anchor `ACTIVE`.

## 7. Dựng lại trạng thái job

```text
manifest  = job_invitation.manifest
inventory = { member: member.reconcile.verified_batch_ids }
consent   = member.reconcile.consent          (chỉ từ chính đích, qua kênh xác thực của ADR 0004)
relay_ok  = member.reconcile.relay_confirmations khớp (offer, profile) hiện hành
leases    = member.reconcile.running_leases   (kèm lease_remaining_ms)
```

Không dùng attestation có chữ ký. Thiếu xác nhận relay hoặc profile đã đổi thì không cấp lease relay cho đích đó tới khi chính đích xác nhận lại.

Hủy job qua bàn giao theo [ADR 0005 mục 6](../governance/adr/0005-anchor-continuity.md#quyết-định): reconcile và advertise mang trạng thái job cùng bằng chứng hủy (bí mật hủy, kiểm bằng `SHA-256(bí mật) = cancel_commitment` trong danh sách thành viên); chỉ báo cáo có bằng chứng hợp lệ mới được áp dụng; anchor chỉ trả hủy thành công sau khi mọi thành viên online đã lưu bền `CANCELED`; thành viên đã lưu từ chối assignment, `ready` và mã Croc của job; anchor kế tiếp thấy báo cáo `CANCELED` có bằng chứng hợp lệ thì áp dụng ngay. Nguồn chưa nhận thành công thì gửi lại lệnh hủy cho anchor kế tiếp.

Để xét `SOURCE_TIMEOUT` cho từng batch, lấy nguồn và các đích khác đã tham gia trong danh sách thành viên mà anchor biết, còn quyền theo job:

```text
có_thể_gửi(m) = m là nguồn
             hoặc m chưa reconcile theo cặp hiện hành            (chưa biết allow_forward, coi là có thể)
             hoặc m.reconcile.allow_forward = true
ứng_viên(b)   = { m | có_thể_gửi(m), chưa rời job, chưa hết hạn chờ riêng,
                      và (m chưa reconcile hoặc b ∈ m.reconcile.verified_batch_ids) }
sẵn_sàng(b)   = { m ∈ ứng_viên(b) | m online, m đã reconcile theo cặp hiện hành, b ∈ m.reconcile.verified_batch_ids }
sẵn_sàng(b) khác rỗng                     → cấp lease
ứng_viên(b) khác rỗng, sẵn_sàng(b) rỗng   → WAITING_SOURCE   (mọi ứng viên còn lại đang vắng trong hạn hoặc chưa reconcile)
ứng_viên(b) rỗng                          → SOURCE_TIMEOUT
```

Ứng viên đã reconcile rồi bị đánh dấu `OFFLINE` trong cùng epoch:

| Dữ liệu reconcile | Khi đánh dấu `OFFLINE` |
| --- | --- |
| `verified_batch_ids`, `allow_forward` | Giữ làm giá trị cuối cùng để xét `ứng_viên(b)`; batch đã lưu bền không mất và chỉ chính đích rút được đồng ý chuyển tiếp |
| `running_leases` | Hết hiệu lực; lease của nó xử lý như lease cũ ở §5 |
| Trạng thái sẵn sàng nhận lease | Hết hiệu lực; chỉ có lại sau khi nó reconcile lại theo cặp hiện hành |

Nó vẫn thuộc `ứng_viên(b)` tới hết hạn chờ riêng tính từ mốc `OFFLINE` theo §6. Quay lại trước hạn: reconcile lại; còn batch và `allow_forward=true` thì nhận lease cho phần thiếu, báo không còn batch hoặc `allow_forward=false` thì bị loại ngay. Hết hạn thì bị loại; tập ứng viên rỗng thì `SOURCE_TIMEOUT`. Bàn giao trong lúc nó vắng thì với anchor mới nó là thành viên chưa reconcile theo cặp hiện hành.

Phân biệt thành viên chưa reconcile với thành viên đã reconcile đầy đủ theo cặp anchor hiện hành và báo không có batch hoặc `allow_forward=false`; hai loại sau bị loại ngay, không chờ hết hạn của chúng. Ảnh chụp từ anchor trước có thể giúp nhận diện nguồn nhưng không chứng minh batch vắng mặt, vì Node có thể đã lưu bền batch trước bàn giao mà ACK chưa tới. Thành viên chưa reconcile vẫn là ứng viên trong hạn chờ riêng theo §6. Chỉ dùng inventory đã xác nhận qua reconcile hoặc ACK hợp lệ và kiểm quyền chuyển tiếp trước khi cấp lease. Khi một ứng viên quay lại trong hạn, reconcile rồi giao phần còn thiếu nếu có batch hợp lệ.

## 8. Split-brain

| Tình huống | Hành vi | Hậu quả chấp nhận |
| --- | --- | --- |
| Phân vùng, hai anchor khác epoch | Mỗi nửa cấp lease cho đích của mình; đây là ngoại lệ của bất biến lease, cần duyệt | Truyền trùng; hash và receipt vẫn đúng |
| Mạng liền lại | Bên thắng theo `(epoch, rank_key)`, kể cả khi cùng epoch; bên thua xuống `DEPUTY`, hủy lease chưa chạy, lease đang chạy xử lý như lease cũ (§5) | Byte trùng ghi vào telemetry |
| Hai claim cùng epoch | Claim có `rank_key` cao nhất thắng | Không có hai anchor `ACTIVE` trong một phân vùng |

## 9. Tuyến và relay

Theo [ADR 0003](../governance/adr/0003-direct-transfer-preference.md#thiết-kế-phiên-croc-và-chọn-ipv4ipv6): anchor xếp hạng cặp truyền, ưu tiên cặp có đường trực tiếp hợp lệ và mở luồng ngay khi có. Chọn địa chỉ UDP (LAN, IPv4, IPv6) trong cùng phiên do Magicsock quyết; anchor không đặt thứ tự theo họ địa chỉ. Không có đường trực tiếp thì chỉ đích bị ảnh hưởng thấy đề nghị relay và xác nhận `(offer, profile)`. DERP chỉ mang khám phá và điều khiển; payload qua DERP bị chặn theo [#89](https://github.com/Hkoado/Ratatoss/issues/89).

## 10. Hợp đồng đề xuất

- API: `POST /v1/anchor/advertise` (mang `offline_elapsed_ms` của thành viên vắng), `POST /v1/anchor/claim`, `GET /v1/jobs/{job_id}/anchor`. Assignment và reconcile mang cặp `(anchor_epoch, rank_key)` và định danh anchor. Reconcile xác nhận đã lưu bền cặp mới và chặn lượt cũ, mang `running_leases` kèm `lease_remaining_ms`, consent và `relay_confirmations`. Mã lỗi `STALE_EPOCH`, `NOT_ANCHOR`. Lý do kết thúc offer `PEER_TIMEOUT`, `SOURCE_TIMEOUT`.
- Controller DB: `jobs.anchor_epoch`, `jobs.designated_anchor_id`, `anchor_claims(job_id, epoch, device_id, boot_id, rank_key, claimed_at_ms, evidence_sha256)`, bản sao `offline_elapsed_ms` theo thành viên, mốc `offline_since_ms` theo thành viên của job.
- Node DB: `local_jobs.anchor_role`, cặp `(anchor_epoch, rank_key)` cao nhất đã thấy và định danh anchor, `anchor_claim_intent`.
- Cấu hình: `RATATOSS_CLAIM_GRACE_S`, `RATATOSS_ANCHOR_COOLDOWN_S`, `RATATOSS_ANCHOR_STALL_S`, `RATATOSS_PEER_RETURN_TIMEOUT_S`.
- Tăng phiên bản schema và có đường nâng cấp, theo cách đã làm với `relay_consents` ([DB README](../db/README.md#controller)).

Chưa sửa `openapi.json`, `controller.sql` hay `node.sql` trong PR này.

## 11. Ma trận lỗi

| Sự kiện | Hành vi |
| --- | --- |
| Anchor tắt máy | Claim theo hạng, fence epoch, lease thay thế theo §5 |
| Anchor sống nhưng không cấp việc | `scheduler_ok=false` hoặc quá `ANCHOR_STALL_S` (đề xuất 60 giây, chưa hiệu chỉnh) → deputy claim |
| Anchor mất DB | Không tự tạo DB mới; báo lỗi, deputy claim |
| Đích chết giữa lease | Lease hết hạn, trả batch về hàng chờ; quá `PEER_RETURN_TIMEOUT_S` thì theo §6 |
| Relay chết | Kết thúc lease, thử trực tiếp trước, sau đó mới đề nghị lại |
| Đổi mạng ở anchor | Nối lại trước `OFFLINE_AFTER_S`: giữ anchor và lease. Lâu hơn: như anchor tắt máy; khi trở lại làm `DEPUTY` |
| Mọi máy offline | Giữ batch đã xác minh, hiện trạng thái chờ, cho phép hủy |
| Firewall Windows chặn | Hiện lỗi và hướng dẫn mở cổng; không tự tắt firewall |

## 12. Khoảng trống so với mã hiện có

`ratatoss/controller/` đã có API, lease, pairing, registry, schedule và service; controller chạy qua `ratatoss controller serve` với DB, TOML và TLS. Hạn lease hiện có: `PREPARE_LEASE_MS` 30 giây cho lần giao chờ chuẩn bị và `lease_ms` theo profile khi chạy. Chưa có `anchor_epoch`, claim, advertise, thời hạn chờ máy vắng hay đường tự chạy controller trong Node. Mục 2–9 là thiết kế mới, không phải hành vi hiện tại.

## 13. Cần chủ dự án quyết

1. Giữ xác nhận relay theo `(offer, profile)` như ADR 0003. Đề xuất: giữ nguyên; anchor mới không mang xác nhận sang nếu đích không gửi lại.
2. Anchor chỉ định có trong MVP không? Đề xuất: có, chỉ chọn trong các đích của job; có hiệu lực khi đích đó đã chấp nhận và có trong danh sách thành viên đã phát, trước đó nguồn điều phối.
3. Anchor cũ quay lại có lấy lại vai trò trong job đang chạy không? Đề xuất: không; job mới vẫn mặc định ở máy nguồn.
4. Giá trị mặc định của `PEER_RETURN_TIMEOUT_S`. Đề xuất: 600 giây, hiệu chỉnh theo lab.
5. Đưa bàn giao anchor vào R1.2 và đổi phạm vi R3.2, hay để giai đoạn sau?

## 14. Trạng thái bằng chứng

Toàn bộ là **đề xuất chưa chạy**. Chưa có số đo thời gian bàn giao, byte truyền trùng hay tỷ lệ claim thành công. Khi triển khai phải ghi hiện vật theo [runbook](../../docs/experiments.md#thu-thập-và-lưu-bằng-chứng).
