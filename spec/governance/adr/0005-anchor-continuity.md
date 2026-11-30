# ADR 0005 · Anchor điều phối và dự phòng trong mạng P2P

**Trạng thái** Đề xuất ngày 30/11/2026, chờ chủ dự án duyệt. Chưa chạy lab. Thuộc [#98](https://github.com/Hkoado/Ratatoss/issues/98).

**Phạm vi** Vai trò controller khi không có server: một anchor mỗi job, anchor dự phòng theo hạng, epoch fencing, dựng lại trạng thái job từ participant, chọn tuyến trực tiếp trước. Đường dữ liệu giữ theo [ADR 0003](0003-direct-transfer-preference.md); danh tính và kênh điều khiển theo ADR 0004 ([#99](https://github.com/Hkoado/Ratatoss/pull/99)).

## Bối cảnh

- Controller hiện là tiến trình riêng (`ratatoss controller serve`), Node đọc URL và CA trong TOML ([cấu hình](../../operations/tech-stack.md#cấu-hình-đang-dùng)). Không có server riêng thì controller phải nằm trên một máy tham gia.
- `pairs`, `offers`, `inventory`, `assignments`, `receipts` nằm trong DB controller ([schema](../../db/controller.sql)). Controller chết thì không ai cấp lease.
- [ADR 0001](0001-single-release.md#mở-rộng-riêng) xếp "khôi phục controller" vào phần mở rộng; đề xuất này đưa một bản giới hạn vào MVP nên cần duyệt phạm vi.
- [ADR 0003](0003-direct-transfer-preference.md#xác-nhận-khi-chuyển-qua-relay) yêu cầu trực tiếp trước và xác nhận của đích trước khi payload qua relay. Giữ nguyên.

## Quyết định

1. **Một anchor mỗi job**, chạy trong tiến trình Node, dùng listener điều khiển riêng trên kênh đã xác thực. Mặc định là máy nguồn; cho phép chỉ định một máy đã ghép. Anchor chỉ cấp lease và mã phiên, không sở hữu dữ liệu nghiệp vụ.
2. **Anchor dự phòng theo hạng**, tính lại mỗi lần cần bàn giao:

| Hạng | Điều kiện |
| --- | --- |
| 1 | Anchor được chỉ định, còn online |
| 2 | Máy nguồn còn online |
| 3 | Đích `ACCEPTED` có toàn bộ batch đã xác minh |
| 4 | Đích `ACCEPTED`, nhiều batch đã xác minh hơn |
| 5 | Thành viên còn lại của job |

Hòa hạng phá bằng `device_id` tăng dần. Không dùng IP, SSID, subnet hay độ trễ đo được.

3. **Tiếp quản tự động**: anchor vắng khi quá `OFFLINE_AFTER_S` (20 giây) và thiếu hai kỳ heartbeat. Ứng viên hạng cao nhất phát claim `epoch + 1`, chờ `CLAIM_GRACE_S` (đề xuất 5 giây, **chưa hiệu chỉnh**), hết grace mà không có claim cao hơn thì thành `ACTIVE`. Không cần đa số.
4. **Fencing**: lease mang `(job_id, anchor_epoch, anchor_device_id)`; epoch thấp hơn bị từ chối. ACK muộn và receipt giữ quy tắc hiện hành; hash batch và SHA-256 toàn tệp là chân lý.
5. **Trạng thái thuộc participant**: consent, batch đã xác minh và receipt nằm ở Node từng máy. Anchor mới dựng lại inventory từ manifest trong offer, `reconcile` của từng máy và attestation consent đã ký (ADR 0004), không cần DB dùng chung.
6. **Chọn tuyến**: LAN → IPv6 → xuyên NAT; relay chỉ sau xác nhận `(offer, profile)` của đích; DERP chỉ dò đường và điều khiển. Không tự bật relay cho payload.
7. **Biên tự động**: người dùng nhập hoặc chọn mã máy rồi bấm gửi; đích xác nhận offer; còn lại hệ thống làm, gồm chọn anchor, bàn giao, chọn tuyến, retry và resume.
8. **Giới hạn**: phân vùng mạng có thể gây truyền trùng và tốn băng thông, nhưng không sai hash và không nhân đôi receipt. Khi mọi máy offline thì job dừng và giữ batch đã xác minh. Không mô tả hệ thống là luôn sẵn sàng.

## Hệ quả cần duyệt

| Nơi | Thay đổi đề xuất |
| --- | --- |
| API | `POST /v1/anchor/advertise`, `POST /v1/anchor/claim`, `GET /v1/jobs/{job_id}/anchor`; thêm `anchor_epoch` vào assignment và reconcile |
| DB | `jobs.anchor_epoch`, `jobs.designated_anchor_id`, bảng `anchor_claims`; Node thêm `anchor_role`, `anchor_epoch_seen` |
| `docs/`, `plan/` | architecture, control-protocol, ux, experiments, BACKLOG; cần duyệt và cập nhật manifest gốc |

PR này chỉ thêm tệp trong `spec/`, không sửa `docs/`, `plan/` hay hợp đồng API/schema.

## Bằng chứng cần có (chưa chạy)

| Ca | Cần ghi |
| --- | --- |
| Anchor chết khi đã có đích đủ batch | epoch cũ/mới, thiết bị claim, batch giao lại, hash cuối |
| Anchor chết khi chưa ai đủ batch | phần còn thiếu, không lặp batch, hash cuối |
| Phân vùng | hai epoch, byte trùng, receipt mỗi đích, hash cuối |
| Nguồn trở lại | nhận epoch cao hơn, không cấp lease cũ |
| Relay | lý do, profile, xác nhận, byte relay, payload qua DERP bằng 0 |
| Đổi mạng rồi mở lại | danh tính và cặp giữ nguyên, phần tải lại, hash cuối |

## Chưa biết

Chưa có số đo thời gian bàn giao, byte truyền trùng hay giá trị grace/cooldown từ dữ liệu. Chưa có mã cho advertise/claim/epoch. Chưa kiểm Windows firewall và CGNAT. ADR 0004 chưa merge; nếu bị từ chối, mục 5 và 6 phải sửa theo phương án dự phòng.
