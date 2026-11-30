# Khung ghi chú phát hành Ratatoss cho Windows

**Trạng thái: khung, chưa phát hành.** Dùng cho [#13](https://github.com/Hkoado/Ratatoss/issues/13). Chỉ điền các ô khi có số thật từ manifest build và hiện vật nghiệm thu. Ô chưa có số giữ nguyên `_chưa có_`. Không tạo tag hay GitHub Release trước khi #13 duyệt. Nguồn: [bộ cài Windows](windows-installer.md), [runbook thử nghiệm](../../docs/experiments.md) và [readiness phát hành](../../bench/artifacts/release-preflight/readiness.json).

---

## Ratatoss `<version>` cho Windows 11 x64

### Tải về

| Tệp | SHA-256 | Authenticode |
| --- | --- | --- |
| `Ratatoss-Setup-<version>-win-x64.exe` | _chưa có_ | _chưa có_ |

Kiểm tra trước khi cài: `certutil -hashfile Ratatoss-Setup-<version>-win-x64.exe SHA256`, rồi so với giá trị trên.

### Thành phần đã khóa

| Thành phần | Phiên bản | SHA-256 |
| --- | --- | --- |
| Croc gốc (`croc.exe`) | _chưa có_ | _chưa có_ |
| Croc direct-only (`croc-direct.exe`) | _chưa có_ | _chưa có_ |
| Python runtime | _chưa có_ | — |
| PyInstaller / Inno Setup | _chưa có_ | — |
| Commit build | _chưa có_ | — |

Lấy các giá trị này từ manifest build trong `dist/windows/`.

### Cài đặt

1. Chạy `Ratatoss-Setup-<version>-win-x64.exe` bằng tài khoản Windows đang dùng. Không cần quyền quản trị. Bộ cài ghi vào `%LOCALAPPDATA%\Programs\Ratatoss`.
2. Bấm **Mở Ratatoss** ở màn hình cuối, hoặc mở **Ratatoss** từ Start Menu. Giao diện mở trong trình duyệt tại địa chỉ `127.0.0.1`.
3. Ghép thiết bị theo hướng dẫn trên giao diện, rồi gửi hoặc nhận tệp.

Nâng cấp giữ nguyên danh tính thiết bị, các cặp đã ghép và dữ liệu đã nhận trong `%LOCALAPPDATA%\Ratatoss`. Gỡ cài qua **Settings → Apps → Installed apps**. Dữ liệu được giữ lại để cài lại sau.

### Bằng chứng nghiệm thu

| Cổng | Nội dung | Kết quả | Hiện vật |
| --- | --- | --- | --- |
| [Cổng 0 · Transport](../../docs/experiments.md#cổng-0--transport) | Croc adapter, direct-only và relay sau xác nhận | _chưa có_ | _chưa có_ |
| [Cổng 1 · Demo bốn node](../../docs/experiments.md#cổng-1--demo-bốn-node) | A/B/C/D cùng bộ cài, ghép, consent và PLARS | _chưa có_ | _chưa có_ |
| [Cổng 2 · So sánh](../../docs/experiments.md#cổng-2--so-sánh) | Benchmark R2.2 so với Croc trực tiếp | _chưa có_ | _chưa có_ |
| Máy sạch | `clean-windows-11-x64` và `installer-candidate` | _chưa có_ | [readiness](../../bench/artifacts/release-preflight/readiness.json) |

Ghi `pass`, `fail`, `blocked` hoặc `not_run` theo [quy tắc thu bằng chứng](../../docs/experiments.md#thu-thập-và-lưu-bằng-chứng). Không ghi số đo hay kết quả khi chưa có hiện vật.

### Giới hạn đã biết

_chưa có_

### Giấy phép

Ratatoss đóng gói kèm Python, các gói Python, Croc và Inno Setup. Toàn văn giấy phép nằm trong thư mục `licenses\` của bản cài, và danh sách đầy đủ nằm trong manifest build. Croc phát hành theo giấy phép MIT: [schollz/croc](https://github.com/schollz/croc).
