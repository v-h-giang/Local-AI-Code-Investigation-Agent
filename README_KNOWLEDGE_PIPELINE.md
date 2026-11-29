# Repository Knowledge Pipeline — M2/M3 (opt-in)

## Mục lục

- [1. Kiến trúc](#1-kiến-trúc)
- [2. Kiểm thử Debian](#2-kiểm-thử-debian)
- [3. Những cờ opt-in](#3-những-cờ-opt-in)
- [4. Giới hạn](#4-giới-hạn)
- [5. Benchmark Ollama thật trên Debian](#5-benchmark-ollama-thật-trên-debian)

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
