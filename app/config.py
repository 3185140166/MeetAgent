# -*- coding: utf-8 -*-
from dotenv import load_dotenv
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


def _runtime_path(value: str) -> str:
    path = Path(value)
    return str(path if path.is_absolute() else (PROJECT_ROOT / path).resolve())

APIFUSION_API_URL: str = os.environ.get("APIFUSION_API_URL", "https://apifusion.aispeech.com.cn/v1/chat/completions")
APIFUSION_API_KEY: str = os.environ.get("APIFUSION_API_KEY", "")
APIFUSION_MODEL: str = os.environ.get("APIFUSION_MODEL", "gpt-5.5")
DB_PATH: str = _runtime_path(os.environ.get("DB_PATH", "data/meetagent.db"))
TOP_K: int = int(os.environ.get("TOP_K", "8"))
ENABLE_HYBRID_SEARCH: bool = os.environ.get("ENABLE_HYBRID_SEARCH", "false").lower() in ("1", "true", "yes", "on")
ENABLE_LLM_SPARSE_QUERY: bool = os.environ.get("ENABLE_LLM_SPARSE_QUERY", "false").lower() in ("1", "true", "yes", "on")
LLM_SPARSE_QUERY_MAX_TERMS: int = int(os.environ.get("LLM_SPARSE_QUERY_MAX_TERMS", "8"))

# 第二阶段：结构化抽取
EXTRACT_WINDOW_CHARS: int = int(os.environ.get("EXTRACT_WINDOW_CHARS", "6000"))
EXTRACT_CONCURRENCY: int = int(os.environ.get("EXTRACT_CONCURRENCY", "5"))

# 第三阶段：向量检索
EMBED_PROVIDER: str = os.environ.get("EMBED_PROVIDER", "local")          # local | dashscope
EMBED_LOCAL_MODEL: str = os.environ.get("EMBED_LOCAL_MODEL", "BAAI/bge-small-zh-v1.5")
EMBED_MODEL_DIR: str = _runtime_path(os.environ.get("EMBED_MODEL_DIR", "models"))
EMBED_DIM: int = int(os.environ.get("EMBED_DIM", "512"))
EMBED_MAX_SEQ_LENGTH: int = int(os.environ.get("EMBED_MAX_SEQ_LENGTH", "512"))
CHUNK_TARGET_TOKENS: int = int(os.environ.get("CHUNK_TARGET_TOKENS", "384"))
CHUNK_SIZE_TOKENS: int = int(os.environ.get("CHUNK_SIZE_TOKENS", "448"))
CHUNK_OVERLAP_TOKENS: int = int(os.environ.get("CHUNK_OVERLAP_TOKENS", "64"))
CHUNKING_VERSION: str = os.environ.get("CHUNKING_VERSION", "v2")
CHUNK_TOKENIZER_MODEL: str = os.environ.get(
    "CHUNK_TOKENIZER_MODEL",
    EMBED_LOCAL_MODEL,
)
CHROMA_PATH: str = _runtime_path(
    os.environ.get("CHROMA_PATH", str(Path(DB_PATH).parent / "chroma"))
)
CHROMA_COLLECTION: str = os.environ.get("CHROMA_COLLECTION", "meet_chunks")
DASHSCOPE_BASE_URL: str = os.environ.get("DASHSCOPE_BASE_URL", "")
DASHSCOPE_API_KEY: str = os.environ.get("DASHSCOPE_API_KEY", "")
DASHSCOPE_EMBEDDING_MODEL: str = os.environ.get("DASHSCOPE_EMBEDDING_MODEL", "text-embedding-v4")

# 联网搜索
TAVILY_API_KEY: str = os.environ.get("TAVILY_API_KEY", "")
TAVILY_API_URL: str = os.environ.get("TAVILY_API_URL", "https://api.tavily.com/search")
WEB_SEARCH_MAX_RESULTS: int = int(os.environ.get("WEB_SEARCH_MAX_RESULTS", "5"))
WEB_SEARCH_DEFAULT_TOPIC: str = os.environ.get("WEB_SEARCH_DEFAULT_TOPIC", "general")
WEB_SEARCH_DEFAULT_TIME_RANGE: str = os.environ.get("WEB_SEARCH_DEFAULT_TIME_RANGE", "")

