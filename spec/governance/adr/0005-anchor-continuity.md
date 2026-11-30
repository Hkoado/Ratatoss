# ADR 0005 · Anchor điều phối và dự phòng trong mạng P2P

**Trạng thái** Đề xuất ngày 30/11/2026, **chờ chủ dự án phê duyệt** qua review PR. Chưa có hiệu lực và **chưa chạy lab**. Phạm vi áp dụng cho [#98](https://github.com/Hkoado/Ratatoss/issues/98) sau khi được duyệt.

**Phạm vi** Vị trí và vòng đời vai trò controller khi không có server; anchor dự phòng theo hạng; sở hữu trạng thái job giữa các peer; chọn tuyến tự động ưu tiên trực tiếp rồi mới relay; biên tự động hoá cho người dùng. Đường dữ liệu tệp giữ nguyên theo [ADR 0003](0003-direct-transfer-preference.md). Danh tính, khám phá và kênh điều khiển giữ theo ADR 0004 đang đề xuất ở [#99](https://github.com/Hkoado/Ratatoss/pull/99); ADR này chỉ bổ sung phần dự phòng và bàn giao, không thay hai quyết định đó.

## Bối cảnh

- [Brief §6.2](../../../docs/source/Ratatoss_Project_Brief_v1.3.md#62-kênh-điều-khiển-và-đường-truyền-dữ-liệu) cho phép controller chạy trên bất kỳ node nào trong LAN demo, hoặc dùng controller chung có địa chỉ HTTPS khi qua Internet. Không có server riêng nghĩa là chỉ còn phương án controller nằm trên một máy tham gia.
- Trên `main`, controller là tiến trình riêng: `ratatoss controller serve --db <db> --config <toml> --pair-key-file <pem> --ssl-certfile <crt> --ssl-keyfile <key>`. Node đọc URL và CA trong TOML rồi ghi danh bằng mã cấp ngoài băng ([`ratatoss/__main__.py`](../../../ratatoss/__main__.py), [cấu hình](../../operations/tech-stack.md#cấu-hình-đang-dùng)). Người dùng phải tự chạy thêm tiến trình, cấp chứng thư và mở cổng, trái mục tiêu của [#98](https://github.com/Hkoado/Ratatoss/issues/98).
- Controller giữ `devices`, `pairs`, `jobs`, `offers`, `inventory`, `assignments`, `receipts` và `relay_consents` ([`spec/db/controller.sql`](../../db/controller.sql), [bất biến](../../db/README.md#controller)). Khi controller dừng, không ai cấp lease hay mã phiên: job đứng tại chỗ, và không máy nào thay thế được vì trạng thái điều phối chỉ nằm ở máy đã chết.
- [ADR 0001](0001-single-release.md#mở-rộng-riêng) xếp "khôi phục controller" vào phần mở rộng. Đề xuất này đưa **một bản giới hạn** (anchor dự phòng trong cùng job) vào phạm vi MVP vì không có server. Đây là thay đổi phạm vi cần chủ dự án duyệt, không phải suy ra từ tài liệu hiện có.
- [ADR 0003](0003-direct-transfer-preference.md#xác-nhận-khi-chuyển-qua-relay) chốt: ưu tiên đường trực tiếp, chỉ gửi dữ liệu tệp qua relay sau xác nhận của chính đích. Hợp đồng hiện có `POST /v1/offers/{offer_id}/relay-consent`, bảng `relay_consents` và hộp thoại xác nhận ở UI ([API](../../api/README.md#tệp-mẫu-theo-route), [UX](../../../docs/ux.md#tiến-độ-và-khả-năng-phục-hồi)). ADR này **giữ nguyên** quy tắc đó.
- Mục tiêu sản phẩm: hai máy tắt đi, đổi mạng, mở lại vẫn tìm được nhau; một máy chết thì máy khác tiếp tục cấp việc; đích đã nhận đủ dữ liệu có thể trở thành anchor dự phòng; người dùng chỉ nhập mã máy và bấm gửi.

## Quyết định

### 1. Một anchor cho mỗi job, chạy trong tiến trình Node

- "Anchor" là vai trò controller của một job. Mỗi job có **đúng một anchor tại một thời điểm**, giữ bất biến "job có đúng một controller" ([Kiến trúc](../../../docs/architecture.md)).
- Anchor mặc định là **máy nguồn**, theo ADR 0004. UI cho phép chỉ định một thiết bị đã ghép làm anchor khi tạo job; chỉ định này được ghi trong job và đi kèm lời mời.
- Anchor chạy trong cùng tiến trình Node, dùng listener điều khiển riêng trên kênh đã xác thực của ADR 0004 và vùng DB controller riêng, không mở thêm API local ra LAN ([Biên mạng](../../../docs/architecture.md#biên-mạng-và-quyền)).
- Anchor chỉ cấp lease, mã phiên và quyết định lịch. Nó **không** phải nguồn dữ liệu duy nhất và không giữ bản sao bắt buộc của tệp.

### 2. Anchor dự phòng theo hạng xác định trước

Thứ hạng được tính lại tại mỗi lần cần bàn giao, chỉ trên các thành viên còn sống của job:

| Hạng | Điều kiện | Lý do |
| --- | --- | --- |
| 1 | Anchor được người dùng chỉ định, còn online, còn quyền trong job | Người dùng chủ động chọn máy ổn định |
| 2 | Máy nguồn còn online | Giữ bản nguồn bất biến và manifest gốc |
| 3 | Đích đã `ACCEPTED`, có **toàn bộ** batch đã xác minh | Vừa điều phối được, vừa làm nguồn cho phần còn thiếu |
| 4 | Đích đã `ACCEPTED`, số batch đã xác minh giảm dần | Giữ job tiến triển thay vì đứng chờ |
| 5 | Các thành viên còn lại của job | Chỉ khi không còn ứng viên trên |

- Điều kiện tối thiểu để ứng cử: là thành viên job, đã reconcile trong epoch hiện hành, và có ít nhất một batch đã xác minh **hoặc** là nguồn.
- Hòa hạng được phá bằng `device_id` tăng dần. Không dùng IP, SSID, subnet hay độ trễ đo được làm khóa xếp hạng vì không ổn định và giả mạo được ([UI spec](../../ui-kit/docs/UI_SPEC.md)).
- Thứ hạng là **dữ liệu của job**, được phát trong lời mời và trong heartbeat của anchor, nên mọi máy tính ra cùng một kết quả mà không cần hỏi lại ai.

### 3. Điều kiện tiếp quản và thủ tục claim

- Anchor phát `anchor_advertise` mỗi 5 giây: `job_id`, `anchor_epoch`, `anchor_device_id`, `boot_id`, `manifest_sha256`, `lease_until`, thứ hạng hiện hành ([nhịp heartbeat hiện có](../../operations/tech-stack.md#hợp-đồng-cấu-hình-mvp-đề-xuất)).
- Một thành viên coi anchor là vắng khi quá `RATATOSS_OFFLINE_AFTER_S` (20 giây) **và** thiếu hai kỳ heartbeat liên tiếp. Không dùng đồng hồ tường để so sánh giữa các máy; chỉ dùng khoảng monotonic cục bộ cộng epoch.
- Ứng viên hạng cao nhất trong số thành viên còn kết nối được tự phát `anchor_claim` cho `epoch + 1`, kèm `boot_id`, danh sách batch đã xác minh và `rank_key`.
- Ứng viên chờ `RATATOSS_ANCHOR_CLAIM_GRACE_S` (giá trị khởi điểm đề xuất 5 giây, **chưa hiệu chỉnh**) để nhận claim hạng cao hơn. Hết thời gian chờ mà không có claim cao hơn, ứng viên chuyển `ACTIVE` ở epoch mới và phát advertise.
- Thành viên chỉ chấp nhận claim có `epoch` cao hơn epoch đang biết, và trong các claim cùng epoch thì chấp nhận claim có `rank_key` cao nhất. Claim thấp hơn hoặc cũ bị từ chối, không tạo lease.
- Không cần đa số: với job hai máy, máy còn lại tự claim là hợp lệ. Đây là hệ quả trực tiếp của việc không có server và không có thành viên trung lập.

### 4. Fencing bằng epoch

- Mọi lease, assignment và mã phiên mang `(job_id, anchor_epoch, anchor_device_id)`.
- Thành viên từ chối lease có epoch thấp hơn epoch cao nhất đã thấy, và từ chối lease do thiết bị không phải anchor của epoch đó.
- `connection_epoch` và `reconciled_epoch` hiện có vẫn giữ nguyên vai trò sống/chết và đối chiếu ([bất biến](../../db/README.md#controller)). `anchor_epoch` là trục riêng, phạm vi theo job.
- ACK và receipt không phụ thuộc epoch: ACK muộn hợp lệ vẫn có thể bổ sung inventory theo quy tắc hiện hành, receipt là duy nhất theo `(job_id, target_device_id)` ([Job và consent](../../../docs/control-protocol.md#job-và-consent)).
- Hash batch và SHA-256 toàn tệp là chân lý cuối cùng. Không có nhánh nào cho phép "tin anchor" thay cho kiểm hash.

### 5. Trạng thái thuộc về từng participant, anchor chỉ tổng hợp

Đây là điều kiện để bàn giao khả thi khi không có DB dùng chung:

| Dữ liệu | Nơi giữ bền | Vai trò của anchor |
| --- | --- | --- |
| Manifest canonical + `manifest_sha256` | Node nguồn; mỗi đích đã nhận offer cũng có bản sao từ offer | Kiểm và phát lại, không sở hữu duy nhất |
| Consent, `allow_forward`, vị trí lưu | Node của đích (`local_jobs`, `delivery`) ([schema](../../db/node.sql)) | Nhận attestation đã ký, không tự đặt lại |
| Batch đã xác minh | Node của từng máy (`local_batches`) | Tổng hợp qua `reconcile` |
| Receipt | Node của đích (`outbox`) cho tới khi controller xác nhận | Ghi nhận, giữ tính duy nhất |
| Lease, assignment, lịch | Anchor hiện hành | Sở hữu tạm thời, mất khi epoch đổi |

- Anchor mới **không** kế thừa DB của anchor cũ. Nó dựng lại ảnh chụp job từ: manifest trong offer, `reconcile` của từng thành viên, attestation consent đã ký, và hạng anchor phát trong lời mời.
- Anchor mới chỉ được cấp lease sau khi cả hai đầu của lease đó đã reconcile trong epoch mới, giữ nguyên bất biến hiện hành ([Phân công và báo cáo](../../../docs/control-protocol.md#phân-công-và-báo-cáo)).
- `pairs` không cần chuyển sang anchor mới nếu ADR 0004 được duyệt: ghép cặp là bằng chứng hai phía giữ, anchor chỉ kiểm. Nếu ADR 0004 không được duyệt, phương án dự phòng là mã ghi danh theo job phát trong lời mời; phương án này cần một ADR riêng, không được tự áp dụng.

### 6. Trình tự bàn giao

1. Thành viên phát hiện anchor vắng theo mục 3 và chuyển sang `CLAIMING`.
2. Ứng viên thắng phát `anchor_claim` epoch mới, thu attestation consent và ảnh chụp batch của các thành viên đang kết nối được.
3. Anchor mới kiểm `manifest_sha256` khớp lời mời, kiểm chữ ký thiết bị của attestation, rồi dựng lại inventory.
4. Anchor mới đóng mọi lease cũ bằng cách không gia hạn; lease cũ tự hết hạn theo `lease_remaining_ms` đã cấp ([Lease](../../../docs/control-protocol.md#phân-công-và-báo-cáo)).
5. Anchor mới cấp assignment mới, mã Croc mới cho từng batch còn thiếu; không cấp lại batch đã nằm trong inventory của đích.
6. Khi anchor cũ trở lại, nó thấy epoch cao hơn, chuyển `DEPUTY`, reconcile rồi chờ. Nó chỉ claim lại khi anchor hiện hành vắng theo đúng mục 3.

### 7. Chọn tuyến: trực tiếp trước, relay sau, DERP chỉ dò đường

- Anchor và hai đầu của mỗi lease thử đường trực tiếp theo thứ tự: LAN, IPv6, rồi xuyên NAT qua kênh đã xác thực của ADR 0004. Đường trực tiếp được ưu tiên vì thường nhanh nhất và không tốn băng thông trung gian.
- Không chọn tuyến theo cảm tính hay theo IP riêng: dùng goodput đo được hoặc cấu hình đã khóa, tính ETA trên cùng đơn vị thời gian ([PLARS](../../../plan/ASTRA_PLAN.md#plars-cơ-bản), [ADR 0003](0003-direct-transfer-preference.md)).
- Khi không có đường trực tiếp, chỉ đích bị ảnh hưởng thấy **Chưa thiết lập được đường trực tiếp** kèm lý do và nút **Chuyển đường truyền**. Đích xác nhận một lần cho `(offer_id, relay_profile)`; xác nhận được lưu và dùng lại cho các lượt sau của cùng profile ([API](../../api/README.md#tệp-mẫu-theo-route), [bảng `relay_consents`](../../db/controller.sql)).
- Xác nhận relay chỉ áp dụng cho phần còn thiếu. Batch đã xác minh không bị gửi lại, và dữ liệu tệp của đích chưa xác nhận không đi qua relay.
- DERP chỉ mang thông điệp khám phá và kênh điều khiển. Việc chặn payload qua DERP thuộc [#89](https://github.com/Hkoado/Ratatoss/issues/89) và giữ nguyên hiệu lực.
- **Không đề xuất bật relay tự động cho payload.** Mong muốn "tất cả tự động" được đáp ứng ở mọi bước khác; riêng bước chuyển relay vẫn cần một lần xác nhận của đích vì ADR 0003 đã chốt và vì đó là quyết định về dữ liệu của người nhận. Nếu chủ dự án muốn thu xác nhận này về bước chấp nhận offer (pre-consent theo job), cần một ADR sửa ADR 0003; ADR này không tự đổi.

### 8. Biên tự động hoá

| Bước | Người dùng làm | Hệ thống làm |
| --- | --- | --- |
| Mở ứng dụng | Không | Đọc hoặc tạo danh tính, rà giao diện mạng, cập nhật điểm kết nối, chọn anchor mặc định cho job mới |
| Chọn đích | Nhập hoặc chọn mã máy đã ghép | Kiểm bằng chứng ghép, kiểm online, hiện hậu tố ID để đối chiếu |
| Gửi | Bấm gửi | Tạo job, chốt anchor, cấp lease, chọn tuyến, retry, resume, ghi receipt |
| Nhận | Đích xác nhận offer (consent) | Lưu consent, reconcile, tải, kiểm hash, công bố tệp, gửi receipt |
| Đường trực tiếp lỗi | Đích xác nhận relay một lần cho offer + profile | Đề nghị relay, cấp lease relay, đo byte relay |
| Anchor chết | Không | Bầu deputy theo hạng, fence epoch, dựng lại inventory, tiếp tục phần thiếu |
| Đổi mạng, tắt máy, mở lại | Không | Giữ danh tính và cặp, reconcile từ đĩa, chỉ nhận phần còn thiếu |

Consent của đích là ràng buộc sản phẩm, không phải chi tiết kỹ thuật: [Brief §6.1](../../../docs/source/Ratatoss_Project_Brief_v1.3.md#61-một-ứng-dụng-giao-diện-web-chạy-tại-máy) và [ràng buộc triển khai](../../../CONTRIBUTING.md#5-ràng-buộc-khi-triển-khai). Vì vậy "tự động" không bao gồm việc nhận job thay người dùng.

### 9. Giới hạn và rủi ro đã biết

- **Phân vùng mạng:** hai nửa có thể cùng bầu hai anchor ở cùng epoch. Hậu quả là cấp việc trùng và tốn thêm băng thông; **không** sai hash, không nhân đôi receipt vì receipt là duy nhất theo `(job_id, target_device_id)` và batch chỉ được tính khi hash khớp. Khi mạng liền lại, anchor hạng thấp hơn thoái vị; byte đã truyền trùng được ghi nhận, không xóa dấu.
- **Churn anchor:** để tránh bầu đi bầu lại, không nhận claim mới trong `RATATOSS_ANCHOR_COOLDOWN_S` (giá trị khởi điểm đề xuất 30 giây, **chưa hiệu chỉnh**) sau lần đổi epoch gần nhất, trừ khi anchor hiện hành vắng.
- **Anchor là máy yếu hoặc sắp tắt:** thứ hạng chỉ phản ánh dữ liệu và vai trò, không dự báo được người dùng sẽ đóng máy. Vì vậy cần cụm dự phòng, không chỉ một anchor.
- **Không có "liên tục tuyệt đối":** khi mọi thành viên đều offline, job dừng và giữ nguyên batch đã xác minh; khi có ít nhất một thành viên sống, job tiếp tục theo hạng. Không được mô tả hệ thống là luôn sẵn sàng.
- **Đồng hồ:** anchor phát thời gian nhưng thành viên chỉ dùng nó như gợi ý; quyết định hết hạn dựa trên khoảng monotonic cục bộ và epoch, tránh lệch giờ giữa các máy.
- **Bảo mật:** anchor thấy metadata điều phối và hash, không thấy token của máy khác. Xác thực dùng danh tính thiết bị của ADR 0004, không dùng bearer token dùng chung. Mọi bí mật, mã Croc và mã ghép vẫn nằm ngoài log và UI ([mô hình đe dọa](../../operations/threat-model.md)).

## Hệ quả và phạm vi cần duyệt

| Nơi | Thay đổi đề xuất | Trạng thái trong PR này |
| --- | --- | --- |
| `spec/api/openapi.json` | Thêm `POST /v1/anchor/advertise`, `POST /v1/anchor/claim`, `GET /v1/jobs/{job_id}/anchor`; thêm `anchor_epoch` vào assignment và reconcile | Đề xuất, **chưa sửa** hợp đồng |
| `spec/db/controller.sql` | `jobs.anchor_epoch`; bảng `anchor_claims(job_id, epoch, device_id, boot_id, claimed_at_ms, evidence_sha256)` với khóa duy nhất `(job_id, epoch)` | Đề xuất, **chưa sửa** schema |
| `spec/db/node.sql` | `local_jobs.anchor_role`, `anchor_epoch_seen`, `anchor_claim_intent` | Đề xuất, **chưa sửa** schema |
| `spec/operations/tech-stack.md` | `RATATOSS_ANCHOR_CLAIM_GRACE_S`, `RATATOSS_ANCHOR_COOLDOWN_S`, `RATATOSS_ANCHOR_ADVERTISE_S` | Đề xuất, chưa thêm biến |
| `docs/experiments.md` | Ca anchor chết, phân vùng, nguồn trở lại, relay sau xác nhận | Cần chủ dự án duyệt; **không sửa** trong PR này |
| `plan/BACKLOG.md` | R1.2 nhận phần anchor; R3.2 đổi phạm vi từ "khôi phục controller" sang "bàn giao anchor" | Cần chủ dự án duyệt; **không sửa** trong PR này |
| `docs/architecture.md`, `docs/control-protocol.md`, `docs/ux.md` | Controller trên peer, anchor/epoch, trạng thái "Đang chuyển điều phối" | Cần chủ dự án duyệt; **không sửa** trong PR này |

Vì `docs/` và `plan/` bị khóa byte bởi [manifest gốc](../originals.sha256.json) và [trình kiểm tra](../verify_originals.py), mọi thay đổi ở hai cây đó phải đi kèm phê duyệt và cập nhật manifest theo [quy tắc quản trị](../README.md#bằng-chứng-và-phạm-vi-sửa). PR này cố ý chỉ thêm tệp trong `spec/` để `verify_originals.py` vẫn đạt.

## Bằng chứng cần có trước khi coi là đạt

Các ca dưới đây **chưa chạy**. Không được báo đạt cổng khi thiếu hiện vật.

| Ca | Bằng chứng tối thiểu |
| --- | --- |
| Anchor chết khi đã có đích đủ batch | Thời điểm anchor mất, epoch cũ/mới, thiết bị claim, thời gian tới assignment hữu ích đầu tiên, danh sách batch giao lại, SHA-256 cuối ở từng đích |
| Anchor chết khi chưa ai đủ batch | Anchor mới, phần còn thiếu, không lặp batch đã xác minh, hash cuối |
| Phân vùng mạng | Hai epoch cùng tồn tại trong khoảng thời gian nào, byte truyền trùng, số receipt theo đích, hash cuối |
| Nguồn trở lại sau bàn giao | Nguồn nhận epoch cao hơn, không cấp lease từ epoch cũ, reconcile đúng |
| Relay sau xác nhận | Lý do không có đường trực tiếp, `relay_profile`, xác nhận của đích, số byte qua relay, bộ đếm DERP cho payload bằng 0 |
| Đổi mạng rồi mở lại | Danh tính giữ nguyên, cặp giữ nguyên, phần tải lại, hash cuối |
| Biên thao tác người dùng | Số thao tác thực tế từ mở ứng dụng tới gửi, không có CLI hay sửa cấu hình tay |

## Chưa biết

- Chưa có số đo thời gian phát hiện, thời gian claim và thời gian tới assignment đầu tiên sau bàn giao.
- Chưa có số đo byte truyền trùng trong ca phân vùng, và chưa chọn được giá trị `CLAIM_GRACE_S`, `ANCHOR_COOLDOWN_S` từ dữ liệu.
- Chưa kiểm chứng hành vi listener trên Windows khi firewall chặn inbound, và chưa có bằng chứng cho NAT hai lớp hoặc CGNAT.
- Chưa có mã cho `anchor_advertise`, `anchor_claim`, `anchor_epoch`; toàn bộ mục 3–7 mới là thiết kế.
- ADR 0004 đang ở PR [#99](https://github.com/Hkoado/Ratatoss/pull/99) và chưa merge; nếu bị từ chối, mục 5 và 7 phải sửa lại theo phương án dự phòng.
- Chưa xác định chi phí CPU/RAM khi mỗi máy vừa là agent vừa có thể là anchor.
