# Repository Knowledge Pipeline — M2/M3 (opt-in)

## Mục lục

- [1. Kiến trúc](#1-kiến-trúc)
- [2. Kiểm thử Debian](#2-kiểm-thử-debian)
- [3. Những cờ opt-in](#3-những-cờ-opt-in)
- [4. Giới hạn](#4-giới-hạn)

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
        --llm-model qwen3:0.6b --max-llm-calls 8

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