# Session Memory：长会话摘要压缩
SESSION_SUMMARY_ENABLED: bool = os.environ.get("SESSION_SUMMARY_ENABLED", "true").lower() in ("1", "true", "yes", "on")
SESSION_SUMMARY_TRIGGER_MESSAGES: int = int(os.environ.get("SESSION_SUMMARY_TRIGGER_MESSAGES", "12"))
SESSION_SUMMARY_RECENT_MESSAGES: int = int(os.environ.get("SESSION_SUMMARY_RECENT_MESSAGES", "6"))
SESSION_SUMMARY_MAX_CHARS: int = int(os.environ.get("SESSION_SUMMARY_MAX_CHARS", "1800"))

# Long-term Memory：对话结束后的记忆抽取
MEMORY_EXTRACTION_ENABLED: bool = os.environ.get("MEMORY_EXTRACTION_ENABLED", "false").lower() in ("1", "true", "yes", "on")
MEMORY_EXTRACTION_MAX_MEMORIES: int = int(os.environ.get("MEMORY_EXTRACTION_MAX_MEMORIES", "5"))
MEMORY_EXTRACTION_MIN_CONFIDENCE: float = float(os.environ.get("MEMORY_EXTRACTION_MIN_CONFIDENCE", "0.65"))
MEMORY_RETRIEVAL_ENABLED: bool = os.environ.get("MEMORY_RETRIEVAL_ENABLED", "false").lower() in ("1", "true", "yes", "on")
MEMORY_RETRIEVAL_TOP_K: int = int(os.environ.get("MEMORY_RETRIEVAL_TOP_K", "5"))
MEMORY_RETRIEVAL_ALWAYS_ON: bool = os.environ.get("MEMORY_RETRIEVAL_ALWAYS_ON", "true").lower() in ("1", "true", "yes", "on")
MEMORY_PREFERENCE_TOP_K: int = int(os.environ.get("MEMORY_PREFERENCE_TOP_K", "2"))
MEMORY_GATE_ENABLED: bool = os.environ.get("MEMORY_GATE_ENABLED", "true").lower() in ("1", "true", "yes", "on")
MEMORY_GATE_STRICT_MIN_TRUST: float = float(os.environ.get("MEMORY_GATE_STRICT_MIN_TRUST", "0.70"))
MEMORY_GATE_LOOSE_MIN_TRUST: float = float(os.environ.get("MEMORY_GATE_LOOSE_MIN_TRUST", "0.45"))
MEMORY_GATE_CANDIDATE_MULTIPLIER: int = int(os.environ.get("MEMORY_GATE_CANDIDATE_MULTIPLIER", "4"))

# Reflexion Memory: store reusable agent self-improvement lessons after bad turns.
REFLEXION_ENABLED: bool = os.environ.get("REFLEXION_ENABLED", "true").lower() in ("1", "true", "yes", "on")
REFLEXION_ON_VERIFIER_FAIL_ONLY: bool = os.environ.get("REFLEXION_ON_VERIFIER_FAIL_ONLY", "false").lower() in ("1", "true", "yes", "on")
REFLEXION_MIN_CONFIDENCE: float = float(os.environ.get("REFLEXION_MIN_CONFIDENCE", "0.70"))
REFLEXION_MAX_REFLECTIONS: int = int(os.environ.get("REFLEXION_MAX_REFLECTIONS", "2"))
REFLEXION_RETRIEVAL_TOP_K: int = int(os.environ.get("REFLEXION_RETRIEVAL_TOP_K", "3"))

# Trusted Agent verifier. Keep enabled by default for agent QA, but fail open if
# the verifier model call has an error.
AGENT_VERIFIER_ENABLED: bool = os.environ.get("AGENT_VERIFIER_ENABLED", "true").lower() in ("1", "true", "yes", "on")

# STRIDE-lite：依赖感知的会议多跳问答。默认关闭，只有离线评测通过后才灰度启用。
MULTIHOP_ENABLED: bool = os.environ.get("MULTIHOP_ENABLED", "false").lower() in ("1", "true", "yes", "on")
MULTIHOP_MAX_STEPS: int = max(2, min(int(os.environ.get("MULTIHOP_MAX_STEPS", "4")), 4))
MULTIHOP_MAX_RETRIEVALS: int = max(2, min(int(os.environ.get("MULTIHOP_MAX_RETRIEVALS", "3")), 3))
MULTIHOP_MAX_RETRIES: int = max(0, min(int(os.environ.get("MULTIHOP_MAX_RETRIES", "1")), 1))
MULTIHOP_ROUTE_MIN_CONFIDENCE: float = max(
    0.0,
    min(float(os.environ.get("MULTIHOP_ROUTE_MIN_CONFIDENCE", "0.75")), 1.0),
)
