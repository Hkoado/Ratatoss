# Ngăn xếp và cấu hình Ratatoss

## Starter và đích MVP

| Thành phần | Khai báo hoặc trạng thái starter | Runtime kiểm kê trên Windows 11 x64 | Đích MVP |
|---|---|---|---|
| Python | `>=3.11` | CPython 3.14.2 | Khóa interpreter và bộ phụ thuộc theo từng gói phát hành, kiểm tra bản tối thiểu và các nền tảng được hỗ trợ |
| Build | `setuptools>=68`, `setuptools.build_meta` | setuptools 80.9.0 | Build wheel và cài thử trên máy sạch |
| UI/API | FastAPI `>=0.111,<1`, Uvicorn `>=0.29,<1`, HTML/CSS tĩnh | FastAPI 0.111.0, Uvicorn 0.29.0, Starlette 0.37.2, Pydantic 2.12.5, AnyIO 4.13.0, h11 0.16.0 | UI loopback trên mỗi node. Agent chạy độc lập với vòng đời tab. Controller HTTPS với JSON UTF-8 tại `/v1` |
| Lưu trữ | Manifest/hash SHA-256 qua CLI. Bootstrap SQLite cho Node và controller | SQLite 3.50.4 qua `sqlite3` | SQLite >=3.38.0, có bảng STRICT và hàm JSON. Hai DB riêng cho node/controller trên ổ đĩa cục bộ. WAL, foreign keys mỗi connection, synchronous FULL, busy timeout và một scheduler MVP |
| Truyền | `TransportAdapter` chỉ là Python Protocol | `shutil.which("croc")` không thấy binary trên PATH | Croc upstream v11.6.5 theo [runbook](croc-adapter-runbook.md) |

