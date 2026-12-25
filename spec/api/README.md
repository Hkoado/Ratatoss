# Hợp đồng API Ratatoss

[openapi.json](openapi.json) đặc tả giao thức HTTPS giữa agent và controller tại `/v1`. URL máy chủ là địa chỉ mẫu. Có thể dùng tài liệu để triển khai controller và agent, dựng máy chủ giả lập hoặc kiểm tra JSON. [Giao thức điều khiển](../../docs/control-protocol.md) quy định quyền truy cập, vòng đời và thử lại. [Lưu trữ và phục hồi](../../docs/storage-and-recovery.md) quy định thứ tự ghi bền vững, cách tính hash manifest canonical và đối chiếu sau sự cố.

Đặc tả chốt tên trường, cấu trúc response và mã HTTP thành công ở những chỗ giao thức để mở. ID tài nguyên và khóa idempotency dùng UUIDv4. Mã ghi danh và token thiết bị dùng 64 ký tự hex thường, mã ghép dùng 32 ký tự hex thường. Trường `connection` của mỗi bên trong `GET /v1/pairs` độc lập với vòng đời cặp. Cặp `ACTIVE` có ID đầy đủ của thiết bị bên kia để chọn làm đích, còn `expires_at` ghi hạn xác nhận ban đầu.

RX nhận mã Croc từ `ready`, còn TX nhận từ snapshot khi lần giao ở trạng thái `RUNNING`. Các snapshot `OFFERED` và `RUNNING` của RX đều bỏ trường mã. Thử lại `ready` cùng khóa trong lease trả lại cùng mã và hạn với thời gian còn lại tại thời điểm trả lời. ACK khi lease còn hiệu lực chuyển lần giao sang `ACKED`. Kết quả `LATE_ACKNOWLEDGED` trên wire ghi nhận ACK muộn, giữ nguyên trạng thái đã lưu của lần giao.

JSON Schema kiểm tra cấu trúc, kiểu và ràng buộc cục bộ. Controller còn phải kiểm quyền trên tài nguyên, vòng đời, hạn lease, thứ tự thời gian, giới hạn theo cấu hình, hash canonical, độ phủ và kích thước các đoạn, tính hợp lệ của các thiết bị đích và sự nhất quán giữa receipt với inventory. Bộ giải mã phải từ chối khóa JSON lặp và Unicode không hợp lệ. Giữ bí mật mọi response chứa mã.

## Tệp mẫu theo route

Trong `openapi.json`, mỗi request hoặc mã response có mẫu ở `content.application/json.examples`. `value` là JSON mẫu có sẵn trong đặc tả và `x-example-file` trỏ tới tệp JSON tương ứng trong [examples](examples/). Các response lỗi dùng chung schema trong `components.responses`. Tra `responses` của từng route để biết những mã lỗi áp dụng.

| Phương thức và đường dẫn | HTTP thành công | Tên tệp mẫu trong `examples/` |
| --- | --- | --- |
| `POST /v1/devices/enroll` | 201 | `enroll-*` |
| `GET /v1/devices/me` | 200 | `device-me-response.json` |
| `POST /v1/pairs` | 201 | `pair-create-*` |
| `POST /v1/pairs/claim` | 200 | `pair-claim-*` |
| `GET /v1/pairs` | 200 | `pairs-claimed-response.json`, `pairs-active-response.json` |
| `POST /v1/pairs/{pair_id}/decision` | 200 | `pair-decision-request.json`, `pair-*-decision-response.json`, `pair-*-active-response.json`, `pair-active-response.json` |
| `DELETE /v1/pairs/{pair_id}` | 200 | `pair-revoke-response.json` |
| `POST /v1/jobs` | 201 | `job-create-*`. Body có thể kèm `job_id` UUIDv4 do nguồn đề xuất; ID đã dùng trả `409` |
| `GET /v1/offers` | 200 | `offers-list-response.json` |
| `GET /v1/offers/{offer_id}` | 200 | `offer-detail-response.json` |
| `POST /v1/offers/{offer_id}/decision` | 200 | `offer-accept-*`, `offer-peer-accept-*`, `offer-advance-relay-accept-request.json`, `offer-decline-*` |
| `POST /v1/offers/{offer_id}/withdraw` | 200 | `offer-withdraw-response.json` |
| `POST /v1/offers/{offer_id}/relay-consent` | 200 | `offer-relay-consent-*` |
| `POST /v1/jobs/{job_id}/cancel` | 200 | `job-cancel-response.json` |
| `GET /v1/jobs/{job_id}/status` | 200 | `job-source-status-response.json`, `job-target-status-response.json` |
| `POST /v1/devices/me/heartbeat` | 200 | `heartbeat-*`. `reconcile_required` báo epoch kết nối mới, `connection_epoch` là epoch hiện tại |
| `POST /v1/jobs/{job_id}/reconcile` | 200 | `reconcile-*` |
| `GET /v1/devices/me/assignments` | 200 | `assignment-*-offered-response.json`, `assignment-*-running-response.json`, `assignment-clear-response.json` |
| `POST /v1/assignments/{id}/ready` | 200 | `assignment-ready-response.json`, `assignment-ready-replay-response.json`, `assignment-peer-ready-response.json` |
| `POST /v1/assignments/{id}/ack` | 200 | `ack-request.json`, `ack-response.json`, `ack-late-response.json`, `ack-peer-response.json` |
| `POST /v1/assignments/{id}/fail` | 200 | `assignment-fail-*` |
| `POST /v1/jobs/{job_id}/receipt` | 200 | `receipt-*` |

Các mã 400, 401, 404, 410 và 429 có mẫu `error-<mã>.json`. Mã 409 có mẫu `error-idempotency.json`.

## Chạy qua vòng đời bằng dữ liệu mẫu

Tệp request chứa phần thân JSON. Gửi `Content-Type: application/json` với request có body, bearer token của đúng thiết bị gọi API và khóa UUIDv4 trong `Idempotency-Key` khi route yêu cầu. Giữ nguyên khóa và payload khi thử lại cùng thao tác. Các mã ghi danh, token, mã ghép và mã Croc đều là dữ liệu tổng hợp. Khi phát lại với controller thử nghiệm, thay bằng ID và thông tin xác thực do controller đó cấp.

