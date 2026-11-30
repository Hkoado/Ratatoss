# Readiness phát hành Windows (#105)

Hồ sơ đầu vào của [#13](https://github.com/Hkoado/Ratatoss/issues/13). Workflow [Issue readiness](../../../.github/issue-readiness.json) đọc [`readiness.json`](readiness.json) và chỉ mở #13 khi cả hai phép kiểm `clean-windows-11-x64` và `installer-candidate` có `pass` kèm `evidence` khớp SHA-256. Khung ghi chú phát hành nằm ở [spec/operations/release-notes-template.md](../../../spec/operations/release-notes-template.md).

## Trạng thái

| Phép kiểm | Trạng thái | Còn thiếu |
| --- | --- | --- |
| `clean-windows-11-x64` | `blocked` | Một môi trường Windows 11 x64 sạch có snapshot khôi phục được, ghi bản build và cách khôi phục, đã lược thông tin nhận dạng |
| `installer-candidate` | `blocked` | Ca offline và một lượt chạy trên môi trường sạch ở trên. Các ca còn lại đã đạt trên máy build, xem [Ca trên máy build](#ca-trên-máy-build--2026-12-01) |

## Ứng viên đã build

Build ngày 2026-12-01 từ commit `150af5e` trên `main`, theo [recipe bộ cài](../../../packaging/windows/README.md#build). Manifest đầy đủ: [candidate-150af5e.manifest.json](candidate-150af5e.manifest.json).

| Mục | Giá trị |
| --- | --- |
| Installer | `Ratatoss-Setup-0.1.0-win-x64.exe` |
| SHA-256 installer | `0e0b080022bb619b476932feb14d52765a5be868209bd0653eba66989011bed4` (`certutil` trên tệp khớp manifest) |
| Authenticode | `NotSigned` |
| Croc gốc | 11.6.5, `croc.exe` SHA-256 `1c59981c97f704baba20c59018c1d19047b67ed9c5a70c460e13d1eb733da22e` |
| Croc direct-only | `11.6.5-ratatoss.direct.1`, `croc-direct.exe` SHA-256 `cf97a2c0d4ad54aef53edddee703d2ffa43435e1aae693ae826d35d4c27f8944` |
| Công cụ build | Python 3.14.2, Inno Setup 6.7.4, Windows 11 x64 build 22631 |

Trên máy build, `python -m unittest discover -s packaging/windows` cho 9 test đạt, 1 bỏ qua (smoke cần bản cài). Bộ cài chưa được cài thử, nên dòng này không phải bằng chứng cho `installer-candidate`. Tệp installer không đưa vào repo. Khi có máy sạch, build lại từ cùng commit và đối chiếu SHA-256, hoặc chép tệp có SHA-256 trên.

## Điều kiện đạt

**`clean-windows-11-x64`**: Ghi bản build Windows 11 x64, nền ảo hóa và cách tạo và khôi phục snapshot sạch trước mỗi ca. Tài khoản thử là tài khoản chuẩn, chưa cài Python, Croc hay Ratatoss. Lược tên máy, tên người dùng, địa chỉ mạng và khóa sản phẩm.

**`installer-candidate`**: Dùng đúng installer có SHA-256 khớp manifest. Chạy theo [ca thử của đặc tả bộ cài](../../../spec/operations/windows-installer.md#bàn-giao-cho-coding-agent) và [nghiệm thu máy sạch](../../../packaging/windows/README.md#nghiệm-thu-trên-máy-sạch):

1. Cài bằng tài khoản chuẩn, không có yêu cầu nâng quyền. Shortcut **Ratatoss** và **Ratatoss Terminal** mở cùng một Node.
2. Chiếm cổng 8765 trước khi mở Node lần đầu. Node chuyển sang cổng khác và cả hai shortcut tới cùng địa chỉ.
3. Ngắt mạng, cài từ tệp local và mở được giao diện.
4. Cài đè cùng bộ cài hoặc bản cao hơn. `device-identity.json` và DB còn nguyên.
5. Gỡ cài, dữ liệu còn lại. Cài lại thì giữ cùng mã nhận diện.

Mỗi ca lưu log hoặc ảnh đã lược bí mật trong thư mục này. Ca nào chưa chạy thì ghi `not_run` hoặc `blocked` kèm lý do, không điền kết quả.

## Ca trên máy build · 2026-12-01

Chạy [host-cases.ps1](host-cases.ps1) với đúng installer `0e0b0800…bed4` trên máy build Windows 11 Pro x64 (build 22631), bằng tài khoản không nâng quyền. Kết quả gốc: [host-cases-150af5e.json](host-cases-150af5e.json).

Máy này **không sạch**: đã có Python và một bản Ratatoss lab cũ cùng `AppId`. Script cất riêng thư mục dữ liệu, mục gỡ cài đặt và shortcut của bản cũ trước khi thử, chạy các ca với dữ liệu mới, rồi khôi phục. Sau ca, mục đăng ký, hai shortcut và dữ liệu của bản cũ đều như trước.

| Ca | Kết quả |
| --- | --- |
| Cài silent, không nâng quyền | Đạt. Setup trả 0. Có `Ratatoss.exe`, `Ratatoss-Terminal.exe`, `croc.exe`, `croc-direct.exe`. Hai shortcut Start Menu trỏ vào thư mục cài |
| Cổng 8765 bận, mở shortcut **Ratatoss** hai lần | Đạt. Node chọn cổng khác, lần mở thứ hai tới cùng cổng, một listener. Health trả 200. Host hoặc Origin cổng 8765 trả 403 |
| Cài đè khi đã có dữ liệu | Đạt. Setup trả 0, `device_id` và mã nhận diện giữ nguyên |
| Gỡ cài | Đạt. Binary và shortcut bị xóa, thư mục dữ liệu và `device-identity.json` còn |
| Cài lại sau khi gỡ | Đạt. Setup trả 0, giữ cùng `device_id` và mã nhận diện |
| Chạy offline | `not_run`. Mạng của máy build không ngắt trong ca |

Shortcut **Ratatoss Terminal** mới được kiểm đích, chưa mở menu tương tác. Ca "cài đè" dùng lại cùng bộ cài, chưa thử nâng từ một phiên bản thấp hơn.

## Vì sao còn blocked

`clean-windows-11-x64` cần môi trường sạch có snapshot. Máy build không có VM hay Windows Sandbox, và VM của #59 không ghi cách khôi phục snapshot. `installer-candidate` còn thiếu ca offline và một lượt chạy trên môi trường sạch. Kết quả trên máy build không thay được hai điều kiện này.
