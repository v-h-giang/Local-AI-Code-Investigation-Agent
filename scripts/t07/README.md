# Nghiệm thu T07 và T10 bằng Nemotron thật

- [Mục tiêu](#mục-tiêu)
- [AWS Spot trên Windows](#aws-spot-trên-windows)
- [T10 — suy luận và đối chứng](#t10--suy-luận-và-đối-chứng)
- [Debian hiện có](#debian-hiện-có)
- [Kết quả và khôi phục](#kết-quả-và-khôi-phục)
- [Chi phí và quyền IAM](#chi-phí-và-quyền-iam)

## Mục tiêu

Nghiệm thu source-bound T3 bằng `nemotron-3.5-bolt:e4b` digest
`69f2be39b309ade35ef04ee02507915f4cd839f6631e14425146cb6c9df3bd39`,
context 2048, 16 lượt gọi mỗi vòng, tối đa 5 vòng opt-in/case.
A/B gồm 3 file, B chỉ thay sum thành max; SQL một dòng dài; worker.py 223
dòng từ Microsoft Agent Framework commit 47fa59f8e9d7b91e382834b42ecff45e22e2d890.
Đối chiếu cây, độ phủ, snapshot cũ, câu hỏi warm không gọi model mới để xây tri thức.
Báo cáo từng case lưu prompt/response, source, summary, node/evidence, SQLite,
hard budget, thời gian và tiêu chí chấm ngữ nghĩa. Không gửi rubric cho LLM.
`awaiting_semantic_review` yêu cầu chấm nội dung dựa trên nguồn. Không tự
đánh đồng kiểm thử cấu trúc với đúng ngữ nghĩa hay answer correctness T14.

## AWS Spot trên Windows

Tại thư mục app trên máy đã cấu hình profile GjngLaton, kéo nhánh mới.

```powershell
git switch feature/repository-knowledge-versioning
git pull --ff-only origin feature/repository-knowledge-versioning
py -3 -m pip install boto3
aws sts get-caller-identity --profile GjngLaton
py -3 scripts/t07/run_spot.py --profile GjngLaton --region ap-northeast-1
```

Lệnh cuối chỉ tra giá Spot hiện tại của các máy x86_64 có 8 vCPU trở lên
và ít nhất 16 GiB RAM. Không tạo tài nguyên. Sau khi xem giá, chạy:

```powershell
py -3 scripts/t07/run_spot.py --profile GjngLaton --region ap-northeast-1 --max-price 0.25 --max-minutes 120 --launch
```

Nếu dùng gói ZIP tải riêng, giải nén và chỉ định `--repo "đường-dẫn-app"`
khi gọi run_spot.py. Dùng python3 thay py -3 trên Debian. Có thể thêm
`--region us-east-1` nếu quyền và quota cho phép, hoặc `--subnet-id subnet-...`
nếu thiếu default subnet có Internet Gateway. Nếu quota Standard Spot thấp,
thêm `--min-vcpus 4` để cho phép ứng viên xlarge 4 vCPU/16 GiB;
test sẽ chậm hơn. Chỉ Spot one-time, không
On-Demand fallback. Chọn quote rẻ trong cap, thử tối đa bốn tổ hợp.
Không copy .git, .env, AWS keys, file untracked hay các dữ liệu benchmark
không cần thiết. Dùng archive mã runtime ở Git HEAD, fixture Microsoft
pinned và các script test từ cùng commit HEAD. Không SSH, không mở inbound, không tạo IAM role.
EC2 chạy Amazon Linux 2023 x86_64, cài Ollama v0.40.26 và CPU model.
Bật mmap, tắt draft accelerator, giữ nguyên digest model.
Worker luôn tạo HOME riêng có quyền ghi tại `/opt/t07-run/runtime/home`
và truyền cho Ollama serve, pull và harness, kể cả khi cloud-init không có HOME.

## T10 — suy luận và đối chứng

Sau khi T07 được nghiệm thu, chạy riêng T10 (không chạy lại SQL/T07 đầy đủ):

```powershell
git switch feature/repository-knowledge-versioning
git pull --ff-only origin feature/repository-knowledge-versioning
py -3 scripts/t07/run_spot.py --profile GjngLaton --region ap-northeast-1 --max-price 0.25 --max-minutes 120 --cases reasoning --out t10_aws_results --launch
```

Xây cây A, B và worker từ source pinned. Năm câu hỏi A1/A2/B1/W1/W2,
hai arm mỗi câu: source-only và source + T3 trên **cùng source windows**;
đảo thứ tự arm với một số câu; cache suy luận tắt, mỗi arm tối đa 80 call,
context 2048. T3 xây trước tối đa 16 call/vòng (5 vòng opt-in);
warm navigation 0 lượt xây mới. Không cung cấp đáp án hay gold spans cho model.
A/B chỉ seed workflow.py, kiểm tra tìm được hai dependency từ cây.
Đối chiếu kết quả A bằng 15, B bằng 8 cho request dài 4; worker kiểm
điều kiện credential/loop và orchestration.
`acceptance/reasoning.json`, source/SQLite và `calls.jsonl` chứa
câu trả lời cả hai arm, refs, hint IDs, phạm vi source, calls, số token
Ollama báo (null nếu không có) và thời gian; cần chấm ngữ nghĩa độc lập.
Đây là ablation của context T3, không phải baseline retrieval Dense/Hybrid
hay full20. Không giả định T3 làm giảm số call/token: hint có thể tăng
input và một bước tổng hợp. Việc có warm reuse không xác nhận answer correctness.
Script tái dùng cơ chế checkpoint/terminate của T07; thư mục output tùy chọn
vẫn có thư mục con tên t07-* để tương thích với recovery hiện có.

## Debian hiện có

Đã cài model, chạy từ thư mục gốc app:

```bash
curl -fL https://raw.githubusercontent.com/microsoft/agent-framework/47fa59f8e9d7b91e382834b42ecff45e22e2d890/python/samples/04-hosting/durabletask/05_multi_agent_orchestration_concurrency/worker.py -o /tmp/t07-worker.py
python3 scripts/t07/accept.py --out "benchmark/results/t07_$(date +%Y%m%d_%H%M%S)" --worker-source /tmp/t07-worker.py --batch 64 --low-memory
```

Đối với T10, thêm `--cases reasoning` và dùng thư mục output mới.

Ollama cũ có thể không hỗ trợ tùy chọn runtime mới. Không cần cài SDK
Microsoft/Azure vì chỉ phân tích mã nguồn pinned.

## Kết quả và khôi phục

- Local tạo thư mục `t07_aws_results/t07-.../`, ghi aws-state.json trước khi launch.
- S3 bucket riêng, block public access, mã hóa AES256 và lifecycle 7 ngày.
  EC2 nhận URL ký hạn chế theo object, không nhận IAM key/session.
- Checkpoint.zip upload mỗi khoảng 45 giây; SQLite sử dụng online backup.
  Final.zip upload cuối, local kiểm tra ZIP, tải về rồi terminate và đợi
  terminated; root EBS xóa theo DeleteOnTermination.
- `Artifact True` chỉ xác nhận đã có final.zip, không phải PASS.
  Exit code 0 của lần launch/recover yêu cầu EC2 đã terminate, manifest
  đầy đủ, cloud-status kết thúc thành công và mọi case được yêu cầu đều
  đạt structural PASS. `semantic_review pending` vẫn cần đối chiếu thủ công.
  Nếu worker lỗi, file kết quả vẫn được tải và EC2 vẫn được dọn; launcher
  trả 2. Xem `test_result` trong aws-state.json và `failed_stage`/
  `error` trong cloud-status.json; nếu lỗi startup xem ollama.log.
- VM tự poweroff/terminate khi xong và hẹn giờ shutdown ngay khi cloud-init
  bắt đầu. Spot thu hồi sẽ cố lưu phần còn lại. Nếu mất mạng hoặc tắt máy
  trước khi cloud-init chạy thì không bảo đảm deadline tự hủy; kiểm tra AWS
  console khi không xác nhận terminated. Ctrl+C cũng chạy finally.
- Nếu chưa tải được final, dữ liệu S3 giữ tối đa 7 ngày. Khôi phục bằng:

```powershell
py -3 scripts/t07/run_spot.py --recover "t07_aws_results/t07-.../aws-state.json"
```

Thêm `--abort` để terminate đúng run và lấy checkpoint khi cần.
Giữ final.zip, checkpoint.zip, aws-state.json. Không gửi file ~/.aws.

## Chi phí và quyền IAM

Với max-price 0.25 USD/h và 120 phút, phần compute ước tính theo cap
0.50 USD, cộng EBS gp3, IPv4, S3, transfer và sai số thời gian teardown.
Giá Spot thực lấy từ profile AWS. Nếu không có giá/capacity phù hợp sẽ dừng.

Profile cần EC2 Describe, RunInstances, CreateTags, Create/DeleteSecurityGroup,
TerminateInstances; SSM GetParameter public AL2023; S3 Create/DeleteBucket,
block public access, encryption, lifecycle, Put/Get/List/DeleteObject;
STS GetCallerIdentity. Spot lần đầu có thể cần service-linked role do
AWS quản lý. Script không sửa IAM. Nếu setup S3 lỗi thì dừng trước khi
launch EC2. Signed URL hết hạn khi phiên IAM hết hạn hoặc sau thời gian
chạy + 1 giờ, tùy mốc đến trước.

Nguồn AWS chính thức:
- [Spot interruption](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/spot-instance-termination-notices.html)
- [Spot lifecycle](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/how-spot-instances-work.html)
- [Terminate on OS shutdown](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/Using_ChangingInstanceInitiatedShutdownBehavior.html)
- [S3 signed URLs](https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-presigned-url.html)

Offline test launcher: `python3 -m unittest discover -s scripts/t07 -p 'test_*.py' -v`.
Kiểm thử giả lập không gọi API AWS.
