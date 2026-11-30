# Bàn giao #89 · Lab Croc trên Windows

Ngày 30/11/2026, UTC+7. Tuyến `transport`, mở rộng R0.1. Chủ dự án yêu cầu chỉ tiếp tục các ca Windows. Issue đang mở, có nhãn `ready` và `lab-deferred`, người phụ trách hiện tại là `@Hkoado`. [Issue #89](https://github.com/Hkoado/Ratatoss/issues/89) · [ADR 0003](../governance/adr/0003-direct-transfer-preference.md) · [Runbook Croc](croc-adapter-runbook.md#profile-chỉ-truyền-trực-tiếp) · [Quy tắc ghi bằng chứng](../../docs/experiments.md#thu-thập-và-lưu-bằng-chứng)

## Worktree và phần đã làm

- Tiếp tục tại `D:\Ratatoss-wt-89-croc-lab`, nhánh `test/#89-croc-session-lab`, từ `main` tại `676b890`. Dùng `git status --short --branch` trước khi sửa. Checkout `D:\Ratatoss` đang có thay đổi riêng.
- Commit cục bộ `c1accd58656a1cc9054fdcadd04824c2cf5b57f5` thêm bộ đo gom batch, bằng chứng loopback và cờ `--direct-only` vào `scripts/croc_smoke.py`. Smoke kiểm SHA-256 và yêu cầu cả TX/RX báo `direct_only=true`, `derp_data_bytes=0`. Test hồi quy nằm trong `tests/test_croc_smoke.py`.
- Phần đang nằm trong worktree gồm chế độ direct-only của `scripts/croc_session_lab.py`, báo cáo smoke trên commit sạch, báo cáo so sánh direct-only và tài liệu bàn giao này. Nhánh lab chưa đẩy lên GitHub. Mã sản phẩm chặn relay đã merge ở [PR #92](https://github.com/Hkoado/Ratatoss/pull/92). Bộ cài kèm binary direct-only đã merge ở [PR #97](https://github.com/Hkoado/Ratatoss/pull/97).

## Kết quả Windows đã quan sát

| Ca | Kết quả | Hiện vật |
| --- | --- | --- |
| Hai tiến trình qua adapter Windows, 32 MiB | Đạt trên commit sạch `c1accd5`. Croc `11.6.5-ratatoss.direct.1`, profile `derp`, điểm ghép `1.getcroc.com:9009`. Hai đầu báo `path=direct` và 0 byte qua DERP. Tệp nhận khớp SHA-256 của fixture #3. | [Smoke adapter](../../bench/artifacts/issue-89-session-lab/windows-direct-adapter.json) |
| Croc upstream 11.6.7, hai batch 8 MiB qua relay loopback | Ba lượt mỗi chế độ đều khớp SHA-256. Ở cả ba lượt gom, batch đầu khớp khi RX còn sống. Ca ngắt phiên dừng cả hai cây tiến trình. Batch đầu giữ hash, phiên mới chỉ gửi batch thiếu và hash cuối của cả hai batch khớp. | [Báo cáo loopback](../../bench/artifacts/issue-89-session-lab/loopback.json) |
| Croc `11.6.5-ratatoss.direct.1`, hai batch 8 MiB trên cùng host Windows | Ba lượt mỗi chế độ đều đạt. Tất cả các phiên ghi 0 byte qua DERP ở cả hai đầu và nhận đúng hash. Cả ba lượt gom xác minh batch đầu khi RX còn sống. Trung vị đến lúc xác minh batch cuối là 26,25 giây với hai phiên và 17,52 giây với một phiên gom. Windows VM đang boot trên host trong lượt này. | [Báo cáo direct-only](../../bench/artifacts/issue-89-session-lab/windows-direct-sessions.json) |
| Croc upstream 11.6.7, runner hiện tại, hai batch 8 MiB trên cùng host Windows | Chạy lại đêm 30/11–01/12 sau khi bộ điều phối VM nhả cặp cổng. 9/9 phiên đạt và mọi hash khớp SHA-256 fixture. Batch đầu khớp khi RX còn sống ở cả ba lượt gom. Makespan trung vị 8,64 giây cho hai phiên và 8,67 giây cho phiên gom: trên loopback một máy, lượt này **không đo được lợi ích** từ gom. Không tiến trình nào còn sống sau khi dừng. | [Báo cáo chạy lại](../../bench/artifacts/issue-89-session-lab/windows-loopback-rerun.json) |
| Windows host ↔ Windows VM | **Chưa đạt, không phát sinh truyền Croc.** Ba lượt (23:18, 23:26 và lượt chờ 2700 giây) guest đều không gọi ca: chưa đăng nhập trong hạn chờ rồi tự khởi động lại hai lần và dừng ở màn hình OOBE `Just a moment...`. Không có SHA-256 hay bộ đếm DERP ở đầu nào nên đường dữ liệu ghi **chưa xác định**. | `windows-to-windows.json`, `windows-to-windows-resume.json` (ba ca `blocked`), `windows-lab-screen.png` trong `D:\Ratatoss\build\issue-89-solo-lab` |

Ca gom dùng danh sách batch cố định lúc mở CLI. Mốc hash là số đo của lab, chưa có receipt Controller. Kết quả trên một host chưa đủ để chốt lợi ích WAN. Lượt WAN 8 MiB đạt và lượt 1 GiB mất đường direct là bằng chứng có từ trước trong issue. [Báo cáo WAN đã có](https://github.com/Hkoado/Ratatoss/issues/89#issuecomment-7282009999)

Đã chạy `python -m unittest discover -s tests` với 332 test, một ca skip. Lượt chạy lại 01/12 có một ca fail: `test_foundation.test_serve_uses_real_http_and_cli_overrides_environment` báo `Loopback UI did not start` do `socket` timeout khi QEMU đang chiếm CPU; chạy riêng ca đó đạt (`Ran 1 test`, `OK`). `docs/` và `plan/` không đổi: `python spec/governance/verify_originals.py` báo `Verified 9 original files`. Lượt suite này có cờ smoke direct-only và test hồi quy. Phần bổ sung chế độ direct-only của bộ so sánh được chạy bằng binary thật theo bảng. Lượt so sánh đầu thiếu summary TX vì chưa mở `--debug` ở TX. Đã thêm cờ và giữ báo cáo của cả hai lượt trong thư mục lab. Một lượt chạy lại relay loopback gặp `LAB_RELAY_NOT_READY` khi tiến trình của VM đang giữ cặp cổng `19009/19010`.

## Kiểm tra lab đang chạy

Thư mục lab là `D:\Ratatoss\build\issue-89-solo-lab`. Windows guest dùng QEMU TCG và đĩa ghi riêng `windows-lab-overlay.qcow2`, dựa trên ảnh Windows 11 có sẵn của lab PR #62. QMP ghi nhận guest đang chạy và có I/O trên đĩa. Hai đầu mút của ca này cùng một máy vật lý, guest đi qua NAT của QEMU. Lượt Windows–Ubuntu đã bỏ theo yêu cầu.

Tại mốc cập nhật 01/12/2026 00:10 UTC+7, QEMU Windows là PID `21904` và vẫn chạy. Bộ điều phối Python của các lượt trước đã dừng và đã nhả `19389`, `19009`, `19010`; kiểm bằng `netstat -ano`. Guest đang ở màn hình OOBE `Just a moment...` nên không gọi ca nào. PID có thể đổi. Kiểm tra PID và tên tiến trình trước khi chạy lại hoặc dừng gì. Cổng QMP `46189` bind loopback. Windows guest tự khởi chạy `run-review.ps1` từ ISO lab để nhận ca thử và gửi kết quả đã lược bí mật, nhưng chỉ sau khi phiên đăng nhập hoàn tất. Bộ điều phối giữ cặp cổng `19009/19010` cho ca đối chứng relay. Lượt chờ dài 2700 giây đã dừng trước khi ghi báo cáo, nên hiện vật mới nhất vẫn là `windows-to-windows-resume.json`.

```powershell
$lab = 'D:\Ratatoss\build\issue-89-solo-lab'
Get-Item -LiteralPath (Join-Path $lab 'windows-to-windows-resume.json') -ErrorAction SilentlyContinue
python (Join-Path $lab 'windows_qmp.py') status
```

Đọc JSON kết quả trước khi khởi động lại. Nếu QMP còn chạy và guest chưa đăng nhập, có thể dùng `python (Join-Path $lab 'windows_qmp.py') screen` để kiểm tra màn hình. `windows_vm_lab.py` và `run-review.ps1` là script lab cục bộ. Dùng thư mục hoặc tên báo cáo mới khi thử lại để giữ hiện vật cũ. Chỉ đưa JSON đã lược bí mật vào Git. Giữ `lab.json`, ISO lab, mã Croc và môi trường tiến trình ở thư mục cục bộ.

## Việc tiếp theo

1. Thu kết quả Windows host ↔ VM. Lượt 01/12 **chưa có dữ liệu**: guest dừng ở OOBE nên `run-review.ps1` không chạy. Lượt sau phải hoàn tất thiết lập OOBE hoặc dùng overlay đã đăng nhập rồi mới hẹn cửa sổ chờ. Giữ yêu cầu đối chiếu SHA-256 và bộ đếm DERP ở cả TX/RX, tách ca không có đường direct và ca relay đã được phép, và ghi `blocked` kèm nguyên nhân quan sát được.
2. Đã xong lượt chạy lại đối chứng loopback bằng runner hiện tại: 9/9 phiên đạt, báo cáo `windows-loopback-rerun.json`. Trên loopback một máy, lượt này không đo được lợi ích từ gom phiên; còn thiếu số trên WAN trước khi chốt. [Lệnh chạy lab](../../bench/artifacts/issue-89-session-lab/README.md)
3. Trước khi tích hợp gom phiên vào sản phẩm, thống nhất hợp đồng với #9. Controller hiện tra mã Croc theo `assignment_id` và agent mở worker theo từng batch. Đề xuất nhóm chỉ gồm các batch đã được cấp lease hợp lệ của cùng job, cặp và profile. Giữ staging, xác minh, lưu bền và ACK riêng. Khi lease hết hoặc quyền bị thu hồi, dừng phần bị ảnh hưởng và chỉ thử lại phần còn thiếu. Bổ sung ca xác nhận relay cũ, mất đường giữa phiên và restart Node. [Controller cấp mã](../../ratatoss/controller/leases.py) · [Worker Node](../../ratatoss/agent.py) · [ADR 0003 §Tái sử dụng kết nối](../governance/adr/0003-direct-transfer-preference.md#tái-sử-dụng-kết-nối-cho-tệp-lớn)
4. Nghiệm thu LAN/WAN trên các đầu mút Windows theo ma trận #89, gồm IPv4, IPv6, cả hai họ địa chỉ, mất direct giữa phiên và relay sau xác nhận. Lưu SHA-256 từng đích, thời gian đến khi xác minh từng batch, số byte gửi lại và makespan theo receipt. Sau khi đủ bằng chứng, bàn giao cho #11 theo quy trình PR của dự án. [Ma trận #89](https://github.com/Hkoado/Ratatoss/issues/89) · [Điều kiện mở #11](https://github.com/Hkoado/Ratatoss/issues/11) · [Quy trình review](../../CONTRIBUTING.md)
