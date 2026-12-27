# Repository Knowledge Pipeline — current runtime and historical tests

## Mục lục

- [T06 và T07](#t06-và-t07)
- [Luồng chạy hiện tại](#luồng-chạy-hiện-tại-2026-12-16)

- [1. Kiến trúc](#1-kiến-trúc)
- [2. Kiểm thử Debian](#2-kiểm-thử-debian)
- [3. Những cờ opt-in](#3-những-cờ-opt-in)
- [4. Giới hạn](#4-giới-hạn)
- [5. Benchmark Ollama thật trên Debian](#5-benchmark-ollama-thật-trên-debian)

## T06 và T07

### Học tiếp một file trên Debian

Đứng tại thư mục gốc của app. Lệnh sau dùng Ollama trên máy, model mặc định
`nemotron-3.5-bolt:e4b`, context 2048 và tối đa 16 lượt tạo tri thức.

```bash
python3 knowledge_cli.py --project benchmark/repositories/agent-framework learn \
  --path python/samples/04-hosting/durabletask/05_multi_agent_orchestration_concurrency/worker.py
```

- Chạy lại cùng lệnh khi vòng trước hết ngân sách. Agent giữ các đầu vào đã xử lý
  thành công, kiểm tra lại nguồn và học tiếp. Có thể thêm `--rounds 2` để chủ động
  chạy tối đa hai vòng xây dựng liên tiếp. Mặc định 1 vòng, tối đa 5 vòng riêng,
  mỗi vòng từ 1 đến 16 lượt. Ngân sách của một câu hỏi vẫn như cũ.
- Dùng nhiều `--path` để học và kiểm tra cây tích hợp. Khi chỉ chọn một file,
  `complete` chỉ xét cây của file đó. Aggregate có thể chứa cả những file đã
  học trong cùng snapshot. Xem `scope.paths` và `snapshot_files`.
- Mã thoát 0 cần `complete=true` và `warm_reuse=true`. Sau khi dựng cây,
  lệnh tự kiểm tra lại với ngân sách 0. `llm_calls` là số lượt đã dùng trong
  các vòng dựng cây. Để kiểm tra độc lập, chạy lại cùng lệnh trên snapshot
  không đổi và kiểm tra `llm_calls=0`.
- Mã thoát 2 cho biết chưa hoàn thành. Đọc `rounds[].files`,
  `semantic_incomplete_units`, `invalid_revisions` và `aggregation` trước khi
  thử lại. Nếu thiếu model, kiểm tra `ollama list` và dịch vụ Ollama cục bộ.
- Dùng `--history-db FILE` trước `learn` hoặc đặt `LOCAL_CODE_AGENT_VERSION_DB`
  để dùng đúng DB của lần điều tra. Mặc định DB riêng theo đường dẫn dự án.
  `--snapshot-id N` chỉ dùng với file còn khớp từng byte với bản N.
- Với file lớn hơn 1 MB, thêm `--include-large` khi tạo snapshot. Chế độ này
  duyệt cả dự án với giới hạn 32 MB mỗi file và 256 MB tổng cộng. Trình đọc
  thông thường của các công cụ khác vẫn giữ giới hạn mặc định.

### Cấu trúc, lịch sử và giới hạn

T06 giữ dòng vật lý kể cả dòng trống và dòng trùng. Python dùng AST trên bản
nguồn đã lưu, gồm decorator. Fortran ưu tiên các cặp khai báo và END tường
minh. Các ngôn ngữ khác dùng phạm vi đã có trong chỉ mục. Khi gặp khai báo
không chắc chắn, agent dùng các đoạn theo dòng. Chỉ mục Code Intelligence
49.5 giữ phạm vi do parser cung cấp khi bổ sung thông tin Java và C#. Lần
cập nhật đầu có thể dựng lại chỉ mục này. Dữ liệu T1 lịch sử được giữ nguyên.

Nếu một dòng vượt context, T3 xử lý các phần liên tiếp theo cột Unicode
(đếm code point từ 1, tính cả hai đầu). Chỉ ghi nhận dòng khi đã xử lý và
tổng hợp đủ phần. Cây dùng phạm vi dòng đầy đủ. Từng mảnh là đầu vào tạm
và không cấp quyền trích dẫn. Ước tính token vẫn có sai số. Agent chia nhỏ
tiếp khi Ollama báo tràn context và không lưu đầu ra bị cắt do giới hạn token.

T07 tổng hợp lần lượt từ đoạn, nhóm hoặc hàm, file, thư mục và dự án.
Mỗi nút cha nhận các nút con trực tiếp theo thứ tự dòng. Nếu nhiều nút con
vượt context, cây lưu thêm các nhóm trung gian có bằng chứng. Trạng thái
hoàn thành, các nút, liên kết, bằng chứng và mục tìm kiếm được ghi trong
cùng giao dịch cho mỗi cây. Phiên bản cây và input cache
`whole-file-t3-v8`, aggregate `integrated-knowledge-v7` tách khỏi cây cũ.
Cache cũ được giữ trong lịch sử nhưng không dùng để nghiệm thu lại v8;
cache v8 của đúng snapshot/scope/input/model vẫn tái sử dụng được.
`tree_audit` kiểm tra độ phủ dòng, bằng chứng và quan hệ cha con.

Từ v8, retry dùng các mệnh đề ngắn thay vì ép mọi nội dung thành một câu.
Với Python, các điều kiện, vòng lặp và exception handler ngắn từ AST của
source snapshot được gắn riêng vào summary, có đường dẫn và phạm vi dòng;
không phụ thuộc vào việc LLM có giữ chúng trong prose hay không. Anchor
là cú pháp chuẩn hóa, không phải mã đã thực thi hoặc citation được xác
minh. Phần anchor tối đa 1.000 ký tự mỗi node; nếu vượt giới hạn, ghi số
anchor chưa hiển thị. Khi guard nhận thấy LLM biến một phép gán có hai
nhánh rõ ràng thành bất định, thử sửa trong ngân sách hiện tại; nếu vẫn
vi phạm thì không công bố cây hoàn chỉnh. Guard này chỉ nhằm loại một
mẫu lỗi cụ thể, không chứng minh độ chính xác ngữ nghĩa tổng quát và
không áp dụng AST cho ngôn ngữ khác. Cần đánh giá lại trên source với
Nemotron thật, không lấy PASS cấu trúc/offline làm PASS ngữ nghĩa.

Kiểm thử offline riêng cho T06 và T07

```bash
python3 -m unittest tests.test_whole_file_completion tests.test_t07_control_anchors -v
```

## Luồng chạy hiện tại (2026-12-16)

Các mục 1–5 bên dưới giữ hướng dẫn và kết quả thử nghiệm lịch sử; các mặc định
cũ được thay thế bởi phần này cho semantic_agent.py trên nhánh
feature/repository-knowledge-versioning.

- Hybrid, Structure MMR, Multi-window P1.5, Hierarchical Retrieval, Context
  Packing/Compaction, Claim Audit, Version Guard, T3 Knowledge, Knowledge
  Feedback, Versioned Intelligence và Semantic Citation Review mặc định ON.
  Explicit environment overrides vẫn được tôn trọng. Context 2048, tổng
  max_llm_calls 80 và T3 max_calls 16 (không vượt 1/4 ngân sách còn lại).
- T3 đọc đầy đủ từng file theo các segment và lưu các phần đã hoàn thành
  trong version database hiện có. File T3 hoàn chỉnh cần tất cả segment và
  parent trong scope. Module/project aggregate liên kết các file đã học,
  ghi rõ số file đã học/tổng file, không đồng nhất với toàn repository.
- T3 module/project là giả thuyết hỗ trợ suy luận liên file, chỉ đưa vào
  prompt khi mọi file thuộc scope của summary có source được quan sát
  trong batch hoặc các findings. Không cấp citation từ summary; fallback
  raw retrieval/P1.5 và các raw source batches vẫn được giữ.
- Tri thức A có thể tìm file ở B. Khoảng dòng A được map sang range B chỉ
  làm đầu mối; phải đọc source B. Paired historical model review dùng exact
  quote của cả A và B, không tự resolve conflict hoặc chọn version chuẩn.
  Queue chỉ chuyển rebuilt_pending_review khi current T3 đã publish và
  bao phủ scope; file bị xóa được ghi blocked_deleted_source.
- Semantic citation review chỉ kiểm tra claim với source thuộc snapshot
  điều tra và (trong context pipeline) từng dòng thật sự model-visible.
  Model review không phải independent Answer Correctness. Các claim vượt
  giới hạn review phải hiện trạng thái chưa chấm; không tự ghi verified.

### Kiểm thử nghiệm thu nhỏ (Linux/Codex Cloud hoặc Windows)

Từ root repo, có Python 3 và Ollama localhost với Nemotron mặc định:

    python3 -m unittest discover -s tests -v
    python3 scripts/semantic_knowledge_probe.py
    python3 scripts/semantic_knowledge_probe.py --multi-file

Windows dùng .venv\Scripts\python.exe thay python3. Không cần chạy full20.
Mỗi probe tạo fixture riêng (không sửa codebase người dùng), tự tạo thư mục
benchmark/results/semantic_knowledge_probe_* và probe.json. Single-file
A1/A2/B1 kiểm tra full-file T3, warm reuse và thay đổi sum -> max; multi-file
kiểm tra thêm module/project tích hợp, cross-file reasoning, source evidence,
scope và lịch sử A/B. Báo cáo lưu SHA, model digest nếu truy được, source
fixture A/B, actual answers, model-visible refs và structural checks.
Structural PASS chưa đồng nghĩa semantic correctness PASS. Nếu thiếu Ollama
hoặc model, ghi blocker; không thay bằng mock rồi gọi đó là real-model test.

Độc lập chấm các câu trả lời benchmark đã có (không gọi Ollama lại):

    python3 benchmark/answer_rubric.py prepare benchmark/results/<run-id>
    python3 benchmark/answer_rubric.py score benchmark/results/<run-id>/answer_rubric.json

Reviewer chấm từng gold_claim supported/partial/missing/contradicted và
ghi rationale dựa trên source; weight theo dataset, critical claim chưa
được hỗ trợ phải được ghi riêng. Không tính case chưa có machine answer
là observed-answer grade; báo cáo review coverage và giữ all-cases
correctness null nếu chưa chấm đầy đủ. Dataset không có gold_claims cần
chấm thủ công theo rubric riêng. Không tự overwrite packet đã chấm.

Chọn tri thức tham chiếu theo chức năng bằng CLI hiện có:

    python3 knowledge_cli.py --project PATH --history-db DB references
    python3 knowledge_cli.py --project PATH --history-db DB reference-choose --subject FUNCTION --node-id NODE --reason "Reviewer rationale"

NODE phải là T3 source_bound có evidence, lựa chọn do người đánh giá
chủ động, lưu lịch sử; không có nghĩa semantic claim verified.
compare_latest xem snapshot gần nhất chỉ là triage, đồng thời so sánh
các lựa chọn reference đã được phê duyệt dù không thuộc snapshot mới nhất.

Giới hạn chưa nghiệm thu: exact pre-inference tokenizer chưa tích hợp;
khả năng giữ đầy đủ semantic facts, giảm tổng raw analysis và full20
quality gate cần kết quả Nemotron thật. Source embedding archive cũ vẫn
hỗ trợ chế độ opt-in; chưa mở embedding riêng cho T3. Directory module
là ranh giới kỹ thuật, không mặc nhiên đúng ranh giới nghiệp vụ.

## 1. Kiến trúc

- source_versions.py: lưu source T0 có version; tùy chọn capture >1 MB,
  có giới hạn per-file 32 MB và tổng 256 MB.
- source_partitions.py: chia source thành các đoạn không bỏ sót dòng, có
  ranh giới hỗ trợ bởi T1 và fallback an toàn.
- hierarchical_knowledge.py: project -> module -> file -> group/hàm ->
  source segment. Bản tóm tắt T3 chỉ được tạo bằng opt-in LLM, luôn
  được đánh dấu source_bound, không được tự coi là verified.
- model_context_budget.py: ngân sách num_ctx trừ prompt, history, output và
  dự phòng. Không có model tokenizer thì dùng cận trên theo số byte UTF-8.
- historical_feedback.py: so sánh A/B, giữ unresolved questions, audit trail,
  rebuild queue và trace T3 -> T2 -> T1 -> T0. Nguồn thay đổi không chứng
  minh nhận định AI cũ sai hay source mới có bug.
- knowledge_investigation.py + version_citation_guard.py: điều hướng cây
  và xác minh source citations đúng phiên bản đang checkout.
- knowledge_cli.py: local CLI capture, tree-build, tree-search, compare,
  trace, feedback và decision.

## 2. Kiểm thử Debian

Chỉ dùng hai repository của người dùng. Không cần Click hoặc codebase cũ
trên máy Windows. Vào thư mục AI Agent:

    cd ~/ai-agent/Local-AI-Code-Investigation-Agent
    git fetch origin
    git switch feature/repository-knowledge-versioning
    git pull --ff-only origin feature/repository-knowledge-versioning
    python3 -m unittest discover -s tests -v

Sử dụng đường dẫn và DB thực tế đã dùng khi thử A/B. Ví dụ, sau khi đặt
hai biến phù hợp với môi trường máy:

    export CODEBASE="$HOME/agent-test-translation/Local-Document-Translation-Agent"
    export HISTORY="$HOME/agent-test-translation/source-history.sqlite"

    python3 knowledge_cli.py --project "$CODEBASE" --history-db "$HISTORY" capture

    python3 knowledge_cli.py --project "$CODEBASE" --history-db "$HISTORY" tree-build \
        --snapshot-id 1 --path excel_optimized.py --revision excel-A-r1 --max-lines 24

    python3 knowledge_cli.py --project "$CODEBASE" --history-db "$HISTORY" \
        tree-search --snapshot-id 1 "Excel"

    python3 knowledge_cli.py --project "$CODEBASE" --history-db "$HISTORY" \
        compare --old 1 --new 2

    python3 knowledge_cli.py --project "$CODEBASE" --history-db "$HISTORY" \
        feedback --snapshot-id 2 --markdown

Để tạo summary AI T3 bằng model đã có trong Ollama (tùy chọn):

    python3 knowledge_cli.py --project "$CODEBASE" --history-db "$HISTORY" \
        tree-build --snapshot-id 1 --path excel_optimized.py \
        --revision qwen-excel-A-r1 --max-lines 12 --num-ctx 2048 \
        --llm-model "$MODEL" --max-llm-calls 8

Đường dẫn mẫu không thay thế đường dẫn thật. Không xóa history. Nếu
source/summary không vừa num_ctx, LLM summary không được tuyên bố đầy đủ;
nút sẽ dùng metadata T1 khi không tóm tắt được.

Để lưu thêm source lớn mà scanner T1 mặc định có thể bỏ qua:

    python3 knowledge_cli.py --project "$CODEBASE" --history-db "$HISTORY" \
        capture --include-large

Chế độ trên có thể tạo snapshot mới cho cùng Git commit do bao phủ
thêm file lớn. Không đồng nhất hai snapshot như một phiên bản duy nhất.

## 3. Những cờ opt-in

    export LOCAL_CODE_AGENT_VERSIONED_INTELLIGENCE=1
    export LOCAL_CODE_AGENT_VERSION_DB="$HISTORY"
    export LOCAL_CODE_AGENT_VERSION_GUARD=1
    export LOCAL_CODE_AGENT_TREE_RETRIEVAL=1
    export LOCAL_CODE_AGENT_KNOWLEDGE_FEEDBACK=1

Chạy điều tra chỉ đọc, không dùng Ollama:

    python3 agent.py --project "$CODEBASE" investigate \
        "How is spreadsheet translation implemented?" --non-ai \
        --out "$HOME/translation-investigation" --report-format md \
        --non-diagram --non-update-drawio

Bỏ --non-ai và chỉ định --model phù hợp nếu thử suy luận Ollama.

Chỉ semantic_agent.py sử dụng tùy chọn Dense alternate windows:

    export LOCAL_CODE_AGENT_MULTIWINDOW_PREFETCH=1

Có thể giữ tối đa 2 đoạn từ cùng file, nhưng KHÔNG tự bật vào runtime
mặc định trước khi so được evidence citation thật với một benchmark holdout.
Để lưu embedding vector sau quá trình tạo semantic index:

    export LOCAL_CODE_AGENT_VERSIONED_EMBEDDINGS=1

## 4. Giới hạn

- Source version T0 đáng tin về byte nội dung, không chứng minh thuật toán
  chạy đúng. T1 là chỉ mục xác định, T2 graph là ứng viên tĩnh/heuristic,
  T3 AI summary luôn cần kiểm tra.
- LLM summary đã có đường opt-in và fake-model CI tests, nhưng chưa có
  kiểm thử sinh summary bằng Ollama thật trên Debian.
- Bộ đếm token mặc định là giới hạn bảo thủ theo UTF-8 bytes; muốn chính
  xác phải cung cấp adapter tokenizer cho từng model.
- Cơ chế index T1 mặc định chưa bao phủ mọi file >1 MB; capture mở rộng và
  phân đoạn được giữ tách biệt.
- Feedback A/B không tự xét bug hoặc giải quyết xung đột; người đánh giá
  phải cung cấp rationale, và lịch sử gốc vẫn bất biến.
- So sánh 1 vs 2 FTS windows trên 8 câu không phải phép thử P1.5 Dense.
- Chưa có kết quả benchmark end-to-end về answer correctness, RAM/latency
  hoặc semantic citation entailment dùng LLM thật.

## 5. Benchmark Ollama thật trên Debian

Mục đích: kiểm thử cùng một pipeline trên **repository thật của người dùng**
Local-Document-Translation-Agent ở commit B fd69c593f0e3 và history A/B đã
được kiểm tra trước đó. Không dùng repository Click; không cần chuyển source
code từ máy Windows sang Debian. Các lệnh chạy tại máy Debian của bạn:
kết quả GitHub Actions không thay thế cho phép đo Ollama thật.

### 5.1. Điều kiện và chạy một lần

    cd ~/ai-agent/Local-AI-Code-Investigation-Agent
    git fetch origin
    git switch feature/repository-knowledge-versioning
    git pull --ff-only origin feature/repository-knowledge-versioning

    # Tìm đúng thư mục nguồn/history trong lần test A/B trước:
    find "$HOME" -maxdepth 5 -type d -name Local-Document-Translation-Agent -print
    find "$HOME" -maxdepth 5 -type f -name source-history.sqlite -print

    # Thay bằng đúng đường dẫn được tìm ra (không tự đoán):
    export CODEBASE="/your/path/Local-Document-Translation-Agent"
    export HISTORY="/your/path/source-history.sqlite"

    git -C "$CODEBASE" rev-parse HEAD
    ollama list
    curl -fsS http://127.0.0.1:11434/api/tags

    # Ưu tiên Nemotron thực sự dùng trong benchmark gần đây nếu đã cài.
    # Nếu Nemotron mặc định không có trên Debian, chọn model nhẹ đã cài như qwen3:4b bằng MODEL.
    # Nếu không có hai model trên, chỉ tự chọn khi có đúng một model sinh văn bản.
    # Có nhiều lựa chọn thì xem 'ollama list' rồi tự chọn MODEL.
    # Bỏ cấu hình qwen3:0.6b từ lệnh hướng dẫn cũ:
    unset MODEL
    ollama list
    # Có thể chọn thủ công bằng: export MODEL="tag-model-da-cai"
    export NUM_CTX="2048"
    export MAX_CALLS="36"
    export QUESTIONS_LIMIT="2"
    export OUT="$HOME/agent-ollama-e2e-results"

    bash scripts/debian_ollama_benchmark.sh

Bộ chạy sẽ kiểm tra có đủ snapshot A/B thật trong database, checkout sạch và
đúng commit B, Ollama server/model đã sẵn sàng. Không tự sửa repository nguồn
và không tự tải model. Nếu không có Ollama server thì phải khởi động dịch vụ
đã cài trước; model phải xuất hiện trong ollama list. Không dùng CPU model
8B khi ngân sách RAM của Debian không đủ.

### 5.2. Đầu ra JSON và các chỉ số

Bản báo cáo lưu tại OUT/ollama_e2e_REVISION.json, với các mục:

- phases.historical_summary: gọi Ollama để tạo T3 từ source A trong history;
  phân cấp source segment, file, module và project, có giới hạn lời gọi.
- phases.incremental_refresh: so diff A/B, tạo cây mới cho những file thay
  đổi, ghi hàng đợi rebuilt_pending_review, giữ nguyên source/summary A.
- phases.investigations: điều tra source thật ở B; các file:line được đọc bởi
  allowlisted source tools; có answer_status, citation/độ phủ gold source.
- phases.investigations[].citation_review: kiểm tra ref đúng byte snapshot B,
  sau đó local model đánh giá từng nhận định có được nguồn hỗ trợ không.
- phases.semantic_controls: tám câu khẳng định/ phủ định có nhãn độc lập
  đã đối chiếu bằng source ở B tại
  benchmark/datasets/document_translation_semantic_claims.json. Đo tỉ lệ
  đồng thuận với nhãn, không công bố đây là chuẩn xác ngữ nghĩa tuyệt đối.
- usage.prompt_eval_tokens, usage.generated_tokens: số token thực mà
  Ollama /api/chat trả về, không phải ước lượng độ dài xấp xỉ.
- usage.calls_detail[].total_duration_seconds, load_duration_seconds,
  prompt_eval_duration_seconds, eval_duration_seconds và wall_seconds.
- memory.peak_python_rss_mib, peak_ollama_process_rss_sum_mib và
  minimum_mem_available_mib: mẫu quan sát từ Linux /proc.
  RSS cộng tiến trình có thể đếm trùng trang nhớ; lấy mẫu có thể bỏ sót peak.

Benchmark có mã nguồn mở trong benchmark/ollama_e2e.py và các test sử dụng
fake Ollama ở tests/test_ollama_e2e_offline.py, tests/test_semantic_citation_review.py,
tests/test_incremental_knowledge_refresh.py và tests/test_ollama_observability.py.
PASS CI các test này nghĩa là **harness hoạt động**, không phải đã gọi Ollama
trên máy Debian.

### 5.3. Diễn giải kết quả

- model_review_supported / model_review_contradicted là đánh giá tạm thời
  từ LLM. model_review_insufficient và invalid_judge_quote không được ép
  thành kết luận xác minh. Không thay status verified trong Knowledge DB.
- source_bound_only chỉ khẳng định citation thuộc phiên bản/source thực.
- Nếu câu trả lời không có citation, nhận định đó là uncited_claim.
- answer_correctness = null có nghĩa chưa có bộ chấm trả lời độc lập đầy đủ,
  không phải lỗi bằng 0% hay đúng 100%.
- Nếu bạn muốn giảm tải CPU, thử QUESTIONS_LIMIT=1, MAX_CALLS=20 và sau đó
  chạy bộ đầy đủ riêng với cùng model/num_ctx cho kết quả có thể đối chiếu.
- Giữ lại JSON của mỗi lần chạy, model version và commit chính xác; không
  so sánh latency giữa các lần có cấu hình, cache hoặc tải model khác nhau.

Tài liệu API Ollama: https://docs.ollama.com/api
