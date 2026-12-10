# Báo cáo Day 24 · Track 3 · Trieu Tuan Minh · 2A202604123

Fork: https://github.com/ttm4623/K5-L3B-Track3-Day24-TrieuTuanMinh-2A202604123-MCP-A2A-AI-Gateway

## 0. Dự đoán

Commit `d1f2a29` được tạo trước các lần chạy fault-rate. Tuy nhiên, nội dung báo cáo ở commit
đó còn là template, chưa ghi các dự đoán số. Vì vậy không thể coi các con số dưới đây là dự đoán
đã commit trước hoặc đánh giá hồi tố là dự đoán đúng.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---:|---:|---|
| `fault=0` | Không ghi trước thí nghiệm | Không ghi trước thí nghiệm | Template tại commit dự đoán chưa được điền |
| `fault=0.05` | Không ghi trước thí nghiệm | Không ghi trước thí nghiệm | Template tại commit dự đoán chưa được điền |
| `fault=0.2` | Không ghi trước thí nghiệm | Không ghi trước thí nghiệm | Template tại commit dự đoán chưa được điền |

Đối chiếu sau chạy: ở `fault=0`, có 0 retry; `fault=0.05`, có 25 retry và 0 lỗi transient cuối
cùng; `fault=0.2`, có 136 retry và 5 lỗi transient cuối cùng. Đây là quan sát sau thí nghiệm,
không thay thế dự đoán đã thiếu.

## 1. Thí nghiệm độ bền

Số liệu được chép từ `results/runs.csv`. Hàng `fault=F` không được tính: `F` không phải giá trị
fault-rate hợp lệ, và lần chạy đó dùng server không tiêm lỗi.

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---:|---:|---:|---|---:|
| `fault=0` | `90ff44c9a313` | 479 | 479 | 0 | 0 | 0 |
| `fault=0.05` | `90ff44c9a313` | 479 | 504 | 25 | 0 | 0 |
| `fault=0.2` | `90ff44c9a313` | 479 | 615 | 136 | `{"transient": 5}` | 0 |

- Trong lần chạy `fault=0.05`, 25 lần gọi lại đều được phục hồi; không có lỗi transient cuối
  cùng.
- Ở `fault=0.2`, `server_calls - requests = 136`, đúng bằng số retry. Năm logical call vẫn lỗi
  sau retry tối đa; trace ghi nhận các case `L3A_MOCK_025`, `052`, `069`, `088`, `092`.
- Không có CLI fallback ở cả ba điều kiện. `solve_case()` dùng `try_call()` để nhận lỗi và hạ
  cấp nội bộ, nên cần đọc thêm output/trace; `fallback_cases=0` không có nghĩa mọi case đều được
  giải quyết chắc chắn.
- `cache_hits=0` trong cả ba lần chạy: workflow không phát lại cùng request trong một case.
  Đây không phải bằng chứng rằng cache bị hỏng.

Lần chạy `fault=0.2` có 39 output `needs_investigation` và 9 `insufficient_evidence`. Một số kết
quả do thiếu evidence; một số kết luận còn chờ policy. Ví dụ `L3A_MOCK_002` được nhận diện là
`late_delivery_logistics`, nhưng không có rule policy khớp nên không đề xuất hoàn tiền.

## 2. Naive so với resilient (`day24 simulate`)

Bảng dưới đây được suy ra từ các kịch bản trong `src/student_agent/simulation.py`; lệnh
`day24 simulate` chưa được chạy để đối chiếu trực tiếp trong phiên này.

| Scenario | Naive | Naive calls | Resilient | Server calls | Retry | Dedup |
|---|---|---:|---|---:|---:|---:|
| `happy_path` | OK | 4 | OK | 4 | 0 | 0 |
| `transient_timeout` | CRASH | 2 | OK | 3 | 1 | 0 |
| `server_503_twice` | CRASH | 1 | OK | 4 | 2 | 0 |
| `hung_call` | OK | 2 | OK | 3 | 1 | 0 |
| `full_outage` | CRASH | 2 | FALLBACK | 4 | 2 | 0 |
| `not_found` | CRASH | 1 | FALLBACK | 1 | 0 | 0 |
| `bad_response` | CRASH | 2 | FALLBACK | 2 | 0 | 0 |
| `duplicate_calls` | OK | 5 | OK | 2 | 0 | 3 |
| `llm_primary_down` | CRASH | 1 | OK | 1 | 0 | 0 |
| `llm_bad_json` | CRASH | 1 | OK | 1 | 0 | 0 |
| `llm_all_down` | CRASH | 1 | FALLBACK | 1 | 0 | 0 |

