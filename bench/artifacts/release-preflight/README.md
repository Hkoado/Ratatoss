# Readiness phát hành Windows (#105)

Hồ sơ đầu vào của [#13](https://github.com/Hkoado/Ratatoss/issues/13). Workflow [Issue readiness](../../../.github/issue-readiness.json) đọc [`readiness.json`](readiness.json) và chỉ mở #13 khi cả hai phép kiểm `clean-windows-11-x64` và `installer-candidate` có `pass` kèm `evidence` khớp SHA-256. Khung ghi chú phát hành nằm ở [spec/operations/release-notes-template.md](../../../spec/operations/release-notes-template.md).

## Trạng thái

| Phép kiểm | Trạng thái | Còn thiếu |
| --- | --- | --- |
| `clean-windows-11-x64` | `pass` | Windows 11 Pro x64 23H2 build 22631.6199, bản Ratatoss cài mới tách biệt và có khôi phục bản cũ. Xem [environment-2026-12-01.json](environment-2026-12-01.json) |
| `installer-candidate` | `pass` | 6 ca đạt với installer `73b3e86e…30f3`. Ca offline bỏ theo quyết định của chủ dự án. Xem [Ca nghiệm thu](#ca-nghiệm-thu--2026-12-01) |

**Quyết định của chủ dự án ngày 2026-12-01:** môi trường nghiệm thu không cần máy Windows sạch hoàn toàn, chỉ cần một bản Ratatoss cài mới và tách biệt với bản đang có trên máy. Bỏ ca offline. Hai điều kiện dưới đây được áp dụng theo quyết định này.

## Ứng viên đã build

Build ngày 2026-12-01 từ commit `41e3a36` của nhánh PR này (`main` ở `150af5e` cộng công tắc bật/tắt trong Ratatoss Terminal), theo [recipe bộ cài](../../../packaging/windows/README.md#build). Manifest đầy đủ: [candidate-41e3a36.manifest.json](candidate-41e3a36.manifest.json).

| Mục | Giá trị |
| --- | --- |
| Installer | `Ratatoss-Setup-0.1.0-win-x64.exe` |
| SHA-256 installer | `73b3e86e25ecafe6d81119c4afbc5f3667ddea4bce361b7300a31cc4c92530f3` (`Get-FileHash` trên tệp khớp manifest) |
| Authenticode | `NotSigned` |
| Croc gốc | 11.6.5, `croc.exe` SHA-256 `1c59981c97f704baba20c59018c1d19047b67ed9c5a70c460e13d1eb733da22e` |
| Croc direct-only | `11.6.5-ratatoss.direct.1`, `croc-direct.exe` SHA-256 `cf97a2c0d4ad54aef53edddee703d2ffa43435e1aae693ae826d35d4c27f8944` |
| Công cụ build | Python 3.14.2, Inno Setup 6.7.4, Windows 11 x64 build 22631 |

Trên máy build, `python -m unittest discover -s packaging/windows` cho 16 test đạt, 1 bỏ qua (smoke cần bản cài). Tệp installer không đưa vào repo. Để dùng lại, build lại từ cùng commit và đối chiếu SHA-256.

## Điều kiện đạt

**`clean-windows-11-x64`**: Ghi bản build Windows 11 x64 và cách tách bản thử khỏi bản Ratatoss sẵn có: thư mục cài riêng, dữ liệu mới, cất và khôi phục mục gỡ cài đặt, shortcut và dữ liệu cũ. Tài khoản thử không nâng quyền. Lược tên máy, tên người dùng, địa chỉ mạng và khóa sản phẩm.

**`installer-candidate`**: Dùng đúng installer có SHA-256 khớp manifest. Chạy theo [ca thử của đặc tả bộ cài](../../../spec/operations/windows-installer.md#bàn-giao-cho-coding-agent) và [nghiệm thu máy sạch](../../../packaging/windows/README.md#nghiệm-thu-trên-máy-sạch):

1. Cài bằng tài khoản chuẩn, không có yêu cầu nâng quyền. Shortcut **Ratatoss** và **Ratatoss Terminal** mở cùng một Node.
2. Chiếm cổng 8765 trước khi mở Node lần đầu. Node chuyển sang cổng khác và cả hai shortcut tới cùng địa chỉ.
3. ~~Ngắt mạng, cài từ tệp local và mở được giao diện.~~ Bỏ theo quyết định ngày 2026-12-01.
4. Cài đè cùng bộ cài hoặc bản cao hơn. `device-identity.json` và DB còn nguyên.
5. Gỡ cài, dữ liệu còn lại. Cài lại thì giữ cùng mã nhận diện.

Mỗi ca lưu log hoặc ảnh đã lược bí mật trong thư mục này. Ca nào chưa chạy thì ghi `not_run` hoặc `blocked` kèm lý do, không điền kết quả.

## Ca nghiệm thu · 2026-12-01

Chạy [host-cases.ps1](host-cases.ps1) với đúng installer `73b3e86e…30f3` trên máy build Windows 11 Pro x64 (build 22631), bằng tài khoản không nâng quyền. Kết quả gốc: [host-cases-41e3a36.json](host-cases-41e3a36.json).

Máy đã có Python và một bản Ratatoss lab cũ cùng `AppId`. Bộ cài không dùng Python của máy vì runtime được đóng gói sẵn. Script cất riêng thư mục dữ liệu, mục gỡ cài đặt và shortcut của bản cũ trước khi thử, chạy các ca với dữ liệu mới, rồi khôi phục. Sau ca, mục đăng ký, hai shortcut và dữ liệu của bản cũ đều như trước.

| Ca | Kết quả |
| --- | --- |
| Cài silent, không nâng quyền | Đạt. Setup trả 0. Có `Ratatoss.exe`, `Ratatoss-Terminal.exe`, `croc.exe`, `croc-direct.exe`. Hai shortcut Start Menu trỏ vào thư mục cài |
| Cổng 8765 bận, mở shortcut **Ratatoss** hai lần | Đạt. Node chọn cổng khác, lần mở thứ hai tới cùng cổng, một listener. Health trả 200. Host hoặc Origin cổng 8765 trả 403 |
| **Ratatoss Terminal** khi Node đang tắt: 1 → 2 → y → 3 | Đạt. Mục 1 bật Node, mở web và hiện địa chỉ. Mục 2 với `y` tắt hẳn Ratatoss: không còn tiến trình nào, cổng đóng. Terminal thoát với mã 0. Mở lại bằng shortcut **Ratatoss** giữ cùng mã nhận diện |
| Cài đè khi đã có dữ liệu | Đạt. Setup trả 0, `device_id` và mã nhận diện giữ nguyên |
| Gỡ cài | Đạt. Binary và shortcut bị xóa, thư mục dữ liệu và `device-identity.json` còn |
| Cài lại sau khi gỡ | Đạt. Setup trả 0, giữ cùng `device_id` và mã nhận diện |
| Chạy offline | Bỏ theo quyết định của chủ dự án |

Ca Terminal đưa phím qua stdin, nên dùng menu đọc số theo dòng. Menu phím mũi tên trong cửa sổ console, bước xác nhận tắt và event dừng được kiểm bằng unit test. Ca cài đè dùng lại cùng bộ cài; chủ dự án chấp nhận cách này vì hai lần cài dùng tệp giống hệt nhau.