1. Dùng `enroll-source-*`, `enroll-target-*` và `enroll-peer-*` cho Atlas, Birch và Cedar. Atlas mở hai phiên ghép. Birch và Cedar claim bằng các mã riêng. Mỗi bên đọc chuỗi đối chiếu từ danh sách cặp, đối chiếu ngoài băng rồi gửi `pair-decision-request.json`. Lần xác nhận thứ nhất giữ cặp ở `CLAIMED`, lần thứ hai chuyển sang `ACTIVE`.
2. Atlas tạo job từ `job-create-request.json` cho Birch và Cedar. Mỗi đích chỉ liệt kê offer của mình, đọc manifest rồi chọn vị trí lưu cục bộ trước khi chấp nhận đúng digest. Birch dùng `offer-accept-*`, Cedar dùng `offer-peer-accept-*`. Các mẫu từ chối, rút lời, hủy job và hủy cặp minh họa các nhánh khác.
3. Cả ba thiết bị gửi heartbeat với boot ID riêng, sau đó gửi snapshot `reconcile-*` của chính mình. Atlas có batch duy nhất, còn inventory của hai đích đang trống. Trong quá trình giao, tiếp tục heartbeat và cập nhật số slot trống cùng ID của lần giao đang chạy.
4. Birch poll với vai trò RX rồi gọi ready. Dùng lại cùng khóa để nhận `assignment-ready-replay-response.json` với cùng mã Croc và hạn lease. Atlas nhận mã qua poll TX. Birch kiểm tra và ghi bền vững batch trong hạn lease. ACK đến controller sau hạn và nhận `ack-late-response.json`. Nếu scheduler đã cấp một lần giao thay thế, nó hủy lần giao thừa qua thao tác riêng. `assignment-clear-response.json` minh họa snapshot của Birch khi lần giao cũ đã rời tập đang hoạt động.
5. Atlas gửi batch cho Cedar qua lần giao riêng trong nhóm mẫu `assignment-peer-*`. Cedar ACK trong hạn lease và nhận `ack-peer-response.json`. Mỗi đích xác minh và công bố bền vững file hoàn chỉnh rồi gửi `receipt-request.json` bằng token riêng. Đọc hai mẫu trạng thái job sau receipt thứ hai. Nhánh lỗi lần giao dùng `assignment-fail-*`. Để tái hiện mẫu 409, gửi một payload hợp lệ nhưng khác payload đã gắn với khóa từng dùng trên cùng route và thiết bị.

[sample.txt](examples/sample.txt) có 17 byte, gồm cả LF cuối file. SHA-256 của file, piece duy nhất và batch duy nhất là `de541afdc888a29e740aa4fb394b67ff725f17279e083812fc61b85af73276ee`. Tính SHA-256 của manifest đã validate sau khi mã hóa bằng `json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")` sẽ được `166d130902115c21f249e2432f4cf605926cfdff345f38d573f13fea37e6b756`.

### Tích hợp manifest v1