Phiên bản dự án trong [pyproject.toml](../../pyproject.toml) là 0.1.0. Các phiên bản đo được là ảnh chụp môi trường, còn dải phụ thuộc là điều kiện cài đặt. Để tái lập, chạy `python -VV` và `python -c "import sqlite3; print(sqlite3.sqlite_version)"`, rồi ghi phiên bản package từ `python -m pip show fastapi uvicorn setuptools starlette pydantic anyio h11` trong đúng interpreter của thử nghiệm. Đã thử tạo bảng STRICT và gọi json_valid trên SQLite 3.50.4. Khi kiểm tra bản đóng gói, phải xác nhận cả hai tính năng. SQLite hỗ trợ riêng bảng STRICT từ 3.37.0. Bộ schema yêu cầu SQLite 3.38.0 trở lên và các hàm JSON phải sẵn có, theo [hướng dẫn DB](../db/README.md). Xem [STRICT](https://sqlite.org/stricttables.html), [hàm JSON](https://sqlite.org/json1.html), [pragma SQLite](https://www.sqlite.org/pragma.html) và [đặc tả lưu trữ](../../docs/storage-and-recovery.md).

## Cấu hình đang dùng

| Biến | Tùy chọn CLI và mặc định |
|---|---|
| `RATATOSS_NODE_PORT` | `serve --port` ưu tiên hơn biến môi trường. Miền 1–65535, mặc định 8765. Lệnh mặc định và `serve` bind `127.0.0.1` và tắt proxy headers. |
| `RATATOSS_NODE_DATA_DIR` | `serve --data-dir` hoặc `init node --data-dir` ưu tiên hơn biến. Giá trị tuyệt đối; biến trống dùng mặc định theo tài khoản. Mặc định là `%LOCALAPPDATA%\Ratatoss` (hoặc `~/AppData/Local/Ratatoss`), `~/Library/Application Support/Ratatoss` trên macOS, và `$XDG_DATA_HOME/ratatoss` hoặc `~/.local/share/ratatoss` ở hệ khác. |
| `RATATOSS_CONTROLLER_DB` | `init controller --db` ưu tiên hơn biến. Cần chỉ định đường dẫn DB tuyệt đối trên ổ cục bộ. |

`serve` và `init node` mở hoặc tạo `node.sqlite3` trong thư mục dữ liệu Node. `init controller` mở hoặc tạo DB ở đường dẫn cung cấp. Mở lại giữ dữ liệu hiện có. Runtime từ chối đường dẫn UNC. Người vận hành cần xác nhận ổ ánh xạ hoặc mount thực sự nằm trên filesystem cục bộ. SQLite quản lý WAL, foreign keys, synchronous FULL và busy timeout 5000 ms. Bootstrap lưu `application_id` theo vai trò và `user_version=1` cùng giao dịch với DDL chuẩn tương ứng. CLI từ chối DB sai vai trò, sai phiên bản hoặc có schema chưa nhận diện. DB tự tạo bằng chạy DDL trực tiếp chưa có dấu nhận diện, dành cho kiểm tra DDL độc lập. Runtime có thể khởi tạo lại một DB trống sau lỗi bootstrap. [DDL](../db/README.md) · [Lưu trữ và phục hồi §SQLite và thứ tự commit](../../docs/storage-and-recovery.md#sqlite-và-thứ-tự-commit)

Điểm mở phát triển từ mã nguồn đọc DDL trong `spec/db/`. Wheel chứa bản sao byte của chính hai tệp đó. Hai lệnh `init` chuẩn bị schema cho công việc Store và Control. [Mã bootstrap](../../ratatoss/database.py) · [Build](../../setup.py)

## Hợp đồng cấu hình MVP đề xuất

Tiến trình đọc biến trực tiếp từ môi trường. [.env.example](../../.env.example) liệt kê biến đang dùng và các biến đề xuất cho MVP. Giữ token, mã ghi danh, mã ghép, mật khẩu relay và mã Croc trong kho bí mật hoặc tệp hạn chế quyền đọc.

| Biến đề xuất | Kiểu và giá trị khởi điểm | Cách áp dụng |
|---|---|---|
| `RATATOSS_NODE_PORT` | Số nguyên 1–65535, 8765 | UI vẫn bind loopback. Khi có loader, CLI ưu tiên hơn biến môi trường |
| `RATATOSS_NODE_DATA_DIR` | Đường dẫn tuyệt đối, trống để dùng thư mục ứng dụng riêng của tài khoản | DB node, đối tượng và staging. RX staging cùng filesystem với kho batch. Kiểm tra quyền trước khi mở worker |
| `RATATOSS_CONTROLLER_URL` | URL gốc HTTPS, trống khi chưa cấu hình | Agent nối `/v1`; xác minh tên máy và chuỗi CA, cấm thông tin xác thực trong URL |
| `RATATOSS_CONTROLLER_DB` | Đường dẫn DB tuyệt đối, trống khi chưa cấu hình | Chỉ dùng khi chạy controller, DB riêng trên filesystem cục bộ |
| `RATATOSS_CROC_EXE` | Binary tuyệt đối, trống khi transport chưa cấu hình | Chỉ bật sau khi kiểm tra pin, digest và quyền sở hữu |
| `RATATOSS_CROC_VERSION` | Chuỗi pin `11.6.5` | So sánh với phiên bản executable báo trên mỗi máy |
| `RATATOSS_RELAY_PROFILE` | ID cấu hình allowlist, trống khi chưa cấu hình | Khớp profile controller cấp. Kho bí mật và endpoint được cấu hình cục bộ theo profile đã duyệt |
| `RATATOSS_PIECE_BYTES`, `RATATOSS_BATCH_BYTES` | `4194304`, `67108864` | Số nguyên dương, batch chia hết cho piece. 32/64/128 MiB là ma trận đo cổng 0 |
| `RATATOSS_ENROLLMENT_TTL_S`, `RATATOSS_PAIR_TTL_S`, `RATATOSS_OFFER_TTL_S` | `600`, `600`, `86400` | Controller tính từ lúc phát mã ghi danh, mở phiên ghép và commit offer tương ứng |
| `RATATOSS_HEARTBEAT_S`, `RATATOSS_OFFLINE_AFTER_S`, `RATATOSS_ASSIGNMENT_POLL_S` | `5`, `20`, `1` | Poll khi có slot hoặc đang chạy. Đổi boot hoặc trở lại sau offline yêu cầu reconcile |
| `RATATOSS_PREPARE_LEASE_S`, `RATATOSS_RUN_LEASE_S` | `30`, `180` | Hạn chạy bắt đầu sau ready hợp lệ. Ready lặp giữ nguyên hạn |
| `RATATOSS_CROC_TIMEOUT_S` | Số giây dương, khởi điểm đề xuất `180` | Deadline monotonic sớm hơn giữa giới hạn adapter và phần lease còn lại |
| `RATATOSS_RX_SLOTS`, `RATATOSS_TX_SLOTS` | Số nguyên không âm, khởi điểm demo `1`, `1` | Hai ngân sách riêng. Số 0 vô hiệu hóa hướng tương ứng |

Khi triển khai loader, kiểm tra kiểu, miền giá trị, quan hệ giữa các timeout và điều kiện đường dẫn lúc khởi động. Chỉ bật role đã có đủ cấu hình hợp lệ. Giới hạn upload, kích thước manifest, dung lượng staging và ngân sách disk/CPU/đường truyền dùng profile của bản đóng gói và phải được chốt trước ca đo. Mặc định tắt nhân bản dự phòng và SafeExit. Các giá trị 30/180 giây và timeout adapter cần hiệu chỉnh bằng số đo, theo [giao thức](../../docs/control-protocol.md) và [kế hoạch](../../plan/ASTRA_PLAN.md).

## Cấu hình Node Agent

`ratatoss serve --config node.toml` bật Agent. Không có `--config` thì Node đọc `RATATOSS_NODE_CONFIG`, rồi `node.toml` trong thư mục dữ liệu. Không có tệp nào thì Node chạy chế độ starter. Đường dẫn tương đối tính từ thư mục chứa TOML. Tên link phải trùng link trong cấu hình controller, vì assignment mang tên link ở `relay_profile`.

Theo [ADR 0003](../governance/adr/0003-direct-transfer-preference.md#xác-nhận-khi-chuyển-qua-relay), mọi link được coi là có thể chở dữ liệu tệp qua relay, trừ link khai `direct_only = true` với `transport = "derp"`, dùng Croc chỉ truyền trực tiếp của [#89](../../packaging/croc-direct/README.md). Node chỉ mở RX trên link relay khi chính đích đã xác nhận chuyển đường truyền cho job đó. Kiểm này chạy trước khi dựng adapter cho link. `password_file` bắt buộc với `transport = "relay"`, còn với `derp` hoặc `auto` thì có thể bỏ để dùng mật khẩu mặc định của điểm ghép công cộng.

Các tệp `node.toml` từ phiên bản trước có thể giữ khóa `relay` cho địa chỉ link. Khi khai địa chỉ, chọn một trong hai khóa `endpoint` hoặc `relay`. Link dùng cấu hình cũ tiếp tục yêu cầu đích xác nhận trước khi nhận qua relay.

```toml
[controller]
url = "https://controller.lab:9443"   # HTTPS, không có thông tin xác thực hay đường dẫn
ca_file = "ratatoss-ca.pem"            # Bỏ trống để dùng kho CA của hệ điều hành
display_name = "Node B"

[transfer]
rx_slots = 1
tx_slots = 1                           # 0 tắt hướng tương ứng
download_dir = "D:\\Ratatoss\\Nhan"    # Mặc định là thư mục Downloads của tài khoản
max_source_bytes = 68719476736

[croc]
executable = "C:\\Program Files\\Ratatoss\\croc.exe"
direct_only_executable = "C:\\Program Files\\Ratatoss\\croc-direct.exe"

[links.lab-lan]
endpoint = "192.168.1.10:9009"         # Relay croc của lab
password_file = "relay-lab-lan.pass"   # Tệp chỉ tài khoản chạy Node đọc được
min_goodput_bps = 8000000
setup_ms = 2200
verify_commit_ms = 400
margin_ms = 500
adapter_timeout_ms = 180000

[links.wan-direct]
endpoint = "1.getcroc.com:9009"        # Điểm ghép phiên, không chở dữ liệu tệp
transport = "derp"
direct_only = true                     # Cần Croc của packaging/croc-direct ở cả hai đầu
min_goodput_bps = 20000000
setup_ms = 30000
verify_commit_ms = 400
margin_ms = 500
adapter_timeout_ms = 180000
```

Trong bộ cài Windows, có thể bỏ `croc.executable` để launcher dùng Croc upstream đi kèm cho relay, và bỏ `croc.direct_only_executable` để link direct-only dùng `croc-direct.exe` đi kèm. Khi chạy ngoài bộ cài, Node dùng cả hai loại link cần khai thêm `croc.direct_only_executable` trỏ đến binary đã vá. Đường dẫn đã khai trong cấu hình luôn được ưu tiên hơn binary đi kèm. Với Node chỉ có link direct-only, cấu hình cũ trỏ `croc.executable` đến binary đã vá vẫn dùng đúng đường dẫn đó. Lệnh CLI chạy từ mã nguồn cần khai báo đường dẫn tuyệt đối của executable khi có link. Agent dùng ngân sách của link để kiểm lease còn lại ngay trước khi mở Croc, cùng cách tính với [preflight lease](../../ratatoss/lease_profile.py). Adapter Croc được dựng khi link được dùng lần đầu và tự kiểm binary ghim. Token thiết bị nằm trong `controller-credentials.json` quyền `0600` cạnh `node.sqlite3`. UI không bao giờ nhận token, mật khẩu relay hay mã Croc.

## Topology và ngân sách lease của controller

Cấu hình TOML của controller khai báo tuyến theo UUID thiết bị, giới hạn tổng số phiên và số phiên đồng thời trên mỗi link. Một link cũng là ID relay profile mà Node nhận trong assignment. Mỗi chiều cần được khai báo riêng. Ví dụ dùng hồ sơ 64 MiB của cổng 0 cho Windows loopback. Đường dẫn benchmark được tính từ thư mục chứa TOML.

```toml
max_sessions = 2

[links.lab-windows-loopback]
max_sessions = 2
benchmark = { path = "../../bench/artifacts/r02/batch-profiles.json", profile = "64" }

[[routes]]
source = "a0000000-0000-4000-8000-000000000001"
target = "b0000000-0000-4000-8000-000000000002"
link = "lab-windows-loopback"
```

Mọi link là relay theo mặc định. Bộ lập lịch chỉ cấp lượt relay cho đích đã gọi `POST /v1/offers/{offer_id}/relay-consent`. `GET /v1/devices/me/assignments` ẩn lượt relay chưa được xác nhận và `ready` trả `409` cho lượt đó. Khai `direct_only = true` trên link mà cả hai Node dùng profile chỉ truyền trực tiếp. Một route có thể thêm `relay_link = "<link relay>"` làm đường dự phòng cho cùng cặp. `relay_link` không được trỏ tới link `direct_only`. Schema controller 2 thêm bảng `relay_consents`, DB phiên bản 1 được nâng cấp khi mở.

Trong cùng job, cặp thiết bị, profile và epoch kết nối của cả hai đầu, thời gian chờ mặc định đề xuất trước khi thử lại trực tiếp là 5, 15 và 60 giây sau 1, 2 và từ 3 lỗi đường truyền liên tiếp nếu lỗi mới nhất là `DIRECT_PATH_UNAVAILABLE`. Khi một đích không có batch nào đang nhận và mọi nguồn gửi được cho đích đó đều đang nghỉ, khoảng nghỉ sau `DIRECT_PATH_UNAVAILABLE` được rút xuống tối đa 15 giây để đích không ngồi chờ. Profile relay chưa được đích xác nhận không tính là một nguồn. Các mốc này chưa được xác nhận bằng benchmark mạng thật. Nếu lỗi mới nhất là `TRANSPORT_TIMEOUT` hoặc `LEASE_EXPIRED`, cần 3 lỗi đường truyền liên tiếp để tạm dừng 60 giây. Hết dung lượng, hết slot hoặc sai hash không kích hoạt chuyển tuyến. Khi một đầu có epoch kết nối mới, bộ lập lịch chỉ xét lỗi thuộc epoch hiện tại, và thiết bị phải đối chiếu kho trước khi nhận lượt mới. Với mỗi batch còn thiếu, controller chỉ xét nguồn trong lịch đang online, đã đối chiếu và có batch cùng quyền gửi. Đích vẫn có thể xác nhận profile relay đang được đề nghị trong khi controller thử lại đường trực tiếp. [ADR 0003, Xác nhận khi chuyển qua relay](../governance/adr/0003-direct-transfer-preference.md#xác-nhận-khi-chuyển-qua-relay) · [Hợp đồng API](../api/README.md#xác-nhận-chuyển-qua-relay-adr-0003)

Thay UUID trong ví dụ bằng ID thiết bị đã ghi danh. Có thể dùng bảng `budget` thay `benchmark` trên một link với sáu trường `min_goodput_bps`, `setup_budget_ms`, `verify_commit_ms`, `margin_ms`, `lease_ms` và `adapter_timeout_ms`. Bộ lập lịch chỉ giữ slot trên link có ngân sách đủ cho batch. Controller kiểm lại ngân sách khi nhận `ready` và trả `409` nếu cấu hình hiện tại thiếu ngân sách hoặc batch vượt thời gian khả dụng. Dùng số đo phù hợp với tuyến đang chạy. [Hồ sơ ngân sách R0.2](../../bench/artifacts/r02/batch-profiles.json)

`lan_peers` ở cấp gốc nhận hai UUID theo thứ tự B, C khi đã đo liên kết LAN. Bộ lập lịch chờ chặng tới peer ưu tiên khi chặng này đang có lease sống hoặc có thể cấp ngay. Khi thiếu slot hoặc ngân sách, bộ lập lịch thử nguồn khác đã cấu hình. Bảng `fallbacks` ánh xạ UUID đích tới danh sách UUID nguồn theo thứ tự ưu tiên. Mỗi nguồn dự phòng cần có tuyến tới đích. Hai giới hạn tùy chọn `max_manifest_bytes` và `max_targets` mặc định lần lượt là 4 MiB cho thân yêu cầu tạo job và 32 thiết bị đích.

### Cấu hình lịch động PLARS

Bản cài có link trực tiếp tự bật PLARS khi thiếu `embedded-plars.toml`. Cấu hình lỗi chuyển về lịch cố định. Lịch mặc định dùng goodput an toàn theo link và mốc mở Croc 8,52 giây đo trong #153. Mẫu đã xác minh trong 15 phút gần nhất cập nhật loại đường và goodput đúng chiều. Khi một tuyến LAN đo được nhanh hơn đường ngoài tới cùng đích, PLARS ưu tiên chuyển tiếp từ peer đã cho phép chia sẻ.

Tệp `embedded-plars.toml` chỉ dùng khi cần khóa cấu hình cho ca đo. Khóa tùy chọn `adaptive_sessions` bật phiên nhiều batch và ưu tiên chuyển tiếp theo số đo. Mặc định khóa này bật với `swarm` và tắt với `direct`, `gateway`. Hai chế độ cố định không được bật khóa này, vì ưu tiên chuyển tiếp sẽ chuyển việc từ nguồn sang peer và làm sai mốc so sánh. [Tệp mẫu](embedded-plars.example.toml)

Khi hai Node hỗ trợ phiên nhiều batch, PLARS xếp hạng mỗi tuyến theo ETA của cả dãy batch còn thiếu liền kề mà nguồn đó chở được, rồi giữ cả dãy cho đích được chọn. Nhờ vậy, một batch cuối ngắn không kéo cả tệp sang nguồn chậm, và một đích nhận phần còn thiếu trong một phiên. Job được cấp lâu nhất được xét trước, nên lượt nhả tới được job đang chờ. Node có thể ghi và ACK các batch đầu ngay sau khi kiểm SHA-256 và xác nhận chính sách đường truyền của batch. Batch cuối chờ kết quả phiên trước khi công bố tệp. Nếu một lượt nhiều batch thiếu dung lượng staging, controller chuyển sang cấp từng batch cho tuyến đó đến hết job.

Thứ tự gửi nhằm rút ngắn thời gian tới lúc các đích nhận xong. Chia đều đường lên của máy gốc làm mọi đích xong muộn hơn, nên máy gốc gửi trọn cho từng đích sau một lượt mở đầu ngắn:

| Quy tắc | Cách hoạt động | Giá trị đề xuất |
|---|---|---|
| Lượt mở đầu | Khi còn đích chưa có batch, còn lời mời chưa trả lời trong 60 giây đầu, hoặc job khác của máy gốc có đích đang chờ batch đầu, mỗi lượt của máy gốc bị giới hạn. Đích mở đầu sau nhận từ cuối tệp để phần còn thiếu liền một dãy | 4 batch |
| Thứ tự đích | Đích chỉ còn thiếu tối đa một lượt mở đầu đi trước, rồi tới đích có thể chuyển tiếp cho nhiều đích khác nhất, rồi tới đích chờ quá `starvation_ms` | |
| Gửi chéo | Máy gốc để lại cho peer những batch peer đã có hoặc đang nhận, nếu cặp peer và đích đã truyền được và không chậm hơn máy gốc quá mức | 2 lần |
| Relay đã được đích đồng ý | Relay chở batch thiếu ngay khi mọi cặp trực tiếp còn batch đó đều có phiên gần nhất hỏng vì đường truyền. Mỗi đích có tối đa một phiên relay và phiên này ngắn. Slot còn lại của hai đầu tiếp tục thử đường trực tiếp. Cặp trực tiếp giao được batch thì relay thôi nhận batch mới | 4 batch, hoặc 30 giây theo tốc độ relay đo được nếu nhiều hơn, tối đa 16 batch |
| Mở sẵn phiên | Mỗi chiều có một phiên đang truyền. Slot thứ hai chỉ mở phiên kế tiếp khi phiên hiện tại sắp xong | 15 giây |
| Đích chậm | Sau thời hạn, nếu nguồn đã đạt tốc độ cao hơn hẳn với đích khác, nguồn mở phiên thứ hai cho đích khác. Phiên chậm vẫn chạy tiếp. Nếu chưa có số đo để so, nguồn mở một lượt ngắn để đo | 45 giây, 2 lần |
| Cặp hỏng | Cặp direct có phiên gần nhất mất đường, quá giờ hoặc hết lease mà không giao được batch nào sẽ nhường nguồn direct khác đang rảnh và có batch đích thiếu. Khi không có nguồn nào khác, cặp được thử lại sau nhịp nghỉ | 1 batch |

Một batch được xác nhận hoặc kết nối mới của một trong hai máy đưa cặp hỏng về ưu tiên bình thường. Thiếu chỗ, mất quyền, sai hash và kết quả của phiên relay không làm đổi trạng thái này. Cặp hỏng không được tính là chuyển tiếp được, và không giữ các đích khác ở lượt ngắn. Node báo hai slot mỗi chiều, controller quyết định khi nào dùng slot thứ hai. Node bản cũ báo một slot vẫn chạy từng phiên. Giới hạn được tính trước khi xếp hạng, nên ETA, phần giữ chỗ và lượt thực cấp dùng cùng một dãy. `starvation_ms` so với thời gian từ lúc đích nhận lời hoặc nhận thêm batch gần nhất. Lượt cấp hỏng, ACK lặp và reconcile không đặt lại mốc này. Các giá trị trong bảng được chọn bằng mô phỏng trong #180, chưa đo trên máy thật.

Thêm bảng `[plars]` để bật lịch động. Các cấu hình controller đang dùng lịch cố định giữ nguyên cách khai báo. Nhập các giá trị đã đo hoặc đã khóa cho ca thử trong `alpha`, `tolerance_ms`, `starvation_ms`, `cooldown_ms`, `min_gain_ms` và `min_gain_permille`. Đặt đường dẫn `decision_log` tới tệp JSONL trong thư mục có quyền ghi. Đường dẫn tương đối tính từ tệp TOML. Mọi link đã dùng trong một tuyến PLARS cần ngân sách lease.

- `[plars.bottlenecks]` ánh xạ tên nhóm nghẽn tới dung lượng bps. Ví dụ, cấu hình hai tuyến chung uplink bằng cách đặt `resources = ["a-uplink"]` trên cả hai tuyến và khóa dung lượng tại khóa `a-uplink`. Dùng `wan = true` để tính chi phí WAN khi xếp hạng. Với `relay_link`, khai báo riêng `relay_resources` và `relay_wan`. Link relay mặc định được tính là WAN. Giá trị đặt chỗ băng thông dùng trong xếp lịch và được tính chung giữa các job.
- `mode` nhận `direct`, `gateway`, `swarm` hoặc `auto`. Direct ưu tiên phân công từ máy nguồn. Gateway thêm một peer đã consent chuyển tiếp vào tập nguồn ưu tiên. Swarm xét mọi peer đủ điều kiện. Mọi chế độ vẫn áp dụng ADR 0003. Khi nguồn ưu tiên hết đường trực tiếp khả thi, controller thử đường trực tiếp từ peer đủ quyền đã xác minh batch trước khi dùng relay, và ghi lượt phân công này vào `mode_decision.direct_path_overrides`. Auto sử dụng Swarm khi chưa chọn được chính sách từ dữ liệu, và yêu cầu `min_samples` là số mẫu setup và goodput tối thiểu cho từng tuyến được xét. Auto so thời điểm hoàn tất trên cùng ngân sách còn trống và dùng hysteresis khi đổi chính sách. Job đang có lease giữ chế độ. Job khác có thể dự báo bằng phần tài nguyên còn trống, đồng thời coi các đặt chỗ đang hoạt động là bận trong suốt dự báo.
- Khi Auto giữ Direct hoặc Gateway mà các tuyến trong chế độ đã chọn không thể giao một batch, controller có thể dùng relay từ peer ngoài chế độ nếu không còn đường trực tiếp khả thi và đích đã xác nhận đúng profile relay. Quyết định cho batch được ghi trong `mode_decision.relay_path_fallbacks`. Auto vẫn giữ chế độ và áp dụng cùng quy tắc khi dự báo.
- `samples = { path = "...", sha256 = "..." }` khóa tệp mẫu ngoài theo SHA-256 của nội dung UTF-8 đã chuẩn hóa LF. Tệp JSON có `schema` là `ratatoss.plars.byte-markers/v1` và mảng `samples` sắp theo thứ tự quan sát. Mỗi hàng khai báo `source_id`, `target_id`, `path_kind`, `verified`, `payload_bytes`, `start_ms`, `first_byte_ms` và `last_byte_ms`. Mỗi hàng dùng một đồng hồ monotonic. Đặt trường thời gian thiếu là `null`. Dùng mẫu đúng chiều, đúng profile và ghi pin Croc, topology, mức tải cùng hồ sơ thử. `direct` và `relay` dùng EWMA riêng. Nếu thiếu số đo, ETA lấy cấu hình khóa làm đầu vào. Mốc tiến độ và thoát tiến trình của Croc trong hồ sơ #102 là mốc thay thế, còn ACK báo hash payload sau commit. Tệp mẫu cho Auto cần mốc byte đầu và byte cuối theo định nghĩa runbook.

JSONL ghi snapshot, ngân sách, lý do bỏ tuyến, chế độ, cooldown và các lượt phân công đã commit. ETA dùng giới hạn còn lại của từng lease làm mốc dự kiến giải phóng tải và xét slot, ngân sách còn trống cho các batch chưa cấp. Đích có batch thiếu chưa tìm được đường dự kiến được ghi trong `unknown_eta_targets`. Log ghi dấu thời gian nhận receipt lưu trong controller. Tổng byte trong quyết định là kích thước payload dự kiến cấp, dùng để phân tích lịch. Đo byte nguồn thực gửi, byte mạng và makespan qua runner với cấu hình và binary đã khóa. Hồ sơ preflight còn thiếu dung lượng WAN chung và LAN hai máy. [Brief §4](../../docs/source/Ratatoss_Project_Brief_v1.3.md#4-thuật-toán-trọng-tâm-plars) · [Kế hoạch PLARS](../../plan/ASTRA_PLAN.md#plars-cơ-bản) · [ADR 0003](../governance/adr/0003-direct-transfer-preference.md) · [Runbook Cổng 2](../../docs/experiments.md#cổng-2--so-sánh) · [Preflight R2.1](../../bench/artifacts/r21-preflight/readiness.json).
