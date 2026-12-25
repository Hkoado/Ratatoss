# Tích hợp UI Kit v1.2

[UI Kit](ui-kit/README.md) nằm nguyên cấu trúc dưới `spec/ui-kit/`. Mở [bản HTML gộp](ui-kit/Ratatoss_UI_Preview.html) để xem offline, hoặc mở [index.html](ui-kit/index.html) khi cần thử bản nguồn cùng CSS, JS và ảnh đi kèm. Dữ liệu, tiến độ và tuyến truyền trong bộ mẫu là mô phỏng.

| Công việc | Tài liệu hoặc tệp chính |
| --- | --- |
| Bố cục, tương tác và trạng thái hiển thị | [UI Spec](ui-kit/docs/UI_SPEC.md), [Screen Blueprints](ui-kit/docs/SCREEN_BLUEPRINTS.md) |
| Màu sắc, kích thước, responsive và logo | [Design Tokens](ui-kit/docs/DESIGN_TOKENS.md), [Component Dimensions](ui-kit/docs/COMPONENT_DIMENSIONS.md), [CSS tokens](ui-kit/tokens.css), [assets](ui-kit/assets/) |
| Bàn giao cho agent | [Agent Handoff](ui-kit/docs/AGENT_HANDOFF.md), [Frontend Contracts](ui-kit/docs/FRONTEND_CONTRACTS.ts) |
| Quyền, xác minh file, trạng thái job và hợp đồng dữ liệu | [Brief v1.3](../docs/source/Ratatoss_Project_Brief_v1.3.md), [giao thức điều khiển](../docs/control-protocol.md), [OpenAPI](api/openapi.json) và [quy tắc quản trị](governance/README.md) |

Khi triển khai giao diện thật, dùng UI Kit làm chuẩn hình thức và luồng tương tác. Brief v1.2 kèm UI Kit lưu nguồn thiết kế của bản mẫu. Brief v1.3 và đặc tả dự án quy định hành vi sản phẩm. API `/v1` là hợp đồng controller dự kiến. Web chạy trong trình duyệt kết nối qua API cục bộ của Node như [kiến trúc](../docs/architecture.md) mô tả. Dùng các kiểu TypeScript trong kit làm view model đề xuất. Tra hợp đồng trước khi ánh xạ trường hoặc gọi API.

Dùng runtime và điểm vào hiện tại của dự án cho đến khi có quyết định kiến trúc mới. Các màn hình cần dữ liệu thật phải đọc trạng thái từ Node. Hiển thị dữ liệu mô phỏng với nhãn **DEMO**, và chỉ hiển thị **Đã xác minh** khi có xác nhận theo hợp đồng. Luồng mở web từ bản cài tuân theo [đặc tả bộ cài Windows](operations/windows-installer.md).

## Giao diện Node

