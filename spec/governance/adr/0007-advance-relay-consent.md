# ADR 0007 · Đồng ý trước khi chuyển qua relay

**Trạng thái** Chủ dự án chốt ngày 25/12/2026.

## Bối cảnh

Mục tiêu là giảm thời gian đến khi mọi đích xác minh xong tệp. ADR 0003 yêu cầu chính đích đồng ý trước khi relay chở dữ liệu tệp. Trước quyết định này, controller mời xác nhận khi hết đường trực tiếp hoặc sau 90 giây không có batch mới. [ADR 0003, xác nhận khi chuyển qua relay](0003-direct-transfer-preference.md#xác-nhận-khi-chuyển-qua-relay) · [Giao thức điều khiển, job và consent](../../../docs/control-protocol.md#job-và-consent)

## Quyết định

1. Khi chấp nhận offer, đích có thể chọn **Nếu 30 giây chưa nhận thêm được dữ liệu thì tự chuyển sang relay**. Tùy chọn mặc định tắt. UI cho biết dữ liệu relay đi qua máy chủ của bên thứ ba.
2. Khi có relay đủ quyền chở phần còn thiếu, đích chưa đồng ý trước được mời sau khoảng 30 giây không có batch mới được xác minh, tính từ lúc chấp nhận hoặc từ batch mới nhất. Nếu hết đường trực tiếp, lời mời mở ngay. Đích này phải tự xác nhận qua nút chuyển đường truyền.
3. Với đồng ý trước còn hiệu lực, controller cho phép relay tương ứng sau khoảng 30 giây không có batch mới được xác minh, không cần mở lời mời. Mỗi đồng ý gắn với một job, offer, đích và mã profile cụ thể. Controller lưu đồng ý qua lần khởi động lại và ghi sự kiện audit khi đích đồng ý trước và khi quyền được kích hoạt. Mất quyền hoặc đổi profile làm đồng ý trước hết hiệu lực. Khi đủ điều kiện mời lại, đích xác nhận profile hiện hành.
4. Controller tiếp tục thử đường trực tiếp và chỉ dùng relay cho batch còn thiếu. Phiên trực tiếp đang chạy vẫn có thể hoàn tất. Thời điểm mở phiên hoặc byte chưa xác minh chưa tính là tiến độ batch. Vì vậy lời mời 30 giây có thể xuất hiện khi phiên trực tiếp vẫn truyền hoặc vừa bắt đầu.

Quyết định bổ sung cách đích đồng ý và thời điểm mời vào mục **Xác nhận khi chuyển qua relay** của ADR 0003. Quyền vẫn thuộc chính đích, lease vẫn kiểm tra profile và các batch đã xác minh vẫn được giữ khi chuyển đường. [Hợp đồng API](../../api/README.md#xác-nhận-chuyển-qua-relay-adr-0003-và-0007) · [Lược đồ SQLite](../../db/README.md#controller)
