# ADR 0004 · Danh tính thiết bị, khám phá và controller trên máy gửi

**Trạng thái** Đề xuất ngày 30/11/2026, **chờ chủ dự án phê duyệt** qua review PR. Có hiệu lực cho #98 khi PR được duyệt và merge vào `main`. Phần triển khai và lab chưa chạy. [#98](https://github.com/Hkoado/Ratatoss/issues/98)

**Phạm vi** Danh tính thiết bị, ghép cặp không cần quản trị viên, kênh điều khiển giữa các thiết bị đã ghép, vòng đời controller trên máy gửi và cách nối lại sau khi đổi mạng. Đường dữ liệu tệp giữ nguyên theo [ADR 0003](0003-direct-transfer-preference.md).

## Bối cảnh

#98 yêu cầu hai người cài cùng bộ Ratatoss rồi gửi tệp cho nhau chỉ qua UI. Người dùng không nhập `node.toml`, URL controller, IP hay UUID tuyến, và không cần controller cố định. Mã nhận diện phải giữ nguyên sau khi khởi động lại và khi đổi IPv4/IPv6. Cặp đã lưu phải tìm lại được nhau sau khi đổi mạng. [#98](https://github.com/Hkoado/Ratatoss/issues/98)

Hiện tại các nguồn quy định khác:

- [Brief §6.2](../../../docs/source/Ratatoss_Project_Brief_v1.3.md#62-kênh-điều-khiển-và-đường-truyền-dữ-liệu): demo LAN chạy controller trên một node bằng cấu hình riêng; qua Internet dùng một controller chung có địa chỉ HTTPS.
- [Kiến trúc §Biên mạng và quyền](../../../docs/architecture.md#biên-mạng-và-quyền): quản trị viên cấu hình URL HTTPS, trust store và cấp mã ghi danh ngoài băng cho từng node.
- [Giao thức §Ghi danh và ghép cặp](../../../docs/control-protocol.md#ghi-danh-và-ghép-cặp): controller cấp `device_id` và token sau khi tiêu thụ mã ghi danh do quản trị cấp; mã ghép, chuỗi đối chiếu sáu chữ số và xác nhận hai phía chạy trên controller đó.
- Mã hiện tại: `ratatoss controller serve` cần cấu hình TOML, khóa ghép và chứng thư TLS; Node đọc `node.toml` để biết URL controller. [Startup trên `676b890`](https://github.com/Hkoado/Ratatoss/blob/676b89035014e1c5202637aa0135c1a6a8a51984/ratatoss/__main__.py)

Theo [Quản trị §Bằng chứng và phạm vi sửa](../README.md#bằng-chứng-và-phạm-vi-sửa), ADR này ghi xung đột và đề xuất thay đổi. Không sửa byte nào dưới `docs/` hoặc `plan/`.

Đầu vào kỹ thuật đã có trong repo:

- Bản Croc ghim `11.6.5-ratatoss.direct.1` đã vendor Tailcat. Tailcat là "đường ống mạng không cần control plane" trên data plane của Tailscale: `Server` có khóa nút cố định và danh sách khóa client được phép, `ConnBlob` mã hóa khóa công khai cùng vùng DERP, DERP dùng để mồi kết nối, rồi magicsock nâng lên UDP trực tiếp khi có thể. Hai đầu trao đổi TCP qua WireGuard mà không cần tài khoản hay máy chủ điều phối. [Tailcat trong Croc v11.6.5](https://github.com/schollz/croc/blob/v11.6.5/internal/tailcat/tailcat.go) · [Upstream Tailcat](https://github.com/tailscale/tailcat) · [Bản vá direct-only](../../../packaging/croc-direct/README.md)
- #60 đo được đường WAN trực tiếp qua IPv6 bằng Croc/Tailcat. Mạng B (FPT) có IPv4 sau CGNAT. [#60](https://github.com/Hkoado/Ratatoss/issues/60)

## Quyết định

1. **Danh tính cục bộ.** Lần đầu chạy, Node tạo khóa nút Tailcat bền làm danh tính thiết bị và lưu trong thư mục dữ liệu Node. Bảo vệ khóa theo quy tắc lưu token hiện hành: kho bí mật HĐH hoặc tệp riêng có ACL chỉ tài khoản chạy Node đọc được. Danh tính không phụ thuộc IP, cổng hay vùng DERP. Chỉ tạo danh tính mới khi không còn danh tính cục bộ. Nếu tệp có nhưng đọc lỗi, Node dừng và báo lỗi, không tự tạo khóa mới đè lên các cặp đã lưu. [Giao thức §Ghi danh](../../../docs/control-protocol.md#ghi-danh-và-ghép-cặp)
   - **Đề xuất** `device_id` là UUID suy ra từ SHA-256 của khóa công khai, giữ định dạng UUID trên wire. Mã nhận diện hiển thị là 60 bit đầu của cùng digest, mã hóa Crockford base32 theo nhóm, ví dụ tổng hợp `RTS-7K2M-Q9XD-4HPA`. Mã nhận diện chỉ để nhận ra thiết bị và không cấp quyền.
   - **Vùng DERP ghim.** Lần đầu chạy, Node chọn vùng DERP nhà theo độ trễ đo được lúc đó rồi lưu `derp_home_region` cùng danh tính. Sidecar chạy listener với DERP map chỉ chứa vùng này, nên vùng nhà không đổi khi đổi mạng hay khởi động lại. Vùng ghim là điểm hẹn để thiết bị đã ghép tìm lại nhau khi chưa trao đổi được endpoint qua DISCO. Cần kiểm trong PR sidecar rằng Tailcat chạy được với DERP map giới hạn như vậy.
2. **Kênh điều khiển qua Tailcat.** Thêm sidecar Go `ratatoss-link`, dựng cùng pipeline Croc direct-only từ gói Tailcat đã vendor. Sidecar giữ khóa nút, mở listener Tailcat chỉ nhận khóa của cặp `ACTIVE` và khóa còn quyền theo job ở mục 5, rồi chuyển tiếp TCP giữa loopback với đường hầm. Python chỉ nói chuyện với sidecar qua loopback. Magicsock tự dò ứng viên IPv4, IPv6 và LAN rồi chọn đường trực tiếp. Không tự cài thứ tự "IPv6 trước"; ghi họ địa chỉ thực tế vào bằng chứng. Khi chưa có đường trực tiếp, lưu lượng điều khiển được phép đi qua DERP vì chỉ chứa metadata đã mã hóa WireGuard. Dữ liệu tệp không đi qua kênh này. [Vai trò DERP và DISCO](https://raw.githubusercontent.com/tailscale/tailscale/v1.104.5/derp/README.md)
   - **Đề xuất** Mỗi thiết bị có một khóa cho chiều nghe và một khóa client bền cho chiều quay số, để hai phiên magicsock không dùng chung khóa trên DERP. Thẻ ghép mang cả hai khóa công khai. Mã nhận diện suy ra từ khóa chiều nghe.
3. **Ghép cặp bằng mã phiên một lần.** Máy mở ghép tạo phiên có mã dùng một lần, TTL 10 phút như giao thức hiện hành. Mở lại UI trong lúc phiên còn hạn và chưa dùng thì hiện lại đúng mã đó. Phiên kết thúc, đã dùng hoặc hết hạn thì mã đổi.
   - Trao thẻ ghép qua điểm ghép phiên Croc (TCP 9009) bằng binary Croc ghim với `--relay` tường minh. PAKE của Croc xác thực hai đầu bằng mã. Thẻ chỉ chứa tên hiển thị, khóa công khai, vùng DERP ghim và bí mật ghép ngẫu nhiên. Kho cặp lưu vùng ghim của thiết bị kia. Bí mật ghép không đi qua UI, log hay metrics. Chiều về dùng mã thứ hai suy ra từ bí mật ghép, người dùng không phải nhập. Node đánh dấu phiên đã dùng sau lần trao thẻ đầu tiên và dừng tiến trình Croc của phiên, nên mã đã dùng không mở lại được. **Đề xuất** coi một lần PAKE thất bại là kết thúc phiên và sinh mã mới. Thẻ là metadata điều khiển, không phải dữ liệu tệp, nên phù hợp với [ADR 0003](0003-direct-transfer-preference.md#thiết-kế-phiên-croc-và-chọn-ipv4ipv6).
   - Hai đầu hiện tên, mã nhận diện của nhau và cùng một chuỗi đối chiếu sáu chữ số tính từ bí mật ghép và hai khóa công khai. Cặp chỉ `ACTIVE` khi cả hai bấm xác nhận trong TTL. Một bên từ chối thì phiên kết thúc. Quyết định trao qua đường hầm Tailcat; trước `ACTIVE`, listener chỉ mở endpoint ghép cho khóa đang chờ. Giữ các quy tắc cấm tự ghép, một cặp `ACTIVE` cho mỗi cặp thiết bị, hủy ghép từ một phía và thu hồi offer. Trả lỗi chung khi mã sai hoặc hết hạn. [Giao thức §Ghép cặp](../../../docs/control-protocol.md#ghi-danh-và-ghép-cặp)
4. **Controller trên máy gửi.** Mỗi job có đúng một controller đang điều phối tại một thời điểm. Mặc định đó là controller của Node tạo job. Chỉ định máy khác và bàn giao khi máy đang điều phối vắng giữa job theo ADR 0005 ([#100](https://github.com/Hkoado/Ratatoss/pull/100)); ADR này chỉ cung cấp danh tính, kênh và quyền mà việc bàn giao cần. Node bật controller khi người dùng gửi lần đầu, giữ nó trong lúc còn job chưa kết thúc và tắt khi hết việc. Node là thành viên của job đang chạy giữ sẵn listener điều khiển qua sidecar để nhận bàn giao, nhưng chỉ controller đang điều phối mới cấp lease. Controller dùng listener và SQLite riêng như [Kiến trúc](../../../docs/architecture.md) đã quy định. Listener chỉ bind loopback; thiết bị khác vào qua sidecar. Khi B gửi lại cho A, controller của B điều phối job mới; hai controller có thể cùng chạy. UI và API web của Node vẫn chỉ ở loopback. `ratatoss controller serve` giữ lại cho lab và kiểm thử.
5. **Xác thực trên kênh điều khiển.** Lớp vận chuyển: WireGuard với khóa đã ghim khi ghép, sidecar từ chối khóa không thuộc cặp `ACTIVE` và không còn quyền theo job nào. Lớp ứng dụng: giữ `Authorization: Bearer <token>`. Controller nạp danh sách thiết bị từ các cặp `ACTIVE` của Node thay cho mã ghi danh quản trị. Kiểm quyền từng tài nguyên giữ như giao thức hiện hành. [Giao thức §Ghi danh](../../../docs/control-protocol.md#ghi-danh-và-ghép-cặp)
   - **Token theo cặp.** Khi cặp `ACTIVE`, mỗi Node cấp cho thiết bị kia một token ngẫu nhiên 256 bit dùng với controller của mình cho thao tác cấp cặp: xem và quyết định offer mới, xem cặp.
   - **Token theo job.** Các đích của một job có thể chưa ghép với nhau, và một cặp có thể cùng tham gia nhiều job. Khi đích chấp nhận offer, nguồn gửi cho đích đó qua kênh đã xác thực danh sách thành viên của job: với từng thành viên có `device_id`, khóa nghe, khóa quay số và vùng DERP ghim làm điểm hẹn (mục 1 và 6), một token theo job ngẫu nhiên 256 bit của riêng đích đó và SHA-256 token theo job của các thành viên khác, kể cả của nguồn. Danh sách gắn với `job_id` và `manifest_sha256`, cố định trong suốt job, không thêm thành viên giữa job. Không dùng chữ ký: mỗi thành viên nhận danh sách trực tiếp từ nguồn đã ghép qua WireGuard với khóa đã ghim, nên điểm hẹn trong danh sách đã được xác thực. Thành viên chưa ghép với nhau tìm listener của nhau bằng khóa nghe và vùng ghim trong danh sách, không cần máy nguồn online. Khóa nút Tailcat là khóa Curve25519 của WireGuard, không dùng để ký. Agent dùng token theo job cho mọi lệnh của job đó trên controller đang điều phối job. Quyền theo vai trò còn hiệu lực trong job:
     - Đích `ACCEPTED`: `POST /devices/me/heartbeat`, `POST /jobs/{job_id}/reconcile`, `GET /devices/me/assignments` (chỉ trả assignment của job đó), `POST /assignments/{id}/ready|ack|fail`, `POST /jobs/{job_id}/receipt`, `GET /offers/{offer_id}`, `POST /offers/{offer_id}/relay-consent` (chỉ cho offer của chính đích và profile đang được đề nghị, theo [hợp đồng relay-consent](../../api/README.md)), `POST /offers/{offer_id}/withdraw`, `GET /jobs/{job_id}/status`.
     - Đích `VERIFIED` đã đồng ý chuyển tiếp, khi job còn mở: heartbeat, reconcile, poll assignment TX của job, `POST /assignments/{id}/fail`, `GET /jobs/{job_id}/status`.
     - Nguồn khi không phải controller đang điều phối: heartbeat, reconcile, poll assignment TX của job, `POST /assignments/{id}/fail`, `GET /jobs/{job_id}/status`.
     - Các lệnh điều phối mà ADR 0005 thêm, cho thành viên còn vai trò trong job.
   - **Giữ và thu hồi theo từng job.** Quyền của một job hết khi offer sang `WITHDRAWN` hoặc `CANCELED`, khi đích `VERIFIED` không đồng ý chuyển tiếp, hoặc khi job đóng. Khi đó chỉ token của job ấy bị thu hồi; job khác của cùng cặp không bị ảnh hưởng. Lệnh ngoài vai trò còn hiệu lực bị từ chối như token không có quyền. [Vòng đời offer](../../../docs/control-protocol.md#job-và-consent)
   - **Hủy ghép giữa job.** Giữ chính sách của giao thức hiện hành, không đổi: hủy ghép chặn offer mới và chuyển offer `PENDING` sang `REVOKED`; quyết định đã chấp nhận vẫn thuộc job của nó. Hủy ghép thu hồi ngay token theo cặp; các job còn mở tiếp tục bằng token theo job, kể cả đích `VERIFIED` đang chuyển tiếp. Sidecar chỉ gỡ khóa của thiết bị khi không còn cặp `ACTIVE` và không còn job nào cấp quyền cho khóa đó. [Giao thức §Ghép cặp](../../../docs/control-protocol.md#ghi-danh-và-ghép-cặp)
   - **Lưu token.** Bên cấp chỉ lưu SHA-256 của token theo cặp và theo job. Bên nhận lưu Bearer trong kho bí mật HĐH hoặc tệp riêng có ACL chỉ tài khoản chạy Node đọc được, để nối lại sau khi mở lại máy hoặc đổi mạng. Token không đi qua UI, log hay metrics.
   - **Consent khi đổi controller.** Consent nhận tệp và xác nhận relay thuộc về đích. Controller mới chỉ tin consent và xác nhận relay do chính đích gửi qua kênh đã xác thực bằng khóa ghim và token của đích đó.
6. **Đổi mạng và nối lại.** Danh tính, cặp, token và vùng DERP ghim không đổi khi đổi mạng. Khi đang nối, Magicsock cập nhật endpoint qua DISCO. Khi cả hai Node cùng khởi động lại sau khi đổi mạng, bên quay số tìm bên nghe bằng khóa công khai và vùng ghim lưu trong kho cặp; WireGuard chỉ hoàn tất với đúng khóa đã ghim, nên điểm hẹn đã được xác thực mà không cần ghép lại. Vùng ghim chỉ đổi theo hai cách: Node báo vùng mới cho mọi cặp `ACTIVE` qua kênh đã xác thực và chờ xác nhận trước khi chuyển; hoặc vùng ghim không còn trong DERP map đã ghim của bản Ratatoss mới, khi đó cả hai bên cùng dùng vùng có ID nhỏ nhất còn lại trong map. Vùng ghim tạm không tới được thì UI báo lỗi, không tự đổi vùng. Agent gọi lại controller qua sidecar với cùng danh tính, đối chiếu kho rồi chỉ nhận phần còn thiếu theo quy tắc thử lại hiện hành. Phiên Croc đang chạy có thể dừng khi mất đường trực tiếp; batch đã xác minh được giữ và phần thiếu nhận assignment, lease và mã mới. Khi chưa có đường, UI hiện trạng thái chờ hoặc lỗi. Agent chỉ coi controller là vắng khi không liên lạc được quá `OFFLINE_AFTER_S` (20 giây); máy điều phối đổi mạng và nối lại sớm hơn thì giữ nguyên controller và lease. Vắng lâu hơn thì bàn giao theo ADR 0005. [Giao thức thử lại](../../../docs/control-protocol.md#thử-lại-và-lỗi-api) · [Lưu trữ và phục hồi](../../../docs/storage-and-recovery.md)
7. **Đường dữ liệu không đổi.** Batch vẫn đi bằng Croc direct-only. Relay cho dữ liệu tệp chỉ mở sau xác nhận của chính đích. Bằng chứng tách byte DERP của kênh điều khiển khỏi `derp_data_bytes` của phiên Croc. [ADR 0003](0003-direct-transfer-preference.md)

## Phương án đã xét

| Phương án | Kết luận |
| --- | --- |
| Controller chung qua HTTPS như Brief §6.2 | Trái mục tiêu "không cần controller cố định" của #98. Giữ cho lab và kiểm thử. |
| HTTPS thẳng tới địa chỉ IPv6 của máy gửi | Cần mở cổng vào trên Windows và router. Không tìm lại được máy sau khi đổi địa chỉ nếu không có điểm hẹn. Không dùng cho ca có IPv4 sau CGNAT. |
| Máy chủ điểm hẹn riêng của dự án | Thêm hạ tầng phải vận hành và bảo vệ. Không cần khi Tailcat đã có DERP và dò đường. |
| Chỉ dùng mDNS trong LAN | Không đáp ứng ca hai mạng của #98. |
| **Tailcat qua sidecar** | **Chọn.** Dùng lại thành phần đã ghim và vá trong #89. Có định danh theo khóa, xuyên NAT, roaming và fallback DERP cho kênh điều khiển. |

## Ánh xạ thay đổi cần duyệt

| Nguồn | Hiện tại | Sau ADR này |
| --- | --- | --- |
| [Brief §6.2](../../../docs/source/Ratatoss_Project_Brief_v1.3.md#62-kênh-điều-khiển-và-đường-truyền-dữ-liệu) | Internet dùng controller chung HTTPS | Mặc định của sản phẩm là controller trên máy gửi, nối qua Tailcat. Controller chung giữ cho lab. |
| [Kiến trúc §Biên mạng](../../../docs/architecture.md#biên-mạng-và-quyền) | URL HTTPS, CA riêng, mã ghi danh do quản trị cấp | Khóa ghim khi ghép, WireGuard qua sidecar, controller bind loopback |
| [Giao thức §Ghi danh và ghép cặp](../../../docs/control-protocol.md#ghi-danh-và-ghép-cặp) | Controller cấp `device_id`, token và chạy phiên ghép | Node tự tạo danh tính; ghép trực tiếp giữa hai Node; token do controller của từng Node cấp cho cặp `ACTIVE`. Hủy ghép giữ chính sách hiện hành. Thêm token theo job, giữ và thu hồi theo từng job; hủy ghép chỉ thu hồi token theo cặp (mục 5). Thẻ ghép mang vùng DERP ghim |

Cập nhật hợp đồng chi tiết trong [`spec/api/`](../../api/) và [`spec/db/`](../../db/) theo PR triển khai, mỗi thay đổi dẫn về mục tương ứng của ADR này.

## Rủi ro và giới hạn

- **DERP công cộng.** Tailcat mặc định lấy DERP map từ `tailcat.dev` và dùng DERP công cộng của Tailscale, có điều khoản riêng. Gói Tailcat không cam kết ổn định API. Ghim qua bản Croc vendor, cho phép cấu hình DERP map và DERP tự host, rà điều khoản trước khi phát hành ở #13. [Tailcat README](https://github.com/tailscale/tailcat#readme)
- **CGNAT.** Hai đầu chỉ có IPv4 sau CGNAT có thể không có đường trực tiếp. Kênh điều khiển vẫn chạy qua DERP; dữ liệu tệp theo luồng chờ hoặc xác nhận relay của ADR 0003. Ca này cần bằng chứng riêng như #98 đã nêu.
- **Máy gửi ngắt.** Khi Node của máy gửi tắt giữa job, thành viên còn lại tiếp quản điều phối và chờ máy gửi quay lại trong thời hạn theo ADR 0005; batch chỉ máy gửi có thì chờ trong hạn đó. Nếu ADR 0005 không được duyệt, job tạm dừng khi máy gửi tắt. Khôi phục controller từ DB sau khởi động lại vẫn thuộc #15. [#15](https://github.com/Hkoado/Ratatoss/issues/15)
- **Thêm binary.** Bộ cài Windows đóng gói thêm `ratatoss-link.exe` cạnh Croc direct-only, cùng quy tắc ghim phiên bản và SHA-256. [Bộ cài Windows](../../operations/windows-installer.md)

## Bàn giao và bằng chứng nghiệm thu

**Đề xuất** chia #98 thành các PR theo thứ tự:

1. Danh tính cục bộ, mã nhận diện trên UI và kho cặp trong SQLite của Node.
2. `ratatoss-link` trong pipeline Croc direct-only, kèm kiểm thử hai sidecar trên một máy và bộ cài Windows.
3. Ghép cặp qua Croc PAKE, chuỗi sáu chữ số, xác nhận hai phía, hủy ghép.
4. Controller nhúng trên máy gửi, agent đích gọi qua sidecar, cấp token theo cặp, danh sách thành viên và token theo job, giữ và thu hồi quyền theo từng job.
5. Đổi mạng khi đang truyền, tìm lại nhau qua vùng DERP ghim và hồ sơ lab theo các điều kiện nghiệm thu của #98.

Bằng chứng ghi phiên bản Ratatoss, Croc và `ratatoss-link`, thao tác UI, SHA-256 tệp, họ địa chỉ của đường điều khiển và đường dữ liệu, byte DERP của kênh điều khiển, `derp_data_bytes` của Croc và log đã lược bí mật. Ghi **chưa chạy** cho ca chưa có hiện vật.

Các ca bắt buộc:

- **Hủy ghép giữa job.** Nguồn có với cùng đích một offer `PENDING`, một offer `ACCEPTED` đang truyền ở job X, và đích đó ở job Y đã `VERIFIED`, đồng ý chuyển tiếp, job còn mở. Hủy ghép. Ghi lại: offer `PENDING` sang `REVOKED`, tạo offer mới bị chặn; job X vẫn reconcile, ACK và gửi receipt tới khi kết thúc, SHA-256 cuối khớp; ở job Y, đích đã xác minh vẫn chuyển tiếp batch cho đích khác; job X vẫn xác nhận được chuyển relay bằng `relay-consent` cho đúng offer và profile đang đề nghị; lệnh ngoài vai trò bị từ chối.
- **Một job kết thúc khi cặp còn quyền ở job khác.** Job X đóng thì chỉ token của X bị thu hồi; job Y chạy tiếp; sidecar chỉ gỡ khóa sau khi Y cũng đóng.
- **Ba máy.** A gửi cho B và C, B và C chưa ghép với nhau và ở hai vùng DERP ghim khác nhau. A offline, B tiếp quản. C tìm được listener của B bằng điểm hẹn trong danh sách thành viên và gọi được bằng token theo job; bị từ chối với lệnh ngoài job và sau khi job đóng.
- **Đóng cả hai Node, đổi mạng rồi mở lại.** Ghi vùng DERP ghim trước và sau, khóa công khai của bên nghe, họ địa chỉ của đường điều khiển; kết nối đúng khóa đã ghép, không cần ghép lại, chỉ tiếp tục phần thiếu, SHA-256 cuối khớp.

[Quy tắc bằng chứng](../../../docs/experiments.md#thu-thập-và-lưu-bằng-chứng)