Trang chính dùng nền sáng và điểm nhấn cam từ UI Kit và cập nhật từ `GET /api/state`.
Thanh gạt **Giao diện tối** trên topbar theo mẫu `.switch` 38×22 của [UI Kit](ui-kit/docs/COMPONENT_DIMENSIONS.md). Bật để chuyển sang thiết kế đen–cam (#95), tắt để về nền sáng mặc định. Thanh gạt dùng `role="switch"` và `aria-checked`, nên bàn phím và trình đọc màn hình đều thao tác được.
Lựa chọn lưu trong `localStorage` của trình duyệt. [theme-init.js](../ratatoss/static/theme-init.js) áp dụng lựa chọn trong `<head>` trước khi trang vẽ, nên không nháy màu. Tệp này nạp từ cùng origin vì CSP chỉ cho `script-src 'self'`.
Tổng quan hiển thị số liệu từ snapshot, danh sách thiết bị đã ghép và tiến độ của lượt truyền đầu danh sách.

- [theme.css](../ratatoss/static/theme.css) chứa token dùng chung cho bảng màu, chữ, khoảng cách, kích thước, bo góc và tiêu điểm. Dùng `var(--rt-brand-500)` cho màu cam và `var(--panel)` cho nền thẻ.
- [elements.css](../ratatoss/static/elements.css) định nghĩa các lớp dùng lại. Dùng `.rt-card` cho thẻ, `.rt-stack` cho nhóm dọc, `.rt-button` kèm `.rt-button-primary` cho nút chính, `.rt-field` cho nhãn bao `.rt-input` và `.rt-dialog` cho hộp thoại.
- [style.css](../ratatoss/static/style.css) định nghĩa bố cục trang Node. Nạp theme và các phần tử dùng chung trước CSS của màn hình hoặc renderer. Logo và favicon được phục vụ từ tài nguyên cục bộ cùng origin.

Màn **Gửi** lấy một tệp từ bộ chọn của trình duyệt và gửi nội dung theo luồng qua API loopback. Node kiểm giới hạn byte và chỗ trống trước khi nhập, tạo bản chụp đã kiểm hash rồi mới công bố lượt gửi cho các đích đã chọn. Tệp nhập tạm được dọn sau khi xử lý. [Brief v1.3 §6.1](../docs/source/Ratatoss_Project_Brief_v1.3.md#61-một-ứng-dụng-giao-diện-web-chạy-tại-máy) · [UX §Gửi](../docs/ux.md#gửi)

## Demo UI gửi/nhận theo thiết bị đã ghép (#124)

Từ thư mục gốc repo, chạy `python -m http.server 8787 --bind 127.0.0.1 --directory ratatoss/static`
và mở `http://127.0.0.1:8787/index.html?demo=paired-transfer`. Trang dùng cùng markup và renderer
với Node. Bộ dữ liệu mẫu chỉ nằm trong checkout. Ứng dụng phục vụ tại `/` qua Node dùng API
loopback hiện hành. Khi #123 merge, nối luồng thiết bị đã ghép theo hợp đồng được chốt trong `spec/api/`.

1. Trên máy Atlas, mở **Gửi tệp**, chọn **Chọn tệp mẫu**, chọn Birch hoặc Cedar, rồi **Gửi lời mời**.
2. Chọn máy Birch hoặc Cedar trong thanh **DEMO**, mở **Nhận** rồi chấp nhận hoặc từ chối offer.
3. Sau khi chấp nhận, mở **Tiến độ**. Chọn **Tiến thêm một bước** và bấm **Áp dụng tình huống** để
   chuyển lần lượt qua đang tải, đang xác minh và hoàn tất. SHA-256 mẫu lấy từ tệp bên gửi.
   Các tình huống kết nối, relay, lưu tệp và lỗi nhập có thể được chọn riêng.
4. Quay về Atlas để xem kết quả từng đích. Tải lại trang trên cùng origin để xem trạng thái lưu
   cục bộ. **Đặt lại demo** xóa trạng thái mô phỏng. Demo chỉ lưu tên tệp, kích thước, digest
   và trạng thái mẫu. Nội dung tệp không được lưu vào trình duyệt hay gửi đi.

[Ảnh kiểm thử giao diện sáng #124](ui-evidence/issue-124/README.md).

## Demo Luồng truyền UI-05 (#129)

Dùng máy chủ tĩnh như #124 và mở
`http://127.0.0.1:8787/index.html?demo=paired-transfer&flow=1#luong-truyen`.
Chọn từng máy bằng chuột hoặc bàn phím để xem chi tiết. Chọn tình huống theo thứ tự để
xem B nhận và chuyển tiếp đồng thời, C mất kết nối, đối chiếu kho rồi tiếp tục từ dữ liệu đã xác minh.
Màn Tổng quan có sơ đồ thu nhỏ và tiến độ trung bình. ETA và goodput hiện Chưa đo. Ở chế độ demo, sơ đồ và sự kiện lấy từ mô phỏng A/B/C/D trong `preview/transfer-flow-demo.js`.

Ngoài chế độ demo, Node luôn có mục **Luồng truyền**. `static/transfer-flow.js` đọc
`jobs[].transfer_flow` từ mỗi lần poll `GET /api/state` theo [hợp đồng #131](api/README.md#luồng-truyền-nhiều-node-129)
và chỉ vẽ lại khi ảnh chụp đổi. Khi có nhiều lượt, ô chọn **Lượt truyền** mặc định lấy lượt đang
mở. Nguồn mang chữ A, các node còn lại theo tên. Sơ đồ xếp node theo tầng truyền: nguồn ở
hàng đầu, mỗi tầng tiếp theo là các máy nhận qua thêm một bước theo tuyến hoặc assignment đã ghi
nhận. Trong một tầng, node đứng gần máy gửi cho nó. Thẻ node co từ 168 px xuống 140 px theo số
node (117 px ở khung hẹp và sơ đồ thu nhỏ). Khi không đủ chỗ, tầng chia thành các hàng cân bằng và
canvas cao thêm. Từ bảy node trở lên, sơ đồ chiếm toàn bộ chiều rộng. Mỗi node có thanh tiến độ và
phần trăm. Khi chưa
có số byte nhận, UI hiện phần trăm đã xác minh. Trên máy nhận, đích chưa ghép với máy đó hiện
“Thiết bị khác …” kèm 6 ký tự cuối định danh, và dòng tiến độ của chính máy lấy từ `progress`
của lượt. [Ảnh kiểm thử với dữ liệu thật](ui-evidence/issue-124/live-flow/README.md).

[Ảnh kiểm thử #129](ui-evidence/issue-129/README.md) · [Đặc tả UI-05](ui-kit/docs/SCREEN_BLUEPRINTS.md#ui-05--transfer--luồng-truyền)

## Màn Nhận và Tiến độ (#70)

Mở trực tiếp [`ratatoss/static/preview/transfer.html`](../ratatoss/static/preview/transfer.html)
trong trình duyệt qua `file://`. Chọn ca Nhận và Tiến độ độc lập. Bấm **Chấp nhận**
hoặc **Từ chối** trong ca chờ quyết định để xem **Đang gửi xác nhận**. Ca đã chấp
nhận có bước xác nhận **Rút khỏi lượt gửi**. Nhãn **DEMO** luôn hiển thị. Dữ liệu
mẫu và hiệu ứng các nút chỉ dùng trong phiên mở trang.

### View model cho #9

Nạp `theme.css`, `elements.css`, `transfer-ui.css` và `transfer-ui.js` dưới dạng tệp ngoài. Gắn lớp
`rt-transfer` vào vùng chứa chung, thêm `rt-transfer-light` khi dùng nền sáng.
Gọi `window.RatatossTransferUI.renderOffer(root, view)` hoặc
`window.RatatossTransferUI.renderProgress(root, view)` trên hai vùng DOM riêng.
Mỗi lần gọi hiển thị lại từ snapshot. #9 giữ view model, xử lý hành động và
truyền trạng thái mới từ Node. Script thường cho phép cùng bộ render chạy
khi trình duyệt chặn ES module trên `file://`.

Mỗi vùng Nhận giữ thao tác đang dở trong DOM của chính nó. Khi làm mới cùng
`offer_id` và thao tác vẫn hợp lệ, checkbox giữ lựa chọn người dùng đã chỉnh,
còn hộp thoại rút giữ bước xác nhận và tiêu điểm. Giá trị `allow_forward` từ
snapshot cập nhật mặc định đến khi người dùng chỉnh checkbox. Đổi offer, đổi
loại thao tác, gửi xác nhận hoặc mất quyền thao tác sẽ xóa phần chỉnh đang dở
và đóng hộp thoại. Khi thử lại sau khi gửi, #9 truyền `allow_forward` đã chọn
trong snapshot mới nếu muốn khôi phục lựa chọn đó.

Offer đang chờ có checkbox **Nếu 30 giây chưa nhận thêm được dữ liệu thì tự chuyển sang relay**, mặc định tắt.
Nhãn trợ giúp cho biết dữ liệu relay đi qua máy chủ của bên thứ ba. Checkbox giữ lựa chọn và
tiêu điểm khi làm mới cùng offer. Khi thử lại, snapshot hoặc trạng thái lỗi có thể cấp lại
`advance_relay` cho offer đó. [ADR 0007](governance/adr/0007-advance-relay-consent.md)

| View | Trường | Ý nghĩa |
| --- | --- | --- |
| `OfferView` | `offer_id`, `source_name`, `file_name`, `size_bytes`, `expires_at` | ID offer, tên nguồn công bố, tên tệp, số byte và thời hạn ISO. Hiển thị thời hạn theo múi giờ của trình duyệt. |
| `OfferView` | `save_location`, `reason` | Vị trí lưu do Node quản lý và lý do hiển thị đã lọc bí mật. Chưa có giá trị thì truyền `null`. |
| `OfferView` | `state`, `ui`, `allow_forward`, `advance_relay` | Trạng thái offer `PENDING\|ACCEPTED\|DECLINED\|EXPIRED\|REVOKED`, trạng thái UI `idle\|sending\|error`, tùy chọn chuyển tiếp và lựa chọn relay của offer đã lưu để thử lại. Thiếu `advance_relay` thì checkbox relay mặc định tắt. |
| `OfferView` | `can_act` (tùy chọn) | Mặc định `true`. Truyền `false` khi Node xác định offer `PENDING` đã mất quyền quyết định hoặc offer `ACCEPTED` đã mất quyền rút. |
| `ProgressView` | `job_id`, `total_bytes`, `verified_bytes` | ID job, tổng byte và byte đã xác minh. Sau đối chiếu, snapshot có thể trả ít byte đã xác minh hơn snapshot trước. |
| `ProgressView` | `activity`, `connection`, `rechecking` | Danh sách hoạt động từ `downloading\|verifying\|forwarding\|assembling`, trạng thái kết nối `ok\|peer_offline\|controller_offline\|waiting_source` và cờ đang kiểm tra lại dữ liệu. |
| `ProgressView` | `receipt`, `file_verified`, `location` | `pending\|sent`, cờ Node đã xác minh và công bố tệp cuối, vị trí tệp hoặc `null`. Trạng thái xác minh và vị trí phụ thuộc vào `file_verified`. |
| `ProgressView` | `eta`, `outcome` | ETA có cơ sở đo, theo mili-giây, `"estimating"` hoặc `null`. Kết quả tổng ở nguồn là `open\|partial\|complete\|no_delivery\|canceled`. Dùng `partial` khi job đã kết thúc và chỉ một số đích có receipt. Tiến độ của một đích dùng `open\|complete\|closed`. Thẻ đích của màn Gửi hiển thị thêm trạng thái offer từ `target.state`. |
| `ProgressView` | `recipient_results` (tùy chọn) | Với `partial`, snapshot của nguồn có thể kèm mảng `{device_name, file_verified, reason?}` để hiện số đích đã xác minh và lý do của các đích còn lại. Bỏ trường này khi người xem chỉ có quyền xem phần của mình. |

| Sự kiện phát từ `root`, có bubble | `event.detail` | Xử lý tại #9 |
| --- | --- | --- |
| `ratatoss:offer-decision` | `{offer_id, decision, allow_forward, advance_relay?}` | `decision` là `ACCEPT` hoặc `DECLINE`. Khi chấp nhận, Node lưu vị trí và lựa chọn, lấy hash manifest theo offer, gửi `allow_forward` và chỉ gửi `advance_relay` khi đã chọn. Khi từ chối, Node chỉ gửi `decision` trong body controller. |
| `ratatoss:offer-withdraw` | `{offer_id}` | Phát sau khi xác nhận rút. Node xử lý dừng RX/TX và đồng bộ với điều phối theo giao thức. |

### CSP và đóng gói

- #9 cần phục vụ JS và CSS theo route cùng origin qua loopback, rồi thêm
  `script-src 'self'` vào CSP hiện có. DOM nhận tên thiết bị, tên tệp, đường dẫn
  và lý do dưới dạng văn bản. Hai renderer chỉ hiển thị snapshot và phát sự kiện.
- Wheel và bộ cài macOS đóng gói các tệp ngay dưới `static/`. Dữ liệu mẫu
  trong `static/preview/` chỉ có trong checkout. Node phục vụ `/`,
  `/theme.css`, `/elements.css`, `/style.css`, `/app.js`, `/transfer-ui.css`,
  `/transfer-ui.js`, logo và favicon cùng origin.
  [`app.js`](../ratatoss/static/app.js) đọc `GET /api/state` mỗi giây, giữ một
  vùng DOM riêng cho từng `offer_id` và `job_id`, rồi chuyển hai sự kiện của
  renderer thành `POST /api/offers/{offer_id}/decision` và
  `POST /api/offers/{offer_id}/withdraw` theo [API loopback](api/README.md#api-loopback-của-node).
