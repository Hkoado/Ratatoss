# Thiết kế anchor điều phối và bàn giao

**Đề xuất, chưa chạy.** Thuộc phạm vi [#98](https://github.com/Hkoado/Ratatoss/issues/98), phụ thuộc [ADR 0005](../governance/adr/0005-anchor-continuity.md). Mọi con số là giá trị khởi điểm, không phải số đo.

## 1. Vai trò và dữ liệu

| Vai trò | Quyền | Dữ liệu giữ |
| --- | --- | --- |
| Nguồn | Tạo job, phát offer, cấp batch | Manifest, bản nguồn, `local_batches` |
| Đích | Nhận, xác minh, chuyển tiếp nếu được phép | Consent, vị trí lưu, `local_batches`, `outbox` |
| Anchor | Cấp lease, mã phiên, quyết định lịch | Ảnh chụp tổng hợp theo epoch |
| Deputy | Không cấp lease, sẵn sàng claim | Như vai trò gốc |

Anchor không sở hữu consent, batch hay receipt.

## 2. Trạng thái

```text
MEMBER ──► CLAIMING ──► ACTIVE
ACTIVE ──(thấy epoch cao hơn)──► DEPUTY
DEPUTY ──(hết cooldown, anchor vắng)──► CLAIMING
```

## 3. Xếp hạng

```text
rank(member) = (designated && online, source && online,
                full_verified, verified_count, device_id)
```

Chỉ xét thành viên online và đã reconcile trong epoch hiện hành. Không dùng IP, SSID hay độ trễ.

## 4. Trình tự bàn giao

1. Thiếu advertise quá 20 giây và hai kỳ heartbeat → chuyển `CLAIMING`.
2. Ứng viên hạng cao nhất phát claim `epoch + 1` kèm `rank_key` và danh sách batch.
3. Chờ `CLAIM_GRACE_S` (đề xuất 5 giây, chưa hiệu chỉnh); không có claim cao hơn thì `ACTIVE` và phát advertise.
4. Thu `reconcile` và attestation consent, kiểm `manifest_sha256`, dựng inventory.
5. Cấp assignment và mã Croc mới cho batch còn thiếu.
6. Anchor cũ quay lại → `DEPUTY`, reconcile, không cấp lease.
7. Anchor cũ quay lại khi chưa ai `ACTIVE` → ứng viên hủy claim, tránh đổi epoch vô ích.

## 5. Fencing

- Lease mang `anchor_epoch` và `anchor_device_id`; lệch epoch → `STALE_EPOCH`, sai thiết bị → `NOT_ANCHOR`.
- Lease cũ chạy tới hết `lease_remaining_ms`; không gia hạn, không mở phiên mới.
- ACK muộn giữ quy tắc hiện hành ([giao thức](../../docs/control-protocol.md#thử-lại-và-lỗi-api)); batch chỉ vào inventory khi hash khớp.

## 6. Dựng lại trạng thái job

```text
manifest  = job_invitation.manifest
inventory = { member: member.reconcile.verified_batch_ids }
consent   = member.attestation (ký bằng khóa thiết bị, ADR 0004)
```

Batch không máy nào giữ → `WAITING_SOURCE`, không phát receipt sớm.

## 7. Split-brain

| Tình huống | Hành vi | Hậu quả chấp nhận |
| --- | --- | --- |
| Phân vùng, hai anchor cùng epoch | Mỗi nửa cấp lease cho đích của mình | Truyền trùng; hash và receipt vẫn đúng |
| Mạng liền lại | Bên thắng theo epoch rồi `rank_key`; bên kia hủy lease chưa chạy | Byte trùng ghi vào telemetry |
| Hai claim cùng epoch | Claim có `rank_key` cao nhất thắng | Không có hai anchor `ACTIVE` trong một phân vùng |

## 8. Tuyến và relay

LAN → IPv6 → xuyên NAT. Không có đường trực tiếp thì chỉ đích bị ảnh hưởng thấy đề nghị relay và xác nhận `(offer, profile)`. DERP chỉ mang khám phá và điều khiển; payload qua DERP bị chặn theo [#89](https://github.com/Hkoado/Ratatoss/issues/89).

## 9. Hợp đồng đề xuất

- API: `POST /v1/anchor/advertise`, `POST /v1/anchor/claim`, `GET /v1/jobs/{job_id}/anchor`; thêm `anchor_epoch` vào assignment và reconcile; mã lỗi `STALE_EPOCH`, `NOT_ANCHOR`.
- Controller DB: `jobs.anchor_epoch`, `jobs.designated_anchor_id`, `anchor_claims(job_id, epoch, device_id, boot_id, rank_key, claimed_at_ms, evidence_sha256)`.
- Node DB: `local_jobs.anchor_role`, `anchor_epoch_seen`, `anchor_claim_intent`.
- Tăng phiên bản schema và có đường nâng cấp, theo cách đã làm với `relay_consents` ([DB README](../db/README.md#controller)).

Chưa sửa `openapi.json`, `controller.sql` hay `node.sql` trong PR này.

## 10. Ma trận lỗi

| Sự kiện | Hành vi |
| --- | --- |
| Anchor tắt máy | Claim theo hạng, fence epoch |
| Anchor sống nhưng không cấp việc | `scheduler_ok=false` hoặc quá `ANCHOR_STALL_S` (đề xuất 60 giây, chưa hiệu chỉnh) → deputy claim |
| Anchor mất DB | Không tự tạo DB mới; báo lỗi, deputy claim |
| Đích chết giữa lease | Lease hết hạn, trả batch về hàng chờ |
| Relay chết | Kết thúc lease, thử trực tiếp trước, sau đó mới đề nghị lại |
| Đổi mạng ở anchor | Như anchor tắt máy; khi trở lại làm `DEPUTY` |
| Mọi máy offline | Giữ batch đã xác minh, hiện trạng thái chờ |
| Firewall Windows chặn | Hiện lỗi và hướng dẫn mở cổng; không tự tắt firewall |

## 11. Khoảng trống so với mã hiện có

`ratatoss/controller/` đã có API, lease, pairing, registry, schedule và service; controller chạy qua `ratatoss controller serve` với DB, TOML và TLS. Chưa có `anchor_epoch`, claim, advertise hay đường tự chạy controller trong Node. Mục 3–8 là thiết kế mới, không phải hành vi hiện tại.

## 12. Cần chủ dự án quyết

1. Giữ xác nhận relay theo `(offer, profile)` như ADR 0003, hay cho pre-consent khi chấp nhận offer? Đề xuất: giữ nguyên.
2. Anchor chỉ định có trong MVP không? Đề xuất: có, chỉ chọn từ danh sách đã ghép.
3. Đưa bàn giao anchor vào R1.2 và đổi phạm vi R3.2, hay để giai đoạn sau?

## 13. Trạng thái bằng chứng

Toàn bộ là **đề xuất chưa chạy**. Chưa có số đo thời gian bàn giao, byte truyền trùng hay tỷ lệ claim thành công. Khi triển khai phải ghi hiện vật theo [runbook](../../docs/experiments.md#thu-thập-và-lưu-bằng-chứng).