Node dùng `Manifest.from_json(raw)` để đọc manifest độc lập. Với manifest lồng trong request hoặc response, Node và controller gọi `body = decode_manifest_object(raw_body)` trên byte UTF-8 gốc rồi gọi `Manifest.from_dict(body["manifest"])`. Cách này phát hiện khóa lặp cả ở vỏ request và trong từng segment trước khi tầng HTTP chuyển JSON thành từ điển. Route kiểm các trường còn lại và quyền truy cập theo hợp đồng của mình. [Mã dùng chung](../../ratatoss/manifest.py) · [Quy tắc lưu trữ](../../docs/storage-and-recovery.md#manifest-và-đối-tượng-trên-đĩa)

Dùng `Manifest.canonical_bytes()` để lưu metadata canonical và `Manifest.manifest_sha256()` để tính digest của metadata. `Manifest.sha256` là digest của toàn bộ payload. CLI `verify` đọc được các tệp manifest v1 dạng thụt lề của CLI `manifest` và dạng canonical.

### Kiểm manifest của offer phía Node

Trước khi hiển thị nút xác nhận hoặc gửi quyết định nhận offer (#9), Node gọi `verify_offer_manifest(offer)` từ [`ratatoss/node_offer_manifest.py`](../../ratatoss/node_offer_manifest.py). Nên truyền thẳng `bytes` hoặc `str` UTF-8 gốc của response `GET /v1/offers/{offer_id}` để phát hiện khóa JSON lặp ở cả vỏ offer lẫn bên trong `manifest` trước khi tầng JSON gộp khóa; hàm cũng chấp nhận `Mapping` đã giải mã nếu cần.

- **Đầu ra `VerifiedOfferManifest`:**
  - `manifest`: đối tượng `Manifest` v1 đã kiểm tra hợp lệ.
  - `manifest_sha256`: SHA-256 hex thường của canonical metadata (`manifest.manifest_sha256()`), dùng cho `POST /v1/offers/{offer_id}/decision` và `local_jobs.manifest_sha256`. Phân biệt với `file_sha256`.
  - `file_sha256`: SHA-256 toàn tệp (`manifest.sha256`).
  - `canonical_bytes`: byte JSON canonical của manifest (`manifest.canonical_bytes()`).
- **Chặn xác nhận khi lỗi (`OfferManifestError`):** Nếu `verify_offer_manifest` ném `OfferManifestError`, #9 phải **chặn xác nhận trên UI**, không gọi `NodeStore.register_target(...)` và không gửi `POST /v1/offers/{offer_id}/decision` (`ACCEPT`). Các mã `OfferManifestError.code`:

| Mã lỗi (`code`) | Ý nghĩa |
| --- | --- |
| `DUPLICATE_JSON_KEY` | Payload JSON gốc có khóa lặp ở vỏ offer, `manifest`, `pieces` hoặc `batches`. |
| `INVALID_OFFER_JSON` | JSON gốc lỗi cú pháp, sai UTF-8, có BOM, chứa `NaN`/`Infinity` hoặc không phải JSON object. |
| `INVALID_OFFER_PAYLOAD` | Đầu vào không phải `str`, `bytes` hoặc `Mapping`. |
| `MISSING_MANIFEST_DIGEST` | Thiếu trường `manifest_sha256` hoặc giá trị là `None`. |
| `INVALID_MANIFEST_DIGEST` | `manifest_sha256` không phải chuỗi 64 ký tự hex thường. |
| `MISSING_MANIFEST` | Thiếu trường `manifest` hoặc giá trị là `None`. |
| `INVALID_MANIFEST` | `manifest` sai kiểu hoặc không đạt kiểm tra schema/segment của `Manifest.from_dict`. |
| `MANIFEST_DIGEST_MISMATCH` | Digest tính từ `manifest` không khớp `offer["manifest_sha256"]` (kể cả khi metadata bị sửa hoặc nhầm với `manifest.sha256`). |
| `OFFER_METADATA_MISMATCH` | Trường tóm tắt `file_name` hoặc `size` trên vỏ offer lệch kiểu hoặc khác `manifest.name` / `manifest.size`. |

## Mô-đun ghi danh và ghép cặp của controller

[`ratatoss/controller/`](../../ratatoss/controller/__init__.py) hiện thực `POST /v1/devices/enroll`, `GET /v1/devices/me`, `POST /v1/pairs`, `POST /v1/pairs/claim`, `GET /v1/pairs` và `POST /v1/pairs/{pair_id}/decision`. Route hủy cặp và mọi route job, offer, lease thuộc phần tích hợp control plane.

| Giao diện | Dùng khi |
| --- | --- |
| `create_router(connect=..., pair_code_key=...)` | Gắn các route trên vào ứng dụng controller. `connect` trả kết nối SQLite controller mới cho mỗi request. `pair_code_key` dài tối thiểu 32 byte, nằm ngoài DB và giữ ổn định qua restart để dựng lại mã ghép khi phát lại request tạo cặp. |
| `authenticate(connection, authorization_headers)` | Lấy `Device` của người gọi từ đúng một header `Authorization: Bearer <token>`. Trả `None` khi thiếu, sai định dạng, không tồn tại hoặc đã thu hồi. |
| `still_valid(connection, device)` | Kiểm lại đúng token của `Device` trong giao dịch ghi hiện tại. Gọi ngay sau `BEGIN IMMEDIATE`, trước tra cứu idempotency hay ghi. Trả `False` khi token đã bị thu hồi trong lúc request chờ khóa. |
| `active_pair_id(connection, a, b)` | Kiểm hai thiết bị có cặp `ACTIVE`. Gọi trong giao dịch tạo job cho từng đích. |
| `active_peer_ids(connection, device_id)` | Liệt kê thiết bị người gọi có thể chọn làm đích. |
| `issue_enrollment_code(connection, now_ms=...)` | Cấp mã ghi danh một lần, TTL 10 phút, để quản trị chia sẻ ngoài băng. |

DB chỉ giữ SHA-256 của mã ghi danh, token và mã ghép. Mã đối chiếu sáu chữ số chỉ trả qua API đã xác thực cho hai thành viên. Bản ghi idempotency giữ kết quả đã lọc, không chứa mã ghép hay mã đối chiếu. Phát lại tạo cặp trả lại mã khi phiên còn `OPEN`, trả `409` khi đã claim và `410` khi đã hết hạn. Phát lại quyết định trả kết quả đã commit theo quyền hiện tại. Kết quả `CLAIMED` chỉ trả lại mã đối chiếu nếu phiên vẫn `CLAIMED` và còn hạn. Phiên đã hết hạn trả `410`, còn phiên đã chuyển sang trạng thái khác trả `409`. Đọc `GET /v1/pairs` để lấy trạng thái hiện tại. Thao tác ghi đọc đồng hồ sau khi có khóa `BEGIN IMMEDIATE`, nên request phải chờ khóa qua `expires_at` vẫn bị từ chối. Tạo cặp, claim và quyết định cũng kiểm lại token ngay sau khi có khóa, trước tra cứu idempotency. Token bị thu hồi trong lúc request chờ khóa nhận `401`, không ghi thay đổi và không phát lại phản hồi đã lưu. Hạn TTL giữ độ chính xác mili giây trên wire. Yêu cầu tại đúng `expires_at` bị từ chối. Ghi danh với tên chứa NUL trả `400` và giữ mã cho lần thử lại. Router giới hạn tốc độ ghi danh theo nguồn, và giới hạn claim theo cả nguồn lẫn thiết bị, với ngưỡng mặc định 10 và 20 request mỗi phút.

RX có thể gửi `measurement` trong ACK khi phản hồi `ready` có `accepts_measurement: true`. Mẫu gồm `kind`, `elapsed_ns` và `measured_at` (UTC). Controller lấy kích thước đã xác minh và định danh hai đầu từ assignment. Với Croc hiện tại, `elapsed_ns` tính từ yêu cầu file của RX đến lần ghi chunk cuối. Giá trị này dùng để xếp hạng ETA, còn budget lease dùng tốc độ hồ sơ đã khóa và năng lực còn lại của nhóm nghẽn. [Runbook §Thu thập và lưu bằng chứng](../../docs/experiments.md#thu-thập-và-lưu-bằng-chứng)

Ở #154, khi `ready` có `accepts_setup_measurement: true`, RX có thể gửi thêm `setup_ms` trong ACK cuối của phiên sau khi Croc kết thúc thành công và batch đã xác minh. Giá trị là thời gian từ mốc khởi động Croc tới `transport-ready` trên đồng hồ monotonic của đầu nhận, làm tròn lên đến mili giây. RX bỏ trường này khi thiếu mốc hoặc thiếu mẫu đường của batch đi cùng ACK cuối. Controller dùng ước lượng hồ sơ khi thiếu mẫu setup mới cho đúng cặp có hướng và loại đường. [ADR 0003, bàn giao và bằng chứng nghiệm thu](../governance/adr/0003-direct-transfer-preference.md#bàn-giao-và-bằng-chứng-nghiệm-thu) · [Croc v11.6.5, kích hoạt đường dữ liệu](https://github.com/schollz/croc/blob/v11.6.5/src/croc/croc.go#L2898-L2934)

## API loopback của Node

[app.py](../../ratatoss/app.py) phục vụ UI và API local tại `http://127.0.0.1:8765` mặc định. Khi chưa có cấu hình Node, ứng dụng chạy chế độ starter: `/api/health` trả `{"status":"ok","mode":"starter","transport_enabled":false}` và các route hành động trả `503 NODE_NOT_CONFIGURED`. Khi có [cấu hình Node](../operations/tech-stack.md#cấu-hình-node-agent), [Agent](../../ratatoss/agent.py) chạy trong vòng đời tiến trình Node, độc lập với tab trình duyệt, và `mode` là `node`.

| Phương thức và đường dẫn | Mục đích |
| --- | --- |
| `GET /`, `/style.css`, `/app.js`, `/transfer-ui.css`, `/transfer-ui.js` | Trang và tài nguyên cùng origin. CSP gồm `script-src 'self'` và `connect-src 'self'`, không có script inline. |
| `GET /api/health` | Trạng thái tiến trình và chế độ chạy. |
| `GET /api/identity` | `{"device_id","identity_code"}` của danh tính cục bộ theo [ADR 0004 mục 1](../governance/adr/0004-device-identity-discovery.md#quyết-định), có cả ở chế độ starter. Mã nhận diện dạng `RTS-XXXX-XXXX-XXXX` chỉ để nhận ra thiết bị, không cấp quyền. Không trả khóa riêng. |
| `GET /api/session` | Cấp cookie phiên `HttpOnly; SameSite=Strict` và `csrf_token` gắn với phiên đó. |
| `GET /api/state` | Ảnh chụp cho UI: thiết bị, slot RX/TX, cặp, `OfferView` và `ProgressView` theo [hướng dẫn tích hợp UI](../ui-integration.md#view-model-cho-9). Không chứa token thiết bị hay mã Croc. Mã ghép chỉ hiện cho máy mở phiên khi phiên còn `OPEN`. |
| `POST /api/enroll` | `{"enrollment_code","display_name"}`. Node ghi token vào `controller-credentials.json` quyền `0600` trong thư mục dữ liệu. |
| `POST /api/pairs`, `POST /api/pairs/claim`, `POST /api/pairs/{pair_id}/decision` | Mở phiên ghép, nhập `{"pair_code"}` của máy kia, gửi `{"decision":"CONFIRM"\|"REJECT"}` sau khi so mã đối chiếu. |
| `GET /api/device-pairing` | Ghép trực tiếp giữa hai Node theo [ADR 0004 mục 3](../governance/adr/0004-device-identity-discovery.md#quyết-định), có cả ở chế độ starter. Trả `{"session","pairs"}`. `session` gồm `role` (`opener`/`joiner`), `status` (`WAITING_PEER`, `EXCHANGING`, `CONFIRM`, `ACTIVE`, `REJECTED`, `EXPIRED`, `FAILED`, `CANCELED`), `expires_at_ms`, `local_decision` và `peer_decision`. `code` chỉ có ở máy mở phiên khi mã chưa dùng. `peer` (`display_name`, `device_id`, `identity_code`) và `digits` (sáu chữ số đối chiếu) có sau khi trao thẻ. `error` có `code` và `message`. `pairs` là kho cặp cục bộ. Không trả bí mật ghép, mã chiều về, thẻ hay khóa. Trả `503 PAIRING_UNAVAILABLE` khi bản cài thiếu Croc hoặc `ratatoss-link`. |
| `POST /api/device-pairing/open`, `POST /api/device-pairing/join` | `{"display_name"}` mở phiên và tạo mã `XXXX-XXXX-XXXX` (Crockford base32, 60 bit, TTL 10 phút). Mở lại khi mã còn hạn và chưa dùng thì trả lại đúng mã đó. `{"code","display_name"}` nhập mã của máy kia, chấp nhận chữ thường, khoảng trắng và ký tự dễ nhầm O/I/L. Mã sai, đã dùng hay hết hạn đều trả cùng lỗi `PAIRING_CODE_FAILED` trong `session.error`. |
| `POST /api/device-pairing/decision`, `POST /api/device-pairing/cancel` | `{"session":"<id>","decision":"CONFIRM"\|"REJECT"}` sau khi so sáu chữ số, và `{"session":"<id>"}` để hủy. `session` là `id` của phiên đang hiển thị; thao tác cho phiên khác trả `409 PAIRING_NOT_FOUND`. Cặp chỉ `ACTIVE` khi cả hai xác nhận trong TTL: máy mở phiên lưu cặp khi nghe xác nhận của máy kia rồi mới báo `ACTIVE`, máy nhập mã chỉ lưu khi nhận báo đó trước khi hết hạn. Máy mở phiên hết hạn hay không lưu được cặp thì báo đúng kết quả đó (`PAIRING_PEER_FAILED`). Một bên từ chối thì phiên kết thúc ở cả hai. Hủy phiên đang chờ xác nhận được tính là từ chối. |
| `POST /api/device-pairs/{device_id}/revoke` | Hủy ghép ở phía máy này. Token theo cặp mà máy này đã cấp hết hiệu lực ngay trong cùng giao dịch. Sidecar gỡ khóa quay số của thiết bị kia và đóng các phiên quay số tới nó. Node báo cho máy kia qua đường hầm bằng Bearer máy kia đã cấp (`POST /v1/pair/revoke` trên endpoint ghép), và máy kia cũng hủy ghép. Khi máy kia chưa tới được, thông báo nằm trong hàng đợi của `pair-credentials.json` và được gửi lại mỗi 60 giây; `pairs[].unpair_notice_pending` là `true` trong lúc chờ. |
| `POST /api/jobs`, `POST /api/jobs/{job_id}/cancel` | Nguồn gửi `{"path":"<tuyệt đối>","target_device_ids":[...]}`. Node chụp bản nguồn bền vững dưới một `job_id` mới rồi gọi `POST /v1/jobs` với chính ID đó làm `job_id` và `Idempotency-Key`. Khi mất kết nối, Node giữ yêu cầu và gửi lại cùng khóa. |
| `POST /api/jobs/upload` | Bộ chọn tệp gửi nội dung theo luồng với `Content-Type: application/octet-stream`, `Content-Length`, tên tệp mã hóa URL trong `X-Ratatoss-File-Name` và mảng ID đích dạng JSON trong `X-Ratatoss-Targets`. Node kiểm số byte và chỗ trống, tạo bản chụp rồi dọn tệp tạm. Phản hồi trả `job_id` và `published`. |
| `POST /api/offers/{offer_id}/relay` | `{"relay_profile":"<link>"}`. Chỉ đích gửi được, và chỉ cho đúng profile của lời mời đang mở trong `relay_proposal` của job. Node gọi `POST /v1/offers/{offer_id}/relay-consent`. UI hiện lý do và nút **Chuyển đường truyền**, rồi hộp thoại **Xác nhận chuyển** / **Tiếp tục chờ**. **Tiếp tục chờ** đóng hộp thoại, giữ lời mời và nút để xác nhận sau. Controller vẫn thử trực tiếp. Mỗi `relay_invitation_id` sinh đúng một thông báo **Cần xác nhận chuyển đường truyền**, kể cả sau khi tải lại trang. |
| `POST /api/offers/{offer_id}/decision`, `POST /api/offers/{offer_id}/withdraw` | Quyết định nhận có `decision` (`ACCEPT` hoặc `DECLINE`) và `allow_forward` (boolean). Riêng `ACCEPT` nhận thêm `advance_relay` (boolean tùy chọn, mặc định `false`). Node tải chi tiết offer, kiểm manifest bằng `verify_offer_manifest`, lưu quyết định, lựa chọn và vị trí lưu trước khi gọi controller. Node gửi `advance_relay` tới controller khi giá trị là `true`. Khi rút, Node chặn RX/TX cục bộ trước rồi mới gọi controller. |

Mọi request phải từ client loopback với `Host` khớp chính xác địa chỉ đã bind. Request có `Origin` phải khớp origin loopback. Mỗi thao tác không phải `GET` cần thêm `Origin`, cookie phiên hợp lệ và header `X-Ratatoss-CSRF` khớp phiên. Thiếu một điều kiện thì Node trả `403 Forbidden` dạng plain text trước khi chạm vào Agent. Body JSON phải đúng tập trường và tối đa 64 KiB. Body upload chịu giới hạn `transfer.max_source_bytes`, báo `413` khi vượt hoặc `507` khi thiếu chỗ trống. Lỗi API dạng JSON dùng `{"error":{"code","message"}}`.

Hai thiết bị đã ghép trước khi có token theo cặp cần hủy ghép trên cả hai máy rồi ghép lại để trao token. Migration giữ cặp cũ trong kho. Thông báo hủy ghép cần Bearer do máy kia cấp.

### Chế độ thiết bị đã ghép (#123)

**Hợp đồng chốt cho UI (#124).** Phần cài đặt nằm ở các PR tiếp theo của #123. Trước khi có, UI dựng bằng [ảnh chụp mẫu](examples/node-state-paired.json). Chế độ này bật khi Node có Croc và `ratatoss-link` nhưng không có `node.toml`. Máy gửi tự chạy controller nhúng cho job của mình; máy nhận gọi controller đó qua sidecar bằng token theo cặp và token theo job (ADR 0004 mục 4–5). UI không nhập ID, IP hay URL.

Route và view model giữ nguyên như chế độ có controller chung, trừ các điểm sau:

| Phương thức và đường dẫn | Khác biệt ở chế độ đã ghép |
| --- | --- |
| `GET /api/health` | `{"status":"ok","mode":"paired","transport_enabled":true\|false}`. `transport_enabled` là `false` khi bản cài thiếu Croc direct-only. |
| `GET /api/state` | Thêm `"mode":"paired"`. `device` gồm `device_id`, `identity_code`, `display_name`, `controller` là `"local"` (controller nhúng của máy này), `error`, slot RX/TX và `links`. `pairs` lấy từ kho cặp: `device_id`, `display_name`, `identity_code`, `state` (`ACTIVE`/`REVOKED`), `online` (`true`, `false` hoặc `null` khi chưa thử). `offers` là `OfferView` kèm `source_device_id`. `jobs` giữ nguyên dạng hiện có: `job_id`, `role` (`SOURCE`/`TARGET`), `file_name`, `state`, `consent`, `allow_forward`, `error`, `progress` (`ProgressView`); job nguồn có `targets[]` gồm `device_id`, `device_name`, `state`, `relay`, `progress`; job đích có `offer_id`, `relay_proposal` và `relay_invitation_id`. Ở job đích, `progress.connection` là `controller_offline` khi không gọi được controller của máy gửi. |
| `POST /api/device/name` | `{"display_name"}` 1–64 ký tự in được. Tên hiển thị của máy này trong thẻ ghép và offer gửi đi. Mặc định là tên máy. |
| `POST /api/jobs/upload` | Như trên. `X-Ratatoss-Targets` chỉ gồm `device_id` của cặp `ACTIVE`. Đích không phải cặp `ACTIVE` trả `409 NOT_PAIRED`. Controller nhúng tự bật khi có job đầu tiên và tự tắt khi không còn job mở hay receipt đang trong thời hạn gửi lại. |
| `POST /api/offers/{offer_id}/decision`, `/withdraw`, `/relay`, `POST /api/jobs/{job_id}/cancel` | Như trên. Node gửi lệnh tới controller của máy gửi qua sidecar. |

API ghép trả `503 PAIRING_UNAVAILABLE` khi thiếu Croc hoặc `ratatoss-link`. Tạo lượt gửi hoặc chấp nhận lượt nhận trả `503 TRANSPORT_UNAVAILABLE` khi Node thiếu tuyến direct-only. Lỗi `409 NOT_PAIRED` báo đích chưa ghép, còn `409 PAIR_REVOKED` báo cặp bị hủy giữa chừng. Khi cặp bị hủy, offer mới bị chặn, offer `PENDING` sang `REVOKED` và job đã chấp nhận vẫn chạy tiếp bằng token theo job. `GET /api/state` và các view không chứa token, mã Croc, bí mật ghép hay khóa riêng.

#### Luồng truyền nhiều Node (#129)

`GET /api/state` có thể thêm `jobs[].transfer_flow` trong chế độ `paired`. UI tiếp tục đọc `progress` và `targets[].progress` để hiện tiến độ xác minh. Trường `transfer_flow` vắng hoặc `null` khi Node chưa cung cấp được view này. [Ví dụ tổng hợp A/B/C/D](examples/node-state-transfer-flow.json) minh họa B chuyển tiếp trong lúc nhận, C vừa quay lại và một đích đã xác minh. Căn cứ phạm vi hiển thị là [ADR 0004 mục 5](../governance/adr/0004-device-identity-discovery.md#quyết-định) và [UI-05](../ui-kit/docs/SCREEN_BLUEPRINTS.md#ui-05--transfer--luồng-truyền).

| Trường | Kiểu và ý nghĩa |
| --- | --- |
| `as_of` | Mốc UTC RFC 3339 tại controller, hoặc `null` khi chưa có ảnh chụp. Các số và trạng thái dưới đây thuộc cùng ảnh chụp. |
| `strategy` | Tên chiến lược lập lịch đang áp dụng cho job, chẳng hạn `fixed` hoặc `plars`, hoặc `null`. |
| `nodes[]` | `device_id`, `display_name` có thể là `null`, `role` là `SOURCE` hoặc `TARGET`, `connection` là `online`, `offline`, `stale` hoặc `unknown`. `updated_at` là mốc quan sát cuối. `received_bytes` và `verified_bytes` đều có thể là `null`. `file_verified` là `true` khi đã có receipt, `false` khi biết chưa có, hoặc `null`. `held_batches` là danh sách chỉ số batch có trong inventory đã xác minh hoặc `null`. `forwarding_batches` là danh sách chỉ số batch mà đích đang gửi với assignment `RUNNING` còn hiệu lực hoặc `null`. `error` là mã lỗi hoặc `null`. |
| `assignments[]` | `assignment_id`, `from`, `to`, `batch_index`, `state` (`OFFERED` hoặc `RUNNING`). Hai đầu là `device_id` thuộc `nodes`. Chỉ gồm lease hiện còn hiệu lực theo ảnh chụp. |
| `links[]` | `from`, `to` là hai node của job. Mỗi hướng hiển thị mẫu mới nhất của cặp. `kind` là `lan`, `wan`, `relay` theo quan sát, hoặc `null`. `measured_at` là thời điểm RX đo xong. `goodput_bps` là số bit payload đã xác minh chia cho thời gian nhận payload. Dùng `null` cho trường chưa biết. Liên kết đã biết có thể xuất hiện khi chưa có assignment hoạt động. |
| `events[]` | Tối đa 50 sự kiện, mới nhất trước, với `event_id` ổn định cho cùng sự kiện, `at` (UTC RFC 3339), `kind`, `device_id` hoặc `null`, `batch_index` hoặc `null`, `code` hoặc `null`. Các loại ban đầu là `NODE_OFFLINE`, `NODE_ONLINE`, `INVENTORY_RECONCILED`, `BATCH_INVALIDATED`, `BATCH_VERIFIED`, `FILE_VERIFIED`. `code` là mã lý do, nếu có. |

Chỉ số batch bắt đầu từ 0 trong manifest của job. Danh sách node và assignment rỗng nghĩa là ảnh chụp không có bản ghi được phép hiển thị. Với inventory hoặc danh sách chuyển tiếp của một node, `[]` là đã quan sát và thấy rỗng, `null` là chưa có dữ liệu. `received_bytes` chỉ dùng khi có bộ đếm nhận của job, còn `verified_bytes` dựa trên batch đã kiểm hash. Node quay lại giữ tiến độ đã xác minh, trừ batch mà reconcile xác nhận đã mất hoặc hỏng. `stale` đánh dấu bản ghi từ ảnh chụp cũ. UI chỉ thể hiện chuyển động cho assignment `RUNNING` khi hai đầu `online` và ảnh chụp còn mới. Không suy loại link, goodput hoặc ETA từ trạng thái assignment.

Nguồn xem các đích của job mình. Đích chỉ thấy nguồn, chính mình và các đích đã có trong danh sách thành viên được phát cho nó. Tên của nguồn lấy từ offer hoặc cặp cục bộ. Tên đích khác chỉ lấy từ cặp cục bộ của máy đang xem, dùng `null` nếu chưa biết. Chỉ gửi thông tin inventory và tiến độ riêng của đích khác khi máy đang xem là nguồn. Assignment, tuyến và sự kiện được lọc theo cùng phạm vi nhìn thấy của job. View không chứa đường dẫn máy khác, token, mã Croc, khóa, điểm hẹn mạng hay dữ liệu giao thức thô.

### Xác nhận chuyển qua relay (ADR 0003 và 0007)

| Route controller | Hợp đồng |
| --- | --- |
| `POST /v1/offers/{offer_id}/decision` | Body `ACCEPT` nhận boolean tùy chọn `advance_relay`. Thiếu trường hoặc `false` giữ luồng xác nhận bằng nút. Với `true`, controller ghi audit và lưu đồng ý cho đúng offer, job, đích và mã profile relay chọn khi chấp nhận. Khi chưa có profile để gắn, đích xác nhận bằng nút khi có lời mời. |
| `POST /v1/offers/{offer_id}/relay-consent` | Đích của offer `ACCEPTED` trong job `OPEN` gửi `{"relay_profile":"<link>"}` với `Idempotency-Key`. Khi ghi lần đầu, controller cập nhật lời mời trong cùng giao dịch ghi, rồi kiểm lời mời của đúng đích và offer còn mở với đúng profile. Nếu không có lời mời mở, profile khác, hoặc lời mời vừa đóng vì đích nhận thêm batch qua đường trực tiếp hay hết batch còn thiếu, trả `409`. Ghi xác nhận đóng lời mời với lý do `CONFIRMED`. Thiết bị khác nhận `404`. Gửi lặp trả cùng `confirmed_at`. Kết quả `{"offer_id","job_id","relay_profile","state":"CONFIRMED","confirmed_at"}`. Xác nhận gắn với offer và profile, nên rút, hủy job hay đổi profile đều cần xác nhận mới. |
| `GET /v1/jobs/{job_id}/status` | View của đích có `relay_proposal` (`null` hoặc `{"relay_profile","reason","confirmed"}`), `relay_invitation_id` (`null` hoặc số nguyên) và `relay_confirmations`. Controller cập nhật lời mời và quyền relay ở mỗi tick lập lịch. Khi có nguồn online đủ quyền giữ batch còn thiếu và relay phù hợp, đích chưa đồng ý trước được mời ngay khi hết đường trực tiếp hoặc sau 30 giây chưa có batch mới được xác minh (`NO_PROGRESS`). Đồng ý trước còn hiệu lực được kích hoạt sau 30 giây chưa có tiến độ, với `confirmed: true` và `relay_invitation_id: null`. Cả hai ngưỡng tính từ khi đích nhận lời hoặc từ batch mới nhất đã xác minh. Đường trực tiếp đang thử hoặc truyền vẫn có thể tiếp tục. Lời mời đóng khi xác nhận, nhận thêm batch qua đường trực tiếp, hoặc khi offer, job hay profile được đề nghị hết hiệu lực. Ngưỡng báo hết đường trực tiếp trên cùng tuyến và epoch là 1 lần `DIRECT_PATH_UNAVAILABLE` hoặc 3 lỗi đường truyền liên tiếp nếu lỗi mới nhất là `TRANSPORT_TIMEOUT` hay `LEASE_EXPIRED`. Lỗi còn hiệu lực để đề nghị trong 60 giây kể từ lỗi gần nhất. View của nguồn có `relay` theo từng đích với giá trị `null`, `WAITING_CONFIRMATION` hoặc `CONFIRMED`. Chỉ đích bị ảnh hưởng thấy chi tiết. [ADR 0007](../governance/adr/0007-advance-relay-consent.md) |
| `POST /v1/assignments/{id}/fail` | Thêm mã `DIRECT_PATH_UNAVAILABLE` cho lý do quan sát ở tầng truyền. Agent ánh xạ `DIRECT_ONLY_UNSUPPORTED`, `DIRECT_PATH_LOST` và `RELAY_PAYLOAD_DETECTED` của adapter #89 sang mã này và giữ mã chi tiết trong lỗi của job. |

### Luồng Agent

1. Heartbeat 5 giây với boot ID của kho, slot trống và ID lần giao đang giữ. `reconcile_required=true` trong response mở epoch mới: Node gửi lại snapshot chưa gửi của boot này, hoặc quét đĩa để tạo snapshot mới cho từng job còn hiệu lực. Nhiều agent của cùng một Node dùng chung thiết bị, nên chỉ heartbeat đầu tiên của epoch mới nhận `reconcile_required=true`. Vì vậy mỗi agent còn so `connection_epoch` với epoch nó đã reconcile lần trước, và reconcile job của mình khi hai giá trị khác nhau. Controller cũ không gửi trường này, khi đó Node dựa vào `reconcile_required` như trước.
2. Outbox gửi theo thứ tự của kho (phát lại yêu cầu đang dở, reconcile, ACK, receipt) với `request_key` làm `Idempotency-Key`. Lỗi mạng, `429` và `5xx` giữ sự kiện để thử lại. ACK cũ bị từ chối được bỏ và inventory được công bố lại.
3. Poll assignment khi còn slot hoặc đang chạy. Node chỉ nhận RX/TX cho job đã đối chiếu trong epoch hiện tại, có consent cục bộ, cùng SHA-256 manifest, link có ngân sách và adapter. Trường hợp khác trả `fail` với `NO_SLOT` mà không mở Croc. RX giữ staging qua `begin_receive`, gọi `ready`, rồi kiểm lại lease còn lại theo đồng hồ monotonic từ lúc gửi request trước khi mở adapter. Hết ngân sách thì báo `TRANSPORT_TIMEOUT`. TX giữ slot khi assignment còn `OFFERED` và chỉ chạy khi nhận mã.
4. Assignment biến khỏi snapshot đầy đủ thì Node hủy lần truyền và bỏ staging. Sau `commit_receive`, Node gửi ACK. Khi đủ batch, Node ghép và công bố tệp ở vị trí đã chọn rồi gửi receipt.

### Controller nhúng và danh sách thành viên (#123)

Controller nhúng phục vụ HTTP trên cổng loopback do hệ điều hành cấp. `ratatoss-link` chuyển tiếp cổng đường hầm `7101` tới listener khi máy có job nguồn. Cùng một Node có thể gửi qua controller của mình và nhận qua controller của thiết bị khác. Bản cài Windows dùng Croc direct-only cho lượt đầu và chỉ dùng profile relay sau khi đích xác nhận. Ngân sách mặc định ở chế độ này dùng khi lập lịch và chưa phải số đo goodput. [ADR 0004 mục 4–5 và 7](../governance/adr/0004-device-identity-discovery.md#quyết-định)

| Lệnh phía đích | Quyền |
| --- | --- |
| `GET /v1/offers`, `GET /v1/offers/{offer_id}`, `POST /v1/offers/{offer_id}/decision` | Token theo cặp `ACTIVE`. Mỗi đích chỉ truy cập các offer của mình. |
| `POST /v1/jobs/{job_id}/credentials` | Token theo cặp của chính đích có offer `ACCEPTED`. Kết quả là `{token, roster_key, roster, member}`. `roster` là bản nguồn đã phát gần nhất. `member` là bản ghi của chính đích đang nhận gói riêng. Đích kiểm manifest và khóa đã ghim, sau đó lưu gói riêng rồi mới xác nhận. |
| `POST /v1/jobs/{job_id}/roster` | Token theo job. Lần đầu xác nhận đã lưu gói riêng. Nguồn thêm đúng một thành viên, tăng `version` và trả roster đã có `roster_tags`. Gửi lại chỉ đọc bản mới nhất, kể cả khi response của lần xác nhận trước bị mất. |
| Heartbeat, reconcile, poll assignment, ready, ACK, fail, receipt, relay consent, withdraw và status | Đích gửi `Authorization: Bearer <job-token>` và `X-Ratatoss-Job: <job_id>`. Controller kiểm token, job, trạng thái offer và vai trò trước khi tra idempotency. Poll chỉ trả assignment thuộc job trong header. Khi đích đã `VERIFIED` và có quyền chuyển tiếp, chỉ giữ các thao tác heartbeat, reconcile, poll TX, fail và status khi job còn mở. |

Nếu nguồn đã ghi receipt mà đích mất phản hồi, đích gửi lại receipt với cùng khóa idempotency, nội dung và token theo job khi còn kết nối được với controller. Nguồn đối chiếu SHA-256 token của đúng đích và chỉ trả kết quả receipt đã ghi. Trong 20 giây kể từ lúc ghi receipt, nguồn giữ đường kết nối qua sidecar để trả lại kết quả, kể cả khi job đã đóng hoặc Node nguồn khởi động lại trong khoảng đó. Quyền truyền và các route khác theo job hết hiệu lực theo vòng đời của job. Đích giữ receipt trong outbox khi lỗi kết nối và chỉ xác nhận đã gửi sau khi nhận phản hồi thành công.

Bản ghi thành viên gồm `device_id`, `listen_public_key`, `dial_public_key`, `derp_home_region` và `token_sha256`. Roster gồm `job_id`, `manifest_sha256`, `cancel_commitment`, `source_device_id`, `version`, `members` và, khi đã phát cho các đích, `roster_tags`. Nguồn bắt đầu ở phiên bản 1 với chính mình. Nguồn chỉ thêm đích sau xác nhận và giữ nguyên bản ghi đã phát.

Đầu vào HMAC là JSON của roster bỏ trường `roster_tags`, mã hóa UTF-8, không khoảng trắng hoặc xuống dòng. Sắp xếp khóa của mọi object theo thứ tự từ điển và sắp xếp `members` theo `device_id` tăng dần. Mỗi thẻ là HMAC-SHA256 dạng hex chữ thường với khóa là 32 byte giải mã từ `roster_key` của đích đó. `token_sha256` và `cancel_commitment` tính SHA-256 trên 32 byte giải mã từ chuỗi hex tương ứng. Các trường của roster chỉ dùng ASCII và số nguyên. Đích từ chối bản có tag sai, phiên bản không tăng hoặc thay bản ghi đã biết. Một response giống hệt bản đã lưu được coi là đã cập nhật.

Token và khóa riêng trong gói này đi qua đường hầm tới đích của job. Nguồn giữ Bearer của đích trong gói chờ giao và xóa khi xử lý xác nhận. Đích giữ token đã nhận trong kho riêng. Thu hồi cặp dừng quyền cấp cặp, còn quyền theo job được kiểm riêng. Điều phối dự phòng và chuyển tiếp roster giữa các anchor theo ADR 0005 thuộc phần tiếp theo của #98.

## Kiểm thử HTTP của control plane

`create_control_app` gắn các route job, offer, thu hồi cặp, heartbeat, reconcile, assignment và receipt. Hàm nhận một `ControllerRuntime` cùng hai hàm tra cứu danh tính và cặp đang hoạt động. Tra danh tính cho các thao tác ghi diễn ra sau khi giữ khóa SQLite, trước khi tra khóa idempotency. App chạy bộ lập lịch định kỳ mỗi giây và hủy lease cũ lúc khởi động.

`python -m unittest discover -s tests -p test_control_state.py -v` chạy kiểm thử controller với SQLite tạm và yêu cầu HTTP thật qua Uvicorn trên loopback. Ca HTTP dùng danh tính tổng hợp trong SQLite. Các ca kiểm tra cả response lẫn DB cho khóa JSON lặp, quyền xem offer, phát lại yêu cầu, thu hồi token khi chờ khóa, mã Croc theo vai trò, ACK và receipt. [Mô-đun HTTP](../../ratatoss/controller/control_api.py) · [Cấu hình topology](../operations/tech-stack.md#topology-và-ngân-sách-lease-của-controller)

### Chạy controller qua HTTPS

`ratatoss controller serve` nhận DB cục bộ, cấu hình topology TOML, tệp khóa ghép và cặp chứng thư/khóa TLS.

```text
ratatoss controller serve --db /absolute/controller.sqlite3 --config ./controller.toml --pair-key-file ./pair-key.hex --ssl-certfile ./cert.pem --ssl-keyfile ./tls-key.pem
ratatoss controller issue-enrollment --db /absolute/controller.sqlite3
```

Có thể thay `--db` bằng `RATATOSS_CONTROLLER_DB`. Server mặc định dùng `127.0.0.1:9443`. Với LAN, đặt `--host` và `--port` phù hợp rồi dùng chứng thư có tên mà Node sẽ truy cập. Chạy một tiến trình controller cho mỗi DB vì mã Croc của lease đang chạy nằm trong bộ nhớ tiến trình.

Tệp `--pair-key-file` chứa 32 byte ngẫu nhiên dưới dạng 64 ký tự hex thường. Giới hạn quyền đọc tệp và giữ cùng khóa qua các lần khởi động. Lệnh cấp mã ghi danh in một mã dùng một lần, có hạn 10 phút, để quản trị gửi ngoài băng. DB chỉ lưu SHA-256 của mã.

### Bằng chứng HTTP và SQLite cho R1.2

Ca `test_enroll_pair_and_deliver_job_through_production_routes` dùng hai thiết bị thử và một batch 1 byte. Kết quả dưới đây đã lược định danh và mã phiên.

| Mốc HTTP | Kết quả và trạng thái |
| --- | --- |
| Cấp mã qua CLI rồi ghi danh | `201`, mã dùng một lần được đánh dấu đã tiêu thụ |
| Tạo job trước khi hai bên ghép | `404` |
| Hai bên xác nhận cặp | `200 ACTIVE` |
| Tạo job, đích chưa quyết định | `201 PENDING`, bộ lập lịch chưa cấp lần giao |
| Đích chấp nhận, hai bên heartbeat và reconcile | `200`, SQLite cấp một lease cho batch còn thiếu |
| Đích gọi `ready`, nguồn poll | `200 RUNNING`, hai đầu nhận cùng mã phiên |
| Đích báo ACK và receipt | `200 ACKED` rồi `200`, job `COMPLETE` với 1 byte đã xác minh |

Ca kiểm tra bộ điều phối dùng HTTP loopback và mô phỏng báo cáo của Node. Ca chạy CLI qua HTTPS trên macOS dùng chứng thư tin cậy trong client thử, nhận `201` khi ghi danh và `200` khi truy vấn offer bằng token đã cấp.

Ca ACK muộn cho thấy lease cũ giữ `EXPIRED` và lần giao thay thế vẫn `OFFERED` ngay sau ACK. Nếu đích gọi `ready` trước lượt lập lịch kế tiếp, controller kiểm lại inventory, hủy lần giao thay thế và trả `409` mà không cấp mã Croc.
