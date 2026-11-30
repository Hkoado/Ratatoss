# ADR 0005 · Anchor điều phối và dự phòng trong mạng P2P

**Trạng thái** Đề xuất ngày 30/11/2026, chờ chủ dự án duyệt. Chưa chạy lab. Thuộc [#98](https://github.com/Hkoado/Ratatoss/issues/98).

**Phạm vi** Vai trò controller khi không có server: một anchor mỗi job, anchor dự phòng theo hạng, epoch fencing, lease thay thế khi bàn giao, dựng lại trạng thái job từ participant, thời hạn chờ máy vắng quay lại. Đường dữ liệu giữ theo [ADR 0003](0003-direct-transfer-preference.md); danh tính, kênh điều khiển, danh sách thành viên và token theo job theo ADR 0004 ([#99](https://github.com/Hkoado/Ratatoss/pull/99)).

## Bối cảnh

- Controller hiện là tiến trình riêng (`ratatoss controller serve`), Node đọc URL và CA trong TOML ([cấu hình](../../operations/tech-stack.md#cấu-hình-đang-dùng)). Không có server riêng thì controller phải nằm trên một máy tham gia.
- `pairs`, `offers`, `inventory`, `assignments`, `receipts` nằm trong DB controller ([schema](../../db/controller.sql)). Controller chết thì không ai cấp lease.
- [ADR 0001](0001-single-release.md#mở-rộng-riêng) xếp "khôi phục controller" vào phần mở rộng; đề xuất này đưa một bản giới hạn vào MVP nên cần duyệt phạm vi.
- [ADR 0003](0003-direct-transfer-preference.md#xác-nhận-khi-chuyển-qua-relay) yêu cầu trực tiếp trước và xác nhận của đích trước khi payload qua relay. Giữ nguyên.
- Yêu cầu sản phẩm: máy điều phối chết thì máy khác tiếp quản; máy đó quay lại thì job gửi tiếp phần còn thiếu với nó; thời gian chờ máy vắng có giới hạn.

## Quyết định

1. **Một anchor mỗi job**, chạy trong tiến trình Node, dùng listener điều khiển riêng trên kênh đã xác thực. Mặc định là máy nguồn. Cho phép chỉ định một đích của job làm anchor; chỉ định chỉ có hiệu lực khi đích đó đã chấp nhận offer và có mặt trong phiên bản danh sách thành viên đã phát (ADR 0004 mục 5). Tới lúc đó, nguồn điều phối. Đích được chỉ định từ chối, hết hạn hoặc rút thì bỏ chỉ định, nguồn tiếp tục điều phối. Máy không phải đích của job không được chỉ định. Anchor chỉ cấp lease và mã phiên, không sở hữu dữ liệu nghiệp vụ.
2. **Anchor dự phòng theo hạng**, tính lại mỗi lần cần bàn giao:

| Hạng | Điều kiện |
| --- | --- |
| 1 | Anchor được chỉ định đã có hiệu lực, còn online |
| 2 | Máy nguồn còn online |
| 3 | Đích có toàn bộ batch đã xác minh: `ACCEPTED`, hoặc `VERIFIED` đã đồng ý chuyển tiếp khi job còn mở |
| 4 | Đích `ACCEPTED`, nhiều batch đã xác minh hơn |
| 5 | Thành viên còn lại có quyền theo job |

Hòa hạng phá bằng `device_id` tăng dần. Không dùng IP, SSID, subnet hay độ trễ đo được. Ứng viên phải còn quyền theo job và có phiên bản danh sách đã phát chứa chính mình theo ADR 0004: nguồn, đích `ACCEPTED`, hoặc đích `VERIFIED` đã đồng ý chuyển tiếp khi job còn mở. Đích `VERIFIED` không đồng ý chuyển tiếp đã hết quyền theo job nên không làm ứng viên.

3. **Tiếp quản tự động**: anchor phát advertise mỗi `RATATOSS_HEARTBEAT_S` (5 giây). Thành viên coi anchor vắng khi không nhận advertise quá `OFFLINE_AFTER_S` (20 giây). Ứng viên hạng cao nhất phát claim `epoch + 1`, chờ `CLAIM_GRACE_S` (đề xuất 5 giây, **chưa hiệu chỉnh**), hết grace mà không có claim cao hơn thì thành `ACTIVE`. Không cần đa số. Thời gian tiếp quản dự kiến `OFFLINE_AFTER_S + CLAIM_GRACE_S` ≈ 25 giây, chưa đo. Anchor đổi mạng và nối lại trước `OFFLINE_AFTER_S` thì giữ nguyên vai trò và lease.
4. **Fencing**: lease mang `(job_id, anchor_epoch, anchor_device_id)`. Thứ tự giữa hai anchor so theo cặp `(anchor_epoch, rank_key)`, với `rank_key` là giá trị ghi trong claim đã thắng. Thành viên chỉ nhận lease từ anchor có cặp cao nhất đã thấy; lease của anchor thấp hơn bị từ chối, kể cả khi cùng epoch. Anchor `ACTIVE` thấy advertise có cặp cao hơn thì xuống `DEPUTY`, ngừng cấp lease, hủy lease chưa chạy; lease đang chạy của nó được bên thắng xử lý như lease cũ ở mục 5. ACK muộn và receipt giữ quy tắc hiện hành; hash batch và SHA-256 toàn tệp là chân lý.
5. **Lease thay thế**: giữ bất biến một lần giao còn hiệu lực cho mỗi `(job, đích, batch)` ([Lưu trữ và phục hồi](../../../docs/storage-and-recovery.md#sqlite-và-thứ-tự-commit)). Thành viên lưu bền cặp `(anchor_epoch, rank_key)` cao nhất đã thấy, từ chối assignment và `ready` của anchor thấp hơn, dừng các lần giao cũ, xóa mã Croc chưa dùng và bỏ staging chưa commit trước khi báo đã chặn lượt cũ qua reconcile. Anchor thấy cặp cao hơn ngừng cấp và chuyển trạng thái lease, kể cả `ready`. Đích phải reconcile theo cặp mới trước khi anchor mới cấp assignment cho đích đó.
   - Khi có ảnh chụp đầy đủ lease cũ cho batch, lấy sau khi anchor cũ ngừng cấp lease và xử lý `ready`, cấp ngay nếu ảnh chụp xác nhận không còn lease cũ hoặc hai đầu của mọi lease cũ đã báo dừng theo cặp mới. Với lease `RUNNING` đã biết và chưa xác nhận dừng, có thể chờ hết `lease_remaining_ms` tính từ lúc nhận báo cáo về chính lease đó trên đồng hồ đơn điệu. Hạn chạy do anchor cũ đặt và không gia hạn. Báo cáo của một đầu chỉ cho biết hạn của lease được nêu.
   - Nếu thiếu ảnh chụp đầy đủ hoặc còn lease `OFFERED` chưa xác nhận dừng, chờ `PREPARE_LEASE_MS` cộng `lease_ms` lớn nhất trong các profile mà anchor cũ có thể dùng. Đếm từ lúc anchor mới nhận reconcile của đích xác nhận đã lưu bền cặp mới và đã chặn `ready` cũ. Mọi yêu cầu `ready` đã gửi trước khi chặn vẫn còn bị giới hạn bởi hạn chuẩn bị rồi hạn chạy, kể cả khi phản hồi bị mất hoặc anchor cũ còn online. Nếu chưa biết cận cấu hình, chờ ảnh chụp đầy đủ và xác nhận dừng hoặc hết hạn như trên. Phân vùng mạng ở mục 10 là ngoại lệ duy nhất, cần duyệt.
6. **Trạng thái thuộc participant**: consent, xác nhận relay, batch đã xác minh và receipt nằm ở Node từng máy. Anchor mới dựng lại inventory từ manifest trong offer và `reconcile` của từng máy, không cần DB dùng chung. Không dùng attestation có chữ ký: anchor mới chỉ tin consent và xác nhận relay do chính đích gửi qua kênh đã xác thực bằng khóa ghim và token theo job (ADR 0004 mục 5). Xác nhận relay chỉ còn hiệu lực khi khớp `(offer, profile)` hiện hành; thiếu xác nhận hoặc profile đã đổi thì relay bị chặn tới khi chính đích xác nhận lại với anchor mới. **Hủy job qua bàn giao**: trạng thái `CANCELED` của job là quyết định của nguồn và phải sống qua bàn giao. Bằng chứng hủy là bí mật hủy do nguồn tiết lộ khi hủy; hợp lệ khi SHA-256 của nó khớp `cancel_commitment` trong danh sách thành viên (ADR 0004 mục 5). Anchor nhận lệnh hủy hợp lệ thì lưu bền `CANCELED` cùng bằng chứng, ngừng cấp lease ngay, đưa cờ hủy vào mọi advertise, và chỉ trả hủy thành công cho nguồn sau khi mọi thành viên đang online trong danh sách đã xác nhận lưu bền trạng thái hủy. Advertise và reconcile chuyển tiếp bằng chứng cùng cờ hủy. Thành viên chỉ lưu trạng thái hủy khi bằng chứng hợp lệ; đã lưu thì từ chối assignment, `ready` và mã Croc của job đó. Anchor kế tiếp chỉ áp dụng `CANCELED` từ báo cáo có bằng chứng hợp lệ, kể cả khi nguồn vắng; cờ hủy thiếu bằng chứng hoặc sai bằng chứng bị từ chối và ghi log. Anchor mất trước khi trả thành công thì nguồn giữ lệnh hủy trong outbox và gửi lại cho anchor kế tiếp; trong lúc đó UI của nguồn hiện "đang hủy". Một lần giao cần cả hai đầu, nên sau khi hủy đã thành công, lease mới chỉ có thể chạy giữa hai thành viên cùng offline lúc hủy và chưa gặp lại thành viên nào biết hủy; khi một trong hai gặp anchor hoặc thành viên đã biết, lần giao dừng.
7. **Máy vắng quay lại và thời hạn chờ**: anchor giữ offer `ACCEPTED` và hàng chờ batch còn thiếu của thành viên vắng trong `PEER_RETURN_TIMEOUT_S` (đề xuất 600 giây, cấu hình được, **chưa hiệu chỉnh**), tính từ mốc đánh dấu offline: với thành viên thường là mốc anchor đánh dấu `OFFLINE`; với anchor cũ là lần advertise cuối + `OFFLINE_AFTER_S`. Mốc không truyền dưới dạng giờ đồng hồ mà dưới dạng thời gian đã vắng: mỗi advertise mang `offline_elapsed_ms` của từng thành viên vắng, nên mọi thành viên giữ bản sao; anchor mới dựng lại mốc bằng giá trị trong advertise gần nhất cộng thời gian đã trôi từ lúc nhận, theo đồng hồ đơn điệu của chính nó. Node lưu giá trị này vào DB. Sau khởi động lại, Node không cộng thời gian theo giờ hệ thống vì không xác minh được; ưu tiên bản sao còn đếm liên tục của thành viên online, không có thì dùng giá trị đã lưu mà không cộng khoảng máy tắt. Thiếu mọi bằng chứng thì bắt đầu từ 0 khi anchor mới lần đầu xác nhận thành viên ở trạng thái `OFFLINE` và ghi lý do. Hạn khi đó có thể dài hơn chính sách.
   - Quay lại trong hạn: thành viên reconcile theo epoch hiện hành rồi chỉ nhận hoặc cấp tiếp phần còn thiếu, không truyền lại batch đã xác minh. Anchor cũ quay lại làm `DEPUTY`, không lấy lại vai trò điều phối trong job đang chạy, để tránh đổi epoch lần nữa. Job mới vẫn mặc định anchor là máy nguồn.
   - Hết hạn, thành viên là đích: offer của nó sang `CANCELED` với lý do `PEER_TIMEOUT`; các đích khác hoàn tất bình thường.
   - Với batch còn thiếu của một đích, ứng viên gửi là nguồn và các đích khác đã tham gia trong danh sách thành viên mà anchor biết, còn quyền theo job và có thể có quyền gửi batch. Nguồn luôn có quyền gửi; đích chỉ có quyền gửi khi chính đích đã đồng ý chuyển tiếp (`allow_forward=true`). Loại một thành viên khỏi tập ứng viên khi nó đã rời job, đã hết hạn chờ riêng, hoặc đã reconcile đầy đủ theo cặp anchor hiện hành và báo không giữ batch hoặc `allow_forward=false`. Đích `ACCEPTED` không cho chuyển tiếp vẫn là thành viên và vẫn có thể làm anchor, nhưng không phải ứng viên gửi. Thành viên chưa reconcile theo cặp hiện hành vẫn là ứng viên trong hạn chờ riêng, vì có thể đã lưu batch trước bàn giao và đã đồng ý chuyển tiếp. Khi anchor đánh dấu một ứng viên đã reconcile là `OFFLINE` trong cùng epoch, anchor giữ inventory đã xác minh và `allow_forward` cuối cùng của nó chỉ để xét tập ứng viên, vì batch đã lưu bền không mất và chỉ chính đích mới rút được đồng ý chuyển tiếp. Phần hết hiệu lực là trạng thái online và lease đang chạy: lease của nó xử lý như lease cũ ở mục 5, và anchor không cấp lease mới cho nó tới khi nó reconcile lại theo cặp hiện hành. Nó vẫn là ứng viên tới hết hạn chờ riêng tính từ mốc `OFFLINE`. Ba nhánh phủ mọi trường hợp: có ứng viên online đã reconcile theo cặp hiện hành và giữ batch thì cấp lease; tập ứng viên khác rỗng nhưng không có ứng viên như vậy, tức mọi ứng viên còn lại đang vắng trong hạn hoặc chưa reconcile, thì giữ `WAITING_SOURCE`; tập ứng viên rỗng thì kết thúc offer với `SOURCE_TIMEOUT`. Ứng viên quay lại và reconcile báo không còn batch hoặc `allow_forward=false` thì bị loại ngay. Chỉ dùng batch đã xác minh và lưu bền, được báo qua reconcile hoặc ACK hợp lệ, để lập lịch truyền.
   - Job đóng với kết quả theo quy tắc hiện hành (`COMPLETE`, `PARTIAL` hoặc không giao được). Batch đã xác minh được giữ để lần gửi lại chỉ tải phần thiếu. Thành viên quay lại sau khi job đóng nhận lỗi job đã đóng, UI hiện "đã hết hạn".
   - Khi mọi máy cùng offline thì không còn anchor để tính hạn: job dừng, giữ batch đã xác minh và người dùng có thể hủy. Khi có anchor `ACTIVE`, khôi phục hạn chờ theo quy tắc trên.
8. **Chọn tuyến** theo ADR 0003: xếp hạng cặp truyền ưu tiên cặp có đường trực tiếp hợp lệ, mở luồng ngay khi có đường trực tiếp. Chọn địa chỉ UDP (LAN, IPv4, IPv6) trong cùng phiên do Magicsock quyết; ADR này không đặt thứ tự theo họ địa chỉ. Relay chỉ sau xác nhận `(offer, profile)` của đích; DERP chỉ dò đường và điều khiển. Không tự bật relay cho payload.
9. **Biên tự động**: người dùng nhập hoặc chọn mã máy rồi bấm gửi; đích xác nhận offer; còn lại hệ thống làm, gồm chọn anchor, bàn giao, chọn tuyến, retry, resume và hết hạn chờ.
10. **Giới hạn**: phân vùng mạng có thể làm hai anchor cùng cấp lease cho một `(job, đích, batch)`, là ngoại lệ của bất biến ở mục 5. Hậu quả là truyền trùng và tốn băng thông, nhưng không sai hash và không nhân đôi receipt. Không mô tả hệ thống là luôn sẵn sàng.

## Hằng số

| Hằng | Giá trị | Nguồn |
| --- | --- | --- |
| `RATATOSS_HEARTBEAT_S` | 5 giây | Có sẵn ([tech-stack](../../operations/tech-stack.md#cấu-hình-đang-dùng)) |
| `RATATOSS_OFFLINE_AFTER_S` | 20 giây | Có sẵn |
| `CLAIM_GRACE_S` | 5 giây | Đề xuất, chưa hiệu chỉnh |
| `ANCHOR_COOLDOWN_S` | 30 giây | Đề xuất: `DEPUTY` vừa thấy epoch đổi phải chờ chừng này trước khi tự claim, tránh đổi anchor liên tục |
| `ANCHOR_STALL_S` | 60 giây | Đề xuất: anchor online nhưng không cấp việc |
| `PEER_RETURN_TIMEOUT_S` | 600 giây | Đề xuất, cấu hình được |

Mốc khi anchor A tắt: t0 A mất → t0 + 20 giây thành viên đánh dấu A vắng → t0 + 25 giây B `ACTIVE` → batch có lease cũ được cấp lại sau khi lease cũ dừng hoặc hết hạn → t0 + 20 giây + `PEER_RETURN_TIMEOUT_S` hết hạn chờ A.

## Hệ quả cần duyệt

| Nơi | Thay đổi đề xuất |
| --- | --- |
| API | `POST /v1/anchor/advertise`, `POST /v1/anchor/claim`, `GET /v1/jobs/{job_id}/anchor`. Assignment và reconcile mang cặp `(anchor_epoch, rank_key)` và định danh anchor. Reconcile xác nhận đã chặn lượt cũ, mang lease đang chạy kèm `lease_remaining_ms` và xác nhận relay của đích. Lỗi `STALE_EPOCH`, `NOT_ANCHOR`. Lý do kết thúc `PEER_TIMEOUT`, `SOURCE_TIMEOUT` |
| DB | `jobs.anchor_epoch`, `jobs.designated_anchor_id`, bảng `anchor_claims`, mốc offline của thành viên trong job. Node thêm `anchor_role`, cặp `(anchor_epoch, rank_key)` cao nhất đã thấy và định danh anchor |
| Bất biến lease | Ngoại lệ khi phân vùng mạng (mục 5, 10) |
| `docs/`, `plan/` | architecture, control-protocol, storage-and-recovery, ux, experiments, BACKLOG; cần duyệt và cập nhật manifest gốc |

PR này chỉ thêm tệp trong `spec/`, không sửa `docs/`, `plan/` hay hợp đồng API/schema.

## Bằng chứng cần có (chưa chạy)

| Ca | Cần ghi |
| --- | --- |
| Anchor chết khi đã có đích đủ batch | epoch cũ/mới, thiết bị claim, thời gian tiếp quản, batch giao lại, hash cuối |
| Anchor chết khi chưa ai đủ batch | phần còn thiếu, không lặp batch, hash cuối |
| Bàn giao giữa batch | lease cũ dừng hoặc hết hạn trước lease thay thế, không có hai lease cùng `(job, đích, batch)` |
| Máy vắng quay lại trong hạn | epoch thấy được, chỉ phần thiếu được giao, anchor cũ ở `DEPUTY`, hash cuối |
| Máy vắng quay lại sau hạn | offer `CANCELED` với `PEER_TIMEOUT` hoặc `SOURCE_TIMEOUT`, kết quả job, không cấp lease mới |
| Phân vùng | hai epoch, byte trùng, receipt mỗi đích, hash cuối |
| Hai anchor cùng epoch gặp lại | `rank_key` hai bên, bên thua xuống `DEPUTY`, lease của bên thua bị từ chối hoặc chạy tới hết hạn, không có hai lease cùng `(job, đích, batch)` sau khi gặp lại |
| Bàn giao khi đích đang chuẩn bị | assignment `OFFERED` của anchor cũ, đích chưa gọi `ready`; anchor cũ bị stall nhưng online: đích bỏ assignment cũ, anchor cũ từ chối `ready`, chỉ một lần giao chạy |
| Đích vắng qua hai lần bàn giao | `offline_elapsed_ms` qua từng advertise, hạn không kéo dài cũng không kết thúc sớm; ca thiếu bằng chứng ghi lý do |
| Hai máy giữ cùng batch, hạn khác nhau | A và B đều vắng khi C tiếp quản, chưa reconcile với C. A hết hạn trước và B còn hạn: giữ `WAITING_SOURCE`. Nếu B quay lại kịp và reconcile có batch, chỉ giao phần thiếu. Nếu B cũng hết hạn và không còn ứng viên, kết thúc offer với `SOURCE_TIMEOUT` |
| `ready` đã commit, đích mất response | đầu gửi đã nhận mã từ anchor cũ. Anchor mới dùng ảnh chụp đầy đủ và bằng chứng dừng hoặc hết hạn lease, hoặc chờ hết hạn bảo thủ từ lúc nhận reconcile của đích |
| Đích reconcile sau khi anchor mới `ACTIVE` | anchor cũ vẫn online, cấp assignment trước khi đích chặn `ready`, báo cáo trống hoặc thiếu đầu gửi; hạn bảo thủ bắt đầu khi anchor mới nhận reconcile của đích |
| Khởi động lại khi đồng hồ nhảy tới trước | offer không hết hạn sớm; hạn tính theo bản sao liên tục hoặc giá trị đã lưu |
| Mất bằng chứng mốc vắng | thành viên vừa được đánh dấu `OFFLINE` sau bàn giao; thời gian đã vắng bắt đầu từ 0, offer còn đủ hạn chờ |
| Anchor chỉ định chưa đủ điều kiện | B được chỉ định nhưng còn `PENDING` hoặc từ chối: nguồn điều phối, B không nhận lease vai trò anchor; B chấp nhận và có trong danh sách đã phát thì chỉ định có hiệu lực |
| Hủy hợp lệ và cờ hủy giả sau bàn giao | Áp dụng `CANCELED` khi thành viên chuyển tiếp bằng chứng khớp `cancel_commitment`, nguồn vắng; từ chối cờ hủy của thành viên khi thiếu hoặc sai bằng chứng, tiếp tục cấp lease |
| Đích có batch nhưng không cho chuyển tiếp | A là nguồn, đã hết hạn chờ; B online, reconcile đủ theo cặp hiện hành, có batch D còn thiếu, `allow_forward=false`; C điều phối, không có bản sao; không còn thành viên chưa reconcile trong hạn: C không cấp lease cho B, offer của D sang `CANCELED` với `SOURCE_TIMEOUT`. Biến thể: thêm E chưa reconcile còn hạn chờ thì giữ `WAITING_SOURCE`; E quay lại với batch và `allow_forward=true` thì giao cho D, E hết hạn thì `SOURCE_TIMEOUT` |
| Ứng viên rớt sau reconcile trong cùng epoch | A là nguồn, đã hết hạn chờ; C điều phối; B reconcile theo cặp của C, giữ batch D còn thiếu, `allow_forward=true`, rồi mất kết nối trước khi nhận lease; B là ứng viên duy nhất: C đánh dấu B `OFFLINE`, không cấp lease, offer của D giữ `WAITING_SOURCE`. B quay lại trước hạn: reconcile lại, chỉ giao phần thiếu cho D, hash cuối. B hết hạn: offer của D sang `CANCELED` với `SOURCE_TIMEOUT`. Biến thể: B quay lại với `allow_forward=false` thì `SOURCE_TIMEOUT` ngay |
| Đích đã `VERIFIED` khi anchor mất | B đã gửi receipt, đồng ý chuyển tiếp; C còn `ACCEPTED` và thiếu batch; A mất: B tiếp quản (hạng 3) |
| Anchor mất sau khi nhận lệnh hủy | B lưu `CANCELED` rồi mất trước khi C, D xác nhận: B chưa trả thành công, A gửi lại hủy cho C; C không cấp lease cho job. B mất sau khi C, D xác nhận: C tiếp quản, áp dụng `CANCELED` từ reconcile, không cấp lease |
| Quay lại sát hạn | quay lại ngay trước hạn: tiếp tục phần thiếu; ngay sau hạn: offer `CANCELED`; ghi mốc offline đã lưu và mốc quay lại |
| Đổi anchor với relay | offer `ACCEPTED` thiếu xác nhận relay hoặc profile đã đổi: relay bị chặn tới khi đích xác nhận lại; byte relay, payload qua DERP bằng 0 |
| Ba máy, hai đích chưa ghép với nhau | đích còn lại gọi được anchor mới bằng token theo job |
| Đổi mạng rồi mở lại | danh tính và cặp giữ nguyên, phần tải lại, hash cuối |

## Chưa biết

Chưa có số đo thời gian bàn giao, byte truyền trùng hay giá trị grace, cooldown và thời hạn chờ từ dữ liệu. Chưa có mã cho advertise, claim, epoch hay thời hạn chờ. Chưa kiểm Windows firewall và CGNAT. ADR 0004 chưa merge; nếu bị từ chối, mục 2 và 6 phải sửa theo phương án dự phòng.