Ví dụ `duplicate_calls`: 5 lời gọi naive xuống server; gateway resilient chỉ cần 2 lần gọi server,
với 3 request trùng được gộp/cache. Ở `full_outage`, retry có giới hạn nên cuối cùng vẫn cần
fallback thay vì giữ case chờ vô hạn.

## 3. Phân tích 3 case

### 3.1 `L3A_MOCK_007` — `insufficient_evidence`

Khách nói đã thanh toán nhưng chưa nhận được phản hồi. Order agent gọi `get_order`; gateway trả
evidence với `found=false`, ref
`ev_MOCK_LeVp14ApcVbR88ikia6_LngDvowImY_w`. Vì không có order trong nguồn, không thể xác minh
payment hay shipment. Kết quả là `insufficient_evidence`, confidence `0.2`, hoàn `0` BRL và
chuyển điều tra thủ công. Ref được ghi trong `tool_result_consumed`.

### 3.2 `L3A_MOCK_021` — có `data_conflicts`

Khách nói giao trễ 22 ngày. Order, item và shipment agents lấy evidence; policy agent hỏi thêm
`get_policy(topic="data_sources")` vì hai nguồn khác nhau ở `delivered_at`. Policy chọn `shipment`.
Các ref chính: order `ev_MOCK_RmfP3UmcPyfrWuvbCp--8tPqzl8dhBdn`, shipment
`ev_MOCK_Ry1Y7a6E-bY2Wp-TXrIKD1feET3lQJ5y`, và policy nguồn dữ liệu
`ev_MOCK_rkthndh2ZcCJIs-1l9DJPs8N9G2-xRVo`. Kết quả là `late_delivery_logistics`; policy
`late_delivery` không khớp rule nên status vẫn `needs_investigation`, chưa đề xuất tiền hoàn.

### 3.3 `L3A_MOCK_002` — kết luận chưa chắc

Khách nói kiện hàng đến muộn. Evidence order, item và shipment dẫn đến
`late_delivery_logistics`; ref shipment là `ev_MOCK_9FpCznAqCO-u9Cp-TJZUmtx3YpsBQD_N`. Tuy nhiên,
trace ghi `policy_decided=NO_MATCHING_RULE` cho `late_delivery`. Vì vậy output để
`needs_investigation`, confidence `0.55`, hoàn `0` BRL và yêu cầu xem xét thủ công. Cần đối chiếu
cấu trúc policy thật để áp đúng action/compensation, không tự đoán số tiền.

## 4. Giới hạn

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Kết quả phản ánh bộ dữ liệu lịch sử và các tình huống mô phỏng, không đại diện mọi giao dịch thực |
| Lời khiếu nại sinh từ mẫu câu | Bộ phân loại dựa trên từ khóa có thể gặp câu thật mơ hồ hoặc diễn đạt khác |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Các lần chạy cùng một rate có thể có số retry/failure khác nhau |
| Chấm bằng scorer so với đáp án có sẵn | Điểm đo khớp với bộ đáp án của bài, không thay thế quyết định của nhân viên hỗ trợ |

## 5. Ghi nhận hỗ trợ

Đã dùng Copilot/AI assistant trong VS Code để đọc hướng dẫn, phân tích log và hỗ trợ viết
`workflow.py`, `ARCHITECTURE.md` và báo cáo. Không cấu hình hoặc gọi LLM provider trong workflow.
Tài liệu đã tham khảo: `README.md`, `docs/GUIDE.md`, `docs/resilience.md`,
`docs/mock-server.md` và các schema trong `contracts/schemas/`.

## 6. Bonus

Chưa thực hiện MCP Apps hoặc AG-UI.

## Trạng thái nộp

Chưa xác nhận lần chạy cuối sau khi khởi động mock server không fault, chưa tạo
`submission/submission.zip`, chưa chạy `day24 verify`, chưa xác nhận fork public trong cửa sổ ẩn
danh và chưa nộp link trên LMS. Các bước này cần hoàn thành trước khi nộp.
