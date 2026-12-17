# ADR 0006 · Dự phòng khi mất máy chủ trung gian

**Trạng thái** Đề xuất, chờ chủ dự án phê duyệt. [Issue #156](https://github.com/Hkoado/Ratatoss/issues/156)

## Bối cảnh

Node có hai điểm phụ thuộc khác nhau. Croc dùng máy chủ điểm hẹn để mở phiên truyền, kể cả khi lô dữ liệu sau đó đi qua UDP trực tiếp. Kênh điều khiển Tailcat của các máy đã ghép dùng DERP và gắn vùng của thiết bị vào danh tính đã ghép. Việc máy chủ điểm hẹn hoạt động lại không tự khôi phục kênh điều khiển nếu DERP còn hỏng. [ADR 0003, thiết kế phiên Croc](0003-direct-transfer-preference.md#thiết-kế-phiên-croc-và-chọn-ipv4ipv6) · [ADR 0004, quyết định](0004-device-identity-discovery.md#quyết-định)

Brief yêu cầu phục hồi theo batch đã xác minh. Chuyển dữ liệu tệp qua relay cần xác nhận của từng đích. Bất kỳ đường dự phòng nào cũng phải giữ danh tính đã ghép, offer riêng và lease hiện hành. [Brief v1.3 §3 F5 và §6.2](../../../docs/source/Ratatoss_Project_Brief_v1.3.md) · [ADR 0003, xác nhận khi chuyển qua relay](0003-direct-transfer-preference.md#xác-nhận-khi-chuyển-qua-relay) · [Giao thức phân công](../../../docs/control-protocol.md#phân-công-và-báo-cáo)

## Phương án

1. **Máy chủ điểm hẹn Croc tự quản lý theo cấu hình đã duyệt.** Đây là phương án đề xuất thử trước cho lỗi điểm hẹn trên WAN. Dùng cùng hồ sơ ở hai đầu và thử với bản Croc ghim trước khi đưa vào cài đặt. Nếu máy chủ chỉ làm điểm hẹn, giữ profile chỉ truyền trực tiếp. Để dùng máy chủ này chuyển dữ liệu tệp, khai báo profile relay riêng và chờ chính đích xác nhận. Chi phí vận hành gồm giám sát, giới hạn kết nối và khả năng tiếp cận từ các mạng của đích. [Hướng dẫn relay của Croc v11.6.5](https://github.com/schollz/croc/blob/v11.6.5/README.md#self-hosted-relay) · [Runbook adapter Croc](../../operations/croc-adapter-runbook.md)
2. **Thử chế độ local của Croc với endpoint LAN đã xác minh.** Đây là phương án đề xuất đo cho hai máy có thể liên lạc trong LAN khi mất Internet. Xác minh kết nối hai chiều và khả năng khóa endpoint theo đúng phiên. Giữ mã phiên trên kênh đã xác thực và xác nhận nhận tệp theo luồng hiện hành. Nếu kênh điều khiển phụ thuộc DERP và cũng mất, cần một thiết kế điều khiển LAN đã xác thực được duyệt riêng trước khi cấp việc. Phối hợp với #153 để dùng bằng chứng đường dữ liệu thực tế. [ADR 0003, các phương án ở tầng truyền](0003-direct-transfer-preference.md#các-phương-án-ở-tầng-truyền) · [Cờ CLI của Croc v11.6.5](https://github.com/schollz/croc/blob/v11.6.5/src/cli/cli.go#L187-L209)
3. **DERP tự quản lý cho kênh điều khiển.** Nếu cần duy trì điều khiển khi vùng công cộng hỏng, thử vùng riêng cùng bản đồ nhất quán trên các máy. Cách phân phối bản đồ, chứng chỉ và quy trình đổi vùng cho thiết bị đã ghép cần thiết kế và phê duyệt riêng. Không tự thử vùng khác theo timeout vì đích hiện chọn vùng từ danh tính đã ghép. [ADR 0004, danh tính và khám phá](0004-device-identity-discovery.md#quyết-định) · [Tài liệu DERP của Tailscale](https://tailscale.com/docs/reference/derp-servers)

## Bằng chứng cần trước khi áp dụng

- Khóa phiên bản, digest binary, profile và cấu hình đường truyền. Chạy lần lượt khi hỏng điểm hẹn, hỏng DERP và hỏng cả hai. Đo thời điểm báo lỗi, lần thử kế tiếp và kết quả phục hồi. Phân biệt lỗi DNS, TCP bị từ chối hoặc timeout, và dịch vụ không bắt tay dù TCP đã mở.
- Chạy với hai máy LAN thật, sau đó chạy hồ sơ WAN tương ứng. Xác nhận mỗi đích có offer và đồng ý riêng, không cấp việc quá lease, batch đã xác minh còn nguyên sau retry, và SHA-256 cuối khớp. Kiểm lượng byte qua relay trước khi đích xác nhận.
- Nếu duyệt phương án 1, bổ sung profile thử và runbook vận hành relay trong `spec/operations/`. Phương án 2 và 3 cần hợp đồng khám phá, định danh hoặc cấu hình bổ sung trước khi triển khai. Kết quả hiện tại của đề xuất dự phòng **chưa chạy**. [Runbook thử nghiệm và quy tắc bằng chứng](../../../docs/experiments.md#thu-thập-và-lưu-bằng-chứng)
