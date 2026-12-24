"""Settings class definition."""

from __future__ import annotations

import os
import secrets
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Optional

from pydantic import Field, PrivateAttr, field_validator
from pydantic_settings import BaseSettings

from src.infra.logging import get_logger

from .constants import JWT_SECRET_KEY_MIN_LENGTH, MCP_ENCRYPTION_SALT_MIN_LENGTH
from .utils import (
    COMMIT_HASH,
    GIT_TAG,
    PROJECT_ROOT,
    expand_encryption_salt,
    expand_jwt_secret_key,
    get_app_version,
)

if TYPE_CHECKING:
    from src.infra.storage.s3 import S3Config

logger = get_logger(__name__)


class Settings(BaseSettings):
    """
    Application settings loaded from environment variables.

    Default values are defined in SETTING_DEFINITIONS (single source of truth).
    This class uses pydantic-settings to load from .env and environment variables.
    Runtime values can be updated from database via initialize_settings().
    """

    # Application (not in SETTING_DEFINITIONS - internal use only)
    APP_NAME: str = "LambChat"
    APP_VERSION: str = Field(default_factory=get_app_version)

    # Version Info (populated at startup)
    GIT_TAG: Optional[str] = None
    COMMIT_HASH: Optional[str] = None
    BUILD_TIME: Optional[str] = None
    GITHUB_URL: str = "https://github.com/Yanyutin753/LambChat"

    # Debug (not in SETTING_DEFINITIONS - developer toggle)
    DEBUG_STREAM_EVENTS: bool = False

    # Logging Configuration (not in SETTING_DEFINITIONS - internal use only)
    LOG_LEVELS: str = ""
    LOG_FORMAT: str = (
        "%(asctime)s.%(msecs)03d [%(levelname)s] %(trace_context)s%(name)s - %(message)s"
    )
    LOG_DATE_FORMAT: str = "%Y-%m-%d %H:%M:%S"

    # Session Configuration (not in SETTING_DEFINITIONS)
    SESSION_MAX_MESSAGES: int = 20
    SESSION_MAX_EVENTS_PER_TRACE: int = 50000  # 单个 trace 最多保留的事件数，防止内存爆炸
    SESSION_EVENT_READ_DEFAULT_LIMIT: int = 1000
    SESSION_EVENT_MONGO_BUFFER_MAX: int = 10000
    SESSION_EVENT_TTL_CACHE_MAX: int = 5000
    SESSION_EVENT_REDIS_REPLAY_BATCH_SIZE: int = 500
    SESSION_EVENT_CHUNK_STORAGE_ENABLED: bool = False
    SESSION_EVENT_CHUNK_DUAL_WRITE_LEGACY: bool = False
    SESSION_EVENT_CHUNK_SIZE: int = 5000
    # Enable only after all writers support the reservation-local byte layout.
    SESSION_EVENT_BYTE_CHUNKS_ENABLED: bool = False
    SESSION_ACTIVE_RUN_STALE_MINUTES: int = 10  # 无新事件的活跃历史须进一步核对执行心跳
    FEISHU_UPLOAD_BYTES_MAX_SIZE: int = 20 * 1024 * 1024

    # ============================================
    # All settings below get defaults from SETTING_DEFINITIONS
    # ============================================

    # Application Settings
    DEBUG: bool = False
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    APP_BASE_URL: str = ""  # e.g. https://lambchat.example.com — 用于生成文件 URL 的固定前缀
    LOG_LEVEL: str = "INFO"

    # LLM Settings
    LLM_MAX_RETRIES: int = 3
    LLM_RETRY_DELAY: float = 1.0
    LLM_REQUEST_TIMEOUT: float = 0.0  # 非流式完整响应总超时（秒；<=0 禁用）
    LLM_FIRST_EVENT_TIMEOUT: float = 30.0  # 流式首事件超时（秒；<=0 禁用）
    TASK_RUN_WATCHDOG_TIMEOUT: float = 86400.0  # run 级 watchdog 总超时（秒；<=0 禁用）。纯墙钟不感知事件活跃度，须远大于健康长任务时长；真卡死由 stall watchdog（事件停滞检测）兜底
    LLM_STREAM_IDLE_TIMEOUT: float = 120.0  # 流式 chunk 空闲超时（秒；<=0 禁用）
    LLM_STREAM_GAP_WARN_TIMEOUT: float = (
        10.0  # 流式 chunk 间隔告警阈值（秒；<=0 禁用，仅告警不干预）
    )
    LLM_FALLBACK_MODEL: str | None = None  # 全局兜底模型（DB 未配置 fallback_model 时使用）
    LLM_OPENAI_API_FORMAT: str = (
        "chat_completions"  # OpenAI 协议线格式默认值（chat_completions | responses）
    )
    LLM_MODEL_CACHE_SIZE: int = 50  # 模型实例缓存大小，防止内存泄漏
    LLM_MODEL_WARMUP_ON_STARTUP: bool = (
        True  # worker 启动后台预创建已启用模型客户端，消首个请求冷启动
    )
    LLM_KV_CACHE: bool = (
        True  # OpenAI 协议携带 KV 缓存参数（会话级 prompt_cache_key；responses 另含 include/store）
    )
    LLM_RESPONSES_CACHE_BASE_URLS: list[str] = Field(default_factory=list)
    LLM_REQUEST_HEADERS: str = ""  # JSON 对象，覆盖模型请求的防封默认头（如 User-Agent）
    DEEPAGENT_SUMMARIZATION_TRIGGER_RATIO: float = 0.70  # 触发摘要的上下文占比（原 0.85）
    DEEPAGENT_SUMMARIZATION_KEEP_RATIO: float = 0.15  # 摘要后保留的上下文占比（原 0.10）

    # MCP Settings
    ENABLE_MCP: bool = True
    ENABLE_DEFERRED_TOOL_LOADING: bool = True
    DEFERRED_TOOL_THRESHOLD: int = 20
    DEFERRED_TOOL_SEARCH_LIMIT: int = 25
    # 单次工具调用超时（秒）。识图等 vision 调用可持续生成 5 分钟以上，
    # 300s 会掐断健康长调用且三次重试全部作废（2026-10-08 生产事故）。
    MCP_TOOL_TIMEOUT: int = 900
    # 单个 MCP server 工具加载（initialize + list_tools）总超时（秒）。
    # mcp SDK 的请求级 read_timeout_seconds 默认 None，挂死型上游（TCP 通
    # 但不响应）会永久挂起加载协程（issue #991 / python-sdk #2432）。
    # 只作用于加载路径，不影响 MCP_TOOL_TIMEOUT 管的工具调用。
    MCP_SERVER_LOAD_TIMEOUT: int = 30
    # MCP server 加载熔断（issue #991）：连续失败达到阈值后跳过该 server
    # 的加载，冷却到期后放行单次探测，成功闭合。阈值设得极大即事实关闭。
    MCP_BREAKER_FAILURE_THRESHOLD: int = 3
    MCP_BREAKER_COOLDOWN_SECONDS: int = 60
    MCP_BREAKER_COOLDOWN_MAX_SECONDS: int = 1800
    MCP_GLOBAL_CACHE_TTL_SECONDS: int = 900
    MCP_GLOBAL_MAX_ENTRIES: int = 100
    MCP_GLOBAL_INIT_WAIT_SECONDS: int = 5
    MCP_GLOBAL_WARMUP_CONCURRENCY: int = 5
    MCP_GLOBAL_WARMUP_MAX_USERS: int = 100
    MCP_USER_CACHE_TTL_SECONDS: int = 900
    MCP_USER_CACHE_MAX_ENTRIES: int = 100
    MCP_POOL_TTL_SECONDS: int = 900
    MCP_POOL_MAX_CONNECTIONS: int = 100
    MCP_SERVER_LOAD_CONCURRENCY: int = 4
    MCP_EFFECTIVE_CONFIG_MAX_SERVERS: int = 100
    MCP_EFFECTIVE_CONFIG_MAX_TOOLS: int = 200
    MCP_ENCRYPTION_SALT: Optional[str] = None  # 默认随机生成，确保加密一致性
    MCP_ENCRYPTION_DISABLE_LEGACY: bool = (
        False  # True=禁用旧 SHA256 密钥回退解密；迁移完成后由管理员手动开启
    )
    DEEPAGENT_DEFAULT_MAX_INPUT_TOKENS: int = 64000
    # 历史图片治理（KV 缓存友好的迟滞淘汰）：超过 hard 才淘汰到 keep，区间内不动
    HISTORY_IMAGE_HARD_LIMIT: int = 40
    HISTORY_IMAGE_KEEP_LIMIT: int = 20

    # Session Settings
    SESSION_MAX_RUNS_PER_SESSION: int = 10000
    ENABLE_MESSAGE_HISTORY: bool = True
    SSE_CACHE_TTL: int = 86400
    SESSION_SEARCH_BACKFILL_STARTUP_DELAY_SECONDS: float = 30.0
    SESSION_TITLE_MODEL: str = ""
    SESSION_TITLE_API_BASE: str = ""
    SESSION_TITLE_API_KEY: str = ""
    SESSION_TITLE_PROMPT: str = "请您用简短的3-5个字的标题加上一个表情符号作为用户对话的提示标题。请您选取适合用于总结的表情符号来增强理解，但请避免使用符号或特殊格式。请您根据提示回复一个提示标题文本。\n\n回复示例：\n\n📉 股市趋势\n\n🍪 完美巧克力曲奇食谱\n\n🎮 视频游戏开发洞察\n\n# 重要\n\n1. 请务必用{lang}回复我\n2. 回复字数控制在3-5个字\n\nPrompt: {message}"
    ENABLE_RECOMMEND_QUESTIONS: bool = True
    RECOMMEND_QUESTIONS_MAX_BACKGROUND_TASKS: int = 8

    # Redis Settings
    REDIS_URL: str = "redis://localhost:6379/0"
    REDIS_PASSWORD: Optional[str] = None

    # Task execution settings
    TASK_BACKEND: str = "arq"  # local | arq
    ARQ_EMBEDDED_WORKER: bool = True
    ARQ_QUEUE_NAME: str = "lambchat:arq"
    ARQ_WORKER_MAX_JOBS: int = 128
    ARQ_JOB_TIMEOUT_SECONDS: int = 86400
    # arq 取任务轮询间隔（秒）：arq 默认 0.5s 轮询 sorted-set（非阻塞弹出），
    # 平均吃掉 ~0.25s 派发延迟；缩短以压低 HITL resume 等即时任务的拾取时延。
    ARQ_POLL_DELAY_SECONDS: float = 0.1
    TASK_STARTUP_CLEANUP_CONCURRENCY: int = 16
    # 周期孤儿接管间隔：缩短实例死亡后对话自动恢复的停顿（心跳按龄判死 + 扫描间隔）
    TASK_ORPHAN_RECOVERY_INTERVAL_SECONDS: int = 15
    # 僵尸 trace 全局兜底扫描间隔（秒）：updated_at 超过 10 分钟仍 running 的
    # trace 再核对执行心跳，确认失活才终结为 error。<=0 禁用。
    STALE_TRACE_RECOVERY_INTERVAL_SECONDS: int = 300
    # 心跳按龄判死阈值（秒）：实例死亡后允许接管的前置等待。恢复入口与 arq
    # worker 侧均有同款活性复核兜底，20s（2 个心跳周期）不会误接管活任务。
    # <=0 时回退到内置公式 max(30, 3×心跳间隔)。
    TASK_HEARTBEAT_STALE_SECONDS: int = 20
    # 流式分片的时间维 flush 间隔（秒）：正文/思考/工具参数攒不够大小阈值时，
    # 每隔该时长也强制下发一次，避免小尾巴要等流结束才出来（<=0 禁用）。
    STREAM_CHUNK_FLUSH_INTERVAL: float = 1.0
    # run 级停滞 watchdog：executor 事件流超过该秒数无任何事件即判定挂死，
    # 迁移 error 终态（worker 存活但模型挂死时心跳不会失效，issue #293）。
    # 正在执行工具时使用工具自身的 deadline，不以事件静默判死。
    TASK_RUN_STALL_TIMEOUT: int = 3600

    # MongoDB Settings
    MONGODB_URL: str = "mongodb://localhost:27017"
    MONGODB_DB: str = "agent_state"
    MONGODB_USERNAME: str = ""
    MONGODB_PASSWORD: str = ""
    MONGODB_AUTH_SOURCE: str = "admin"
    MONGODB_SESSIONS_COLLECTION: str = "sessions"
    MONGODB_TRACES_COLLECTION: str = "traces"
    MONGODB_TRACE_EVENT_CHUNKS_COLLECTION: str = "trace_event_chunks"
    MONGODB_USAGE_LOGS_COLLECTION: str = "usage_logs"
    MONGODB_MODEL_PRICES_COLLECTION: str = "model_prices"
    MONGODB_STORE_BATCH_CONCURRENCY: int = 16
    # Motor business connection pool (shared across all MongoDB-backed storages).
    # Change requires restart: the lru_cache singleton plus per-storage collection
    # refs mean a hot rebuild would leave stale refs pointing at a closed client.
    MONGODB_POOL_MIN_SIZE: int = 2
    MONGODB_POOL_MAX_SIZE: int = 20
    # Checkpointer independent MongoDB connection pool (physically isolated from
    # the PyMongo Async business pool so checkpoint writes cannot starve business ops).
    # Defaults align with CHECKPOINT_PG_POOL_*.
    CHECKPOINT_MONGO_POOL_MIN_SIZE: int = 2
    CHECKPOINT_MONGO_POOL_MAX_SIZE: int = 10

    # Event Merger Settings
    ENABLE_EVENT_MERGER: bool = True  # 是否启用事件合并
    EVENT_MERGE_INTERVAL: float = 300.0  # 合并间隔（秒，默认 1 分钟）
    EVENT_MERGE_BATCH_SIZE: int = 100
    EVENT_MERGE_CONCURRENCY: int = 3
    EVENT_MERGE_TIMEOUT_SECONDS: float = 120.0
    EVENT_MERGE_MAX_EVENTS_PER_TRACE: int = 50000
    EVENT_MERGE_IMMEDIATE_DEBOUNCE_SECONDS: float = 2.0

    # Memory Monitoring Settings
    MEMORY_MONITOR_ENABLED: bool = True
    MEMORY_MONITOR_INTERVAL_SECONDS: float = 60.0
    MEMORY_MONITOR_HISTORY_LIMIT: int = 60
    MEMORY_MONITOR_LEAK_THRESHOLD_MB: int = 128
    MEMORY_MONITOR_MIN_SAMPLES: int = 5
    MEMORY_MONITOR_ALERT_COOLDOWN_SECONDS: float = 600.0
    MEMORY_MONITOR_TRACEBACK_LIMIT: int = 8
    MEMORY_MONITOR_TOP_STATS_LIMIT: int = 8
    MEMORY_MONITOR_GC_OBJECT_LIMIT: int = 10
    MEMORY_MONITOR_HEAVY_DIAGNOSTICS: bool = False
    # 显式开启后，增长告警自动开一段 tracemalloc 窗口取证（只追踪窗口内的新分配，到期或
    # 拿到增长证据即关，并按冷却期限制开启频率）。默认关闭：2026-12-02 生产实测，开窗期间
    # API 分片 8MiB 代理下载 5s→71s，收尾快照占用事件循环超过 10s 阻塞超时。
    MEMORY_MONITOR_REACTIVE_DIAGNOSTICS: bool = False
    MEMORY_MONITOR_REACTIVE_WINDOW_SECONDS: float = 900.0
    MEMORY_MONITOR_REACTIVE_COOLDOWN_SECONDS: float = 3600.0
    # 进程空闲且 RSS 高于窗口起点时，让 glibc 把空闲堆页还给系统（#1187 RSS 不回落）
    MEMORY_MONITOR_IDLE_TRIM: bool = True

    # Long-term Storage Settings
    ENABLE_POSTGRES_STORAGE: bool = False
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = 5432
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: str = "postgres"
    POSTGRES_DB: str = "langgraph"
    POSTGRES_POOL_MIN_SIZE: int = 2
    POSTGRES_POOL_MAX_SIZE: int = 10

    # Checkpoint Backend Settings
    CHECKPOINT_BACKEND: str = "mongodb"
    CHECKPOINT_PG_HOST: str = ""  # empty = fallback to POSTGRES_*
    CHECKPOINT_PG_PORT: int = 5432
    CHECKPOINT_PG_USER: str = ""
    CHECKPOINT_PG_PASSWORD: str = ""
    CHECKPOINT_PG_DB: str = ""
    CHECKPOINT_PG_POOL_MIN_SIZE: int = 2
    CHECKPOINT_PG_POOL_MAX_SIZE: int = 10

    # HITL (ask_human) mode:
    #   interrupt - LangGraph interrupt() 挂起 + Command(resume=...) 恢复
    # blocking 仅保留为旧配置兼容值；新部署统一使用 interrupt。
    HITL_MODE: str = "interrupt"

    # Sandbox Settings
    ENABLE_SANDBOX: bool = True
    SANDBOX_PLATFORM: str = "daytona"
    # Opt in only after verifying the provider's mounted filesystem semantics.
    SANDBOX_PERSISTENT_VOLUME_PLATFORMS: str = ""
    # 对话轮终态后无进行中对话需要沙箱时自动暂停云端沙箱（e2b/cubesandbox/boxd）
    SANDBOX_PAUSE_WHEN_IDLE: bool = True
    SANDBOX_LOCAL_ACK_TIMEOUT: int = 30  # 本地沙箱 daemon ACK 超时（秒）
    SANDBOX_LOCAL_EXEC_TIMEOUT: int = 120  # 本地沙箱执行总超时（秒）
    # 工件自动投递（execute 前后快照 + 自动 reveal）：大工作区/低带宽场景可关，
    # 关闭后 reveal_file/reveal_project 手动投递不受影响。
    ENABLE_ARTIFACT_DELIVERY: bool = True
    # 本地沙箱流式传输（fs_download_stream）总超时（秒）：单个 chunked POST
    # 装下整个文件，大文件按带宽计而非按块计——120s 的 exec 超时对 100MB 慢
    # 上行不够（10Mbps ≈ 110s+），流式专用窗口放宽到 10 分钟。
    SANDBOX_LOCAL_STREAM_TIMEOUT: int = 600
    SANDBOX_RESULTS_MAX_BYTES: int = 2097152  # 本地沙箱 results 回传 body 上限（字节，2 MiB）
    # 本地沙箱 daemon 最低连接版本（语义化比较）：低于即拒连（426），逼客户端 self-update
    SANDBOX_MIN_DAEMON_VERSION: str = "0.3.1"  # 0.3.1：Windows python3 shim 修复（复制 exe 找不到 stdlib）+ 输出 GBK 解码；0.3.0 及以下必须升级
    DAYTONA_API_KEY: str = ""
    DAYTONA_SERVER_URL: str = ""
    DAYTONA_TIMEOUT: int = 180
    DAYTONA_IMAGE: str = ""
    SANDBOX_GREP_TIMEOUT: int = 30
    DAYTONA_AUTO_STOP_INTERVAL: int = 5
    DAYTONA_AUTO_ARCHIVE_INTERVAL: int = 5
    DAYTONA_AUTO_DELETE_INTERVAL: int = 1440

    # E2B Settings
    E2B_API_KEY: str = ""
    E2B_TEMPLATE: str = "base"
    E2B_TIMEOUT: int = 3600
    E2B_AUTO_PAUSE: bool = True
    E2B_AUTO_RESUME: bool = True

    # CubeSandbox Settings
    CUBE_API_URL: str = "http://127.0.0.1:3000"
    CUBE_TEMPLATE: str = ""
    CUBE_PROXY_NODE_IP: str = ""
    CUBE_PROXY_PORT_HTTP: int = 80
    CUBE_SANDBOX_DOMAIN: str = "cube.app"
    CUBE_TIMEOUT: int = 3600
    CUBE_REQUEST_TIMEOUT: float = 120.0
    CUBE_AUTO_PAUSE: bool = True
    CUBE_AUTO_RESUME: bool = True
    CUBE_RESTART_POLICY: str = "OnFailure"

    # boxd Settings
    BOXD_API_KEY: str = ""
    BOXD_ORG: str = ""
    BOXD_REGION: str = ""
    BOXD_SNAPSHOT: str = ""
    BOXD_NAME_PREFIX: str = "lambchat"
    BOXD_TIMEOUT: int = 1800

    # Skills Settings
    ENABLE_SKILLS: bool = True
    SKILL_PROMPT_DESCRIPTION_THRESHOLD: int = 20

    # Code Interpreter Settings
    ENABLE_CODE_INTERPRETER: bool = False
    CODE_INTERPRETER_PTC_TOOLS: str = "web_search,web_fetch"

    # Computer Use（本地沙箱 daemon 驱动本机 GUI；需在系统设置给 LambChat.app
    # 授辅助功能+屏幕录制权限，未授权时工具返回结构化引导而非卡死）
    ENABLE_COMPUTER_USE: bool = True
    CODE_INTERPRETER_SNAPSHOT_KEY: str = ""

    # Model Pricing Settings（models.dev 价格同步 + USD 汇率换算）
    PRICING_MODELS_DEV_URL: str = "https://models.dev/api.json"
    PRICING_FX_RATES_URL: str = "https://open.er-api.com/v6/latest/USD"
    PRICING_SYNC_INTERVAL_HOURS: int = 24

    # LangSmith Tracing Settings
    LANGSMITH_TRACING: bool = False
    LANGSMITH_API_KEY: Optional[str] = None
    LANGSMITH_PROJECT: str = "lambchat"
    LANGSMITH_API_URL: str = "https://api.smith.langchain.com"
    LANGSMITH_SAMPLE_RATE: float = 1.0
    LANGFUSE_ENABLED: bool = False
    LANGFUSE_PUBLIC_KEY: Optional[str] = None
    LANGFUSE_SECRET_KEY: Optional[str] = None
    LANGFUSE_HOST: str = "http://localhost:3000"

    # JWT Authentication Settings
    JWT_SECRET_KEY: str = Field(default_factory=lambda: secrets.token_urlsafe(32))
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_HOURS: int = 24
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # S3 Storage Settings
    S3_ENABLED: bool = False
    S3_PROVIDER: str = "aws"
    S3_ENDPOINT_URL: Optional[str] = None
    S3_ACCESS_KEY: str = ""
    S3_SECRET_KEY: str = ""
    S3_REGION: str = "us-east-1"
    S3_BUCKET_NAME: str = ""
    S3_CUSTOM_DOMAIN: Optional[str] = None
    S3_PATH_STYLE: bool = False
    S3_MAX_FILE_SIZE: int = 10 * 1024 * 1024
    # reveal 文件 / 本地沙箱下载 / S3 内部上传共用的统一上限（环境变量
    # S3_INTERNAL_UPLOAD_MAX_SIZE 可覆盖；超限给显式 file_too_large 报错）
    S3_INTERNAL_UPLOAD_MAX_SIZE: int = 1024 * 1024 * 1024
    S3_PUBLIC_BUCKET: bool = False
    S3_PRESIGNED_URL_EXPIRES: int = 7 * 24 * 3600

    # File Upload Settings
    LOCAL_STORAGE_PATH: str = "./uploads"
    ENABLE_LOCAL_FILESYSTEM_FALLBACK: bool = True
    FILE_UPLOAD_MAX_SIZE_IMAGE: int = 100
    FILE_UPLOAD_MAX_SIZE_VIDEO: int = 200
    FILE_UPLOAD_MAX_SIZE_AUDIO: int = 50
    FILE_UPLOAD_MAX_SIZE_DOCUMENT: int = 50
    FILE_UPLOAD_MAX_FILES: int = 10

    # Frontend Settings
    FRONTEND_DEV_URL: str = ""
    # CORS 允许的来源白名单。allow_credentials=True 下 "*" 不安全，必须显式白名单。
    # 生产环境通过环境变量覆盖（JSON 数组，如 ALLOWED_ORIGINS='["https://app.example.com"]'）。
    # 默认覆盖本地开发 + Tauri/Capacitor 原生客户端。
    ALLOWED_ORIGINS: list = Field(
        default_factory=lambda: [
            "http://localhost:3000",
            "http://localhost:3001",
            "http://127.0.0.1:3000",
            "http://127.0.0.1:3001",
            "http://localhost:5173",
            "tauri://localhost",
            "https://tauri.localhost",
            "http://tauri.localhost",
            "capacitor://localhost",
            "http://localhost",
            # Capacitor 5+ Android 默认 androidScheme=https，WebView origin 为
            # https://localhost；缺失时移动端请求全被 CORS 拦（Failed to fetch）
            "https://localhost",
        ]
    )
    DEFAULT_AGENT: str = "search"
    DEFAULT_MODEL_ID: str = ""
    WELCOME_SUGGESTIONS: list = Field(
        default_factory=lambda: [
            {"icon": "🐍", "text": "Create a Python hello world script"},
            {"icon": "📁", "text": "List files in the workspace directory"},
            {"icon": "📄", "text": "Read the README.md file"},
            {"icon": "🔧", "text": "Help me write a shell script"},
        ]
    )
    DEFAULT_USER_ROLE: str = "user"
    ENABLE_REGISTRATION: bool = True
    ADMIN_CONTACT_EMAIL: str = ""
    ADMIN_CONTACT_URL: str = ""

    # OAuth Settings
    OAUTH_GOOGLE_ENABLED: bool = False
    OAUTH_GOOGLE_CLIENT_ID: str = ""
    OAUTH_GOOGLE_CLIENT_SECRET: str = ""
    OAUTH_GITHUB_ENABLED: bool = False
    OAUTH_GITHUB_CLIENT_ID: str = ""
    OAUTH_GITHUB_CLIENT_SECRET: str = ""
    OAUTH_APPLE_ENABLED: bool = False
    OAUTH_APPLE_CLIENT_ID: str = ""
    OAUTH_APPLE_CLIENT_SECRET: str = ""
    OAUTH_APPLE_TEAM_ID: str = ""
    OAUTH_APPLE_KEY_ID: str = ""

    # Cloudflare Turnstile Settings
    TURNSTILE_ENABLED: bool = False
    TURNSTILE_SITE_KEY: str = ""
    TURNSTILE_SECRET_KEY: str = ""
    TURNSTILE_REQUIRE_ON_LOGIN: bool = False
    TURNSTILE_REQUIRE_ON_REGISTER: bool = True
    TURNSTILE_REQUIRE_ON_PASSWORD_CHANGE: bool = True

    # Email Settings (Resend)
    EMAIL_ENABLED: bool = False
    RESEND_ACCOUNTS: Any = Field(default_factory=list)
    PASSWORD_RESET_EXPIRE_HOURS: int = 24
    REQUIRE_EMAIL_VERIFICATION: bool = False

    # Memory Settings (Master Switch)
    ENABLE_MEMORY: bool = False
    ENABLE_MEMORY_VFS: bool = False

    # Scheduled Task Settings
    ENABLE_SCHEDULED_TASK: bool = False

    # Web Push (VAPID) Settings
    VAPID_PUBLIC_KEY: str = ""
    VAPID_PRIVATE_KEY: str = ""
    VAPID_SUBJECT: str = "mailto:admin@example.com"

    # Native Memory Settings (MongoDB-backed, zero external deps)
    NATIVE_MEMORY_EMBEDDING_API_BASE: str = ""
    NATIVE_MEMORY_EMBEDDING_API_KEY: str = ""
    NATIVE_MEMORY_EMBEDDING_MODEL: str = "text-embedding-3-small"
    NATIVE_MEMORY_EMBEDDING_DIMENSIONS: int = 1536
    NATIVE_MEMORY_STALENESS_DAYS: int = 30
    NATIVE_MEMORY_INDEX_ENABLED: bool = True
    NATIVE_MEMORY_INDEX_CACHE_TTL: int = 300
    # Optional write-time injection of top relevant memories into the model
    # message. Disabled by default; the memory_recall tool remains the source
    # of detailed evidence.
    NATIVE_MEMORY_QUERY_CONTEXT_ENABLED: bool = False
    NATIVE_MEMORY_QUERY_CONTEXT_TOP_K: int = 3
    NATIVE_MEMORY_QUERY_CONTEXT_MAX_CHARS: int = 1200
    NATIVE_MEMORY_MODEL: str = ""
    NATIVE_MEMORY_COMPACTION_MODEL_ID: str = ""
    NATIVE_MEMORY_RERANK_MODEL: str = ""
    NATIVE_MEMORY_RERANK_API_BASE: str = ""
    NATIVE_MEMORY_RERANK_API_KEY: str = ""
    # 记忆 LLM 输出预算：0 = 不限制（默认，用模型默认上限）；思考型模型
    # 的 thinking 块会先吃预算，固定小上限会把结构化输出截断成解析失败
    NATIVE_MEMORY_MAX_TOKENS: int = 0
    NATIVE_MEMORY_INLINE_CONTENT_MAX_CHARS: int = 1200
    NATIVE_MEMORY_IMPORT_TOTAL_CONTENT_MAX_CHARS: int = 2_000_000
    NATIVE_MEMORY_COMPACTION_CONTENT_MAX_CHARS: int = 4000
    NATIVE_MEMORY_STORE_NAMESPACE: str = "memories"
    NATIVE_MEMORY_RECALL_MIN_SCORE: float = 0.3
    NATIVE_MEMORY_HYDRATE_CONCURRENCY: int = 4
    NATIVE_MEMORY_AUTO_COMPACT_ENABLED: bool = True
    NATIVE_MEMORY_AUTO_COMPACT_THRESHOLD: int = 40
    NATIVE_MEMORY_AUTO_COMPACT_INTERVAL_SECONDS: int = 43200
    NATIVE_MEMORY_AUTO_COMPACT_MIN_INTERVAL_SECONDS: int = 900
    NATIVE_MEMORY_MAX_AUTO_RETAIN_PER_DAY: int = 20
    # Legacy automatic query-context injection. Memory is recalled explicitly through
    # memory_recall; the compact index is controlled by NATIVE_MEMORY_INDEX_ENABLED.
    NATIVE_MEMORY_SELF_EVOLVE_ENABLED: bool = False
    NATIVE_MEMORY_SELF_EVOLVE_MAX_PER_NIGHT: int = 3
    NATIVE_MEMORY_SELF_EVOLVE_INTERVAL_SECONDS: int = 43200
    NATIVE_MEMORY_VECTOR_BACKEND: str = "mongo"
    NATIVE_MEMORY_QDRANT_URL: str = "http://127.0.0.1:6333"
    NATIVE_MEMORY_QDRANT_API_KEY: str = ""
    # Codex 式 Phase 1 会话提取（extraction.py）：空闲会话全量转录 → 结构化
    # raw_memory；认领租约 + 退避 + 每日限额控制成本。
    MEMORY_EXTRACTION_ENABLED: bool = True
    MEMORY_EXTRACTION_IDLE_SECONDS: int = 1800
    MEMORY_EXTRACTION_MAX_AGE_DAYS: int = 30
    MEMORY_EXTRACTION_MAX_SESSIONS_PER_PASS: int = 3
    MEMORY_EXTRACTION_MAX_ATTEMPTS: int = 3
    MEMORY_EXTRACTION_TRANSCRIPT_MAX_CHARS: int = 24_000
    MEMORY_EXTRACTION_INTERVAL_SECONDS: int = 900
    # System One 决策模型（TypeSafe Jev / 自托管 von，/v1/systemone 协议）：
    # 高频小判定独立客户端；base 为空 = 功能整体关闭。自托管 von 无鉴权可留空 key。
    SYSTEMONE_API_BASE: str = ""
    SYSTEMONE_API_KEY: str = ""
    SYSTEMONE_MODEL: str = "jev-latest"
    SYSTEMONE_TIMEOUT_SECONDS: float = 5.0
    # 记忆提取预门：off=关闭（默认）；shadow=只记录判定不生效；gate=P(值得记忆)
    # 低于阈值时跳过 LLM 提取（判定失败一律走 LLM，fail-open）
    MEMORY_EXTRACTION_SYSTEMONE_MODE: str = "off"
    MEMORY_EXTRACTION_SYSTEMONE_GATE_THRESHOLD: float = 0.35
    # 提取时对 context 域做 System One 第二意见（只记日志不改写，攒纠偏 ground truth）
    MEMORY_EXTRACTION_SYSTEMONE_CONTEXT_SHADOW: bool = False
    # 写时语义去重仲裁：off=沿用 0.88 单阈值；shadow=只记录仲裁结果不生效；
    # arbitrate=灰区 [gray_low, gray_high) 交给 System One 判同条，≥gray_high 直接
    # 同条，<gray_low 直接新建；判定失败回退 0.88 规则
    MEMORY_DEDUP_SYSTEMONE_MODE: str = "off"
    MEMORY_DEDUP_SYSTEMONE_GRAY_LOW: float = 0.75
    MEMORY_DEDUP_SYSTEMONE_GRAY_HIGH: float = 0.92
    MEMORY_DEDUP_SYSTEMONE_SAME_THRESHOLD: float = 0.8
    # web_search 结果 System One 相关性预筛：off=不过滤（默认）；shadow=只记录
    # 判定分布；filter=相关性 < 阈值的结果丢弃（每调用至少保留最优一条）
    WEB_SEARCH_SYSTEMONE_MODE: str = "off"
    WEB_SEARCH_SYSTEMONE_RELEVANCE_THRESHOLD: float = 0.05

    # Audio transcription tool settings
    ENABLE_AUDIO_TRANSCRIPTION: bool = False
    AUDIO_TRANSCRIPTION_API_KEY: str = ""
    AUDIO_TRANSCRIPTION_BASE_URL: str = ""
    AUDIO_TRANSCRIPTION_MODEL: str = "gpt-4o-mini-transcribe"
    AUDIO_TRANSCRIPTION_MAX_DOWNLOAD_BYTES: int = 50 * 1024 * 1024

    # Document parse tool settings（多提供商：Mistral OCR / MinerU / Azure DI /
    # docling-serve / PaddleOCR-VL / Tika，形态对齐 web_search）
    ENABLE_DOCUMENT_PARSE: bool = False
    DOCUMENT_PARSE_PROVIDER: str = "auto"
    DOCUMENT_PARSE_MISTRAL_API_KEY: str = ""
    DOCUMENT_PARSE_MISTRAL_BASE_URL: str = "https://api.mistral.ai"
    DOCUMENT_PARSE_MISTRAL_MODEL: str = "mistral-ocr-latest"
    DOCUMENT_PARSE_MINERU_API_MODE: str = "cloud"
    DOCUMENT_PARSE_MINERU_API_URL: str = ""
    DOCUMENT_PARSE_MINERU_API_KEY: str = ""
    DOCUMENT_PARSE_AZURE_ENDPOINT: str = ""
    DOCUMENT_PARSE_AZURE_KEY: str = ""
    DOCUMENT_PARSE_AZURE_MODEL: str = "prebuilt-read"
    DOCUMENT_PARSE_DOCLING_URL: str = ""
    DOCUMENT_PARSE_DOCLING_API_KEY: str = ""
    DOCUMENT_PARSE_PADDLEOCR_URL: str = ""
    DOCUMENT_PARSE_PADDLEOCR_TOKEN: str = ""
    DOCUMENT_PARSE_TIKA_URL: str = ""
    DOCUMENT_PARSE_MAX_DOWNLOAD_BYTES: int = 50 * 1024 * 1024
    DOCUMENT_PARSE_MAX_OUTPUT_CHARS: int = 200_000
    DOCUMENT_PARSE_MAX_IMAGES: int = 20

    # Web search tool settings（多 key 用英文逗号分隔，round-robin 轮询）。
    # 默认挂载为系统内置工具：未配置任何 provider 时工具返回
    # web_search_no_provider_configured 引导配置，而不是不挂载
    ENABLE_WEB_SEARCH: bool = True
    WEB_SEARCH_PROVIDER: str = "auto"
    ANYSEARCH_API_KEYS: str = ""
    DEEPSEEK_API_KEYS: str = ""
    TAVILY_API_KEYS: str = ""
    BRAVE_API_KEYS: str = ""
    SEARXNG_BASE_URL: str = ""
    SEARXNG_API_KEY: str = ""
    KEENABLE_API_KEY: str = ""
    SPECSTREAM_API_KEYS: str = ""
    TINYFISH_API_KEYS: str = ""

    # Web fetch tool settings（各家 key 英文逗号分隔轮询；direct 无需 key）。
    # 默认挂载：direct 供应商零 key 可用
    ENABLE_WEB_FETCH: bool = True
    WEB_FETCH_PROVIDER: str = "auto"
    JINA_API_KEYS: str = ""
    FIRECRAWL_BASE_URL: str = ""
    FIRECRAWL_API_KEYS: str = ""
    EXA_API_KEYS: str = ""
    WEB_FETCH_MAX_CHARS: int = 32768

    # Image analysis tool settings
    ENABLE_IMAGE_ANALYSIS: bool = False
    IMAGE_ANALYSIS_MODEL_ID: str = ""
    IMAGE_ANALYSIS_TIMEOUT_SECONDS: int = 600
    IMAGE_ANALYSIS_MAX_ATTEMPTS: int = 3
    IMAGE_ANALYSIS_RETRY_DELAY: float = 1.0

    # Video analysis tool settings（与图片分析同开关挂载；未配模型回落
    # IMAGE_ANALYSIS_MODEL_ID。字节上限硬限：base64 ×4/3 不打爆请求体）
    VIDEO_ANALYSIS_MODEL_ID: str = ""
    VIDEO_ANALYSIS_TIMEOUT_SECONDS: int = 600
    VIDEO_ANALYSIS_MAX_ATTEMPTS: int = 3
    VIDEO_ANALYSIS_RETRY_DELAY: float = 1.0
    VIDEO_ANALYSIS_INLINE_MAX_BYTES: int = 16 * 1024 * 1024
    VIDEO_ANALYSIS_MAX_BYTES: int = 200 * 1024 * 1024

    # Image generation tool settings
    ENABLE_IMAGE_GENERATION: bool = False
    IMAGE_GENERATION_API_KEY: str = ""
    IMAGE_GENERATION_BASE_URL: str = "https://api.openai.com/v1"
    IMAGE_GENERATION_MODEL: str = "gpt-image-2"
    # 多模型可选清单（[{name, description}]，首个为默认）；为空时回落单模型
    # IMAGE_GENERATION_MODEL。设置热更新 + 工具按请求重建 schema，改配置即生效。
    IMAGE_GENERATION_MODELS: Any = Field(default_factory=list)
    IMAGE_GENERATION_TIMEOUT: int = 120  # 生图 API read timeout（两次数据读取间最大空闲间隔）
    # 生图 HTTP 超时细粒度控制（秒）。带宽差时可调大 write/download 相关值。
    IMAGE_API_CONNECT_TIMEOUT: float = 15.0  # TCP 连接建立超时
    IMAGE_API_WRITE_TIMEOUT: float = 120.0  # 发送请求体超时（含上传参考图）
    IMAGE_API_POOL_TIMEOUT: float = 10.0  # 从连接池获取连接的等待超时
    IMAGE_DOWNLOAD_TIMEOUT: float = 180.0  # 下载参考图 read timeout
    IMAGE_DOWNLOAD_WRITE_TIMEOUT: float = 120.0  # 下载参考图 write timeout
    # 连接池大小
    IMAGE_API_MAX_CONNECTIONS: int = 20
    IMAGE_API_MAX_KEEPALIVE_CONNECTIONS: int = 5

    _jwt_secret_key_generated: bool = PrivateAttr(False)
    _mcp_encryption_salt_generated: bool = PrivateAttr(False)
    _vapid_keys_generated: bool = PrivateAttr(False)

    model_config = {
        "env_file": str(PROJECT_ROOT / ".env"),
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)

        # Generate random JWT_SECRET_KEY if not set or using placeholder
        if not self.JWT_SECRET_KEY or self.JWT_SECRET_KEY == "your-secret-key-change-in-production":
            self.JWT_SECRET_KEY = secrets.token_urlsafe(32)
            self._jwt_secret_key_generated = True
            logger.warning(
                "JWT_SECRET_KEY not set or using placeholder value. "
                f"Generated random secret key: {self.JWT_SECRET_KEY[:8]}..."
            )
        # Expand short JWT_SECRET_KEY to meet minimum length requirement
        elif len(self.JWT_SECRET_KEY) < JWT_SECRET_KEY_MIN_LENGTH:
            original_key = self.JWT_SECRET_KEY
            self.JWT_SECRET_KEY = expand_jwt_secret_key(self.JWT_SECRET_KEY)
            logger.warning(
                f"JWT_SECRET_KEY too short ({len(original_key)} bytes). "
                f"Expanded to meet minimum {JWT_SECRET_KEY_MIN_LENGTH} bytes requirement. "
                f"Expanded key prefix: {self.JWT_SECRET_KEY[:8]}..."
            )

        # Generate random MCP_ENCRYPTION_SALT if not set
        if not self.MCP_ENCRYPTION_SALT:
            self.MCP_ENCRYPTION_SALT = secrets.token_urlsafe(16)
            self._mcp_encryption_salt_generated = True
            logger.info("MCP_ENCRYPTION_SALT not set, generated random salt")
        # Expand short MCP_ENCRYPTION_SALT to meet minimum length requirement
        elif len(self.MCP_ENCRYPTION_SALT) < MCP_ENCRYPTION_SALT_MIN_LENGTH:
            original_salt = self.MCP_ENCRYPTION_SALT
            self.MCP_ENCRYPTION_SALT = expand_encryption_salt(self.MCP_ENCRYPTION_SALT)
            logger.warning(
                f"MCP_ENCRYPTION_SALT too short ({len(original_salt)} bytes). "
                f"Expanded to meet minimum {MCP_ENCRYPTION_SALT_MIN_LENGTH} bytes requirement. "
                f"Expanded salt prefix: {self.MCP_ENCRYPTION_SALT[:8]}..."
            )

        # Auto-generate VAPID keys for Web Push if not configured
        if not self.VAPID_PUBLIC_KEY and not self.VAPID_PRIVATE_KEY:
            try:
                from cryptography.hazmat.primitives.asymmetric import ec
                from cryptography.hazmat.primitives.serialization import (
                    Encoding,
                    NoEncryption,
                    PrivateFormat,
                    PublicFormat,
                )

                private_key = ec.generate_private_key(ec.SECP256R1())
                # pywebpush expects base64url-encoded DER of PKCS8 private key
                priv_der = private_key.private_bytes(
                    Encoding.DER, PrivateFormat.PKCS8, NoEncryption()
                )
                # Browsers expect the VAPID public key as an uncompressed P-256
                # point (0x04 + X + Y), base64url encoded.
                pub_raw = private_key.public_key().public_bytes(
                    Encoding.X962, PublicFormat.UncompressedPoint
                )
                import base64

                self.VAPID_PRIVATE_KEY = base64.urlsafe_b64encode(priv_der).decode()
                self.VAPID_PUBLIC_KEY = base64.urlsafe_b64encode(pub_raw).decode()
                self._vapid_keys_generated = True
                logger.info(
                    "VAPID keys not configured, auto-generated ECDSA P-256 key pair. "
                    "Keys will be persisted to database on startup."
                )
            except Exception as e:
                logger.warning("Failed to auto-generate VAPID keys: %s", e)

        # Set version info from git (if not already set via env)
        if self.GIT_TAG is None:
            self.GIT_TAG = GIT_TAG
        if self.COMMIT_HASH is None:
            self.COMMIT_HASH = COMMIT_HASH
        if self.BUILD_TIME is None:
            self.BUILD_TIME = os.environ.get("BUILD_TIME")

        # Sync LangSmith settings to os.environ (required by langsmith SDK)
        self.sync_tracing_env()

    def sync_tracing_env(self) -> None:
        """把 LangSmith/Langfuse 配置双向同步到 os.environ（SDK 读 env）。

        __init__ 期调用一次（OS env/.env 权威）；initialize_settings 在 DB
        加载后、refresh_settings 在运行时面板修改后重放，使 UI 配置真正
        生效。双向：关闭/置空即清除对应 env，避免残留旧值让 tracer 误开。
        """
        if self.LANGSMITH_TRACING:
            os.environ["LANGSMITH_TRACING"] = "true"
        else:
            os.environ.pop("LANGSMITH_TRACING", None)
        if self.LANGSMITH_API_KEY:
            os.environ["LANGSMITH_API_KEY"] = self.LANGSMITH_API_KEY
        else:
            os.environ.pop("LANGSMITH_API_KEY", None)
        if self.LANGSMITH_PROJECT:
            os.environ["LANGSMITH_PROJECT"] = self.LANGSMITH_PROJECT
        if self.LANGSMITH_API_URL:
            os.environ["LANGSMITH_API_URL"] = self.LANGSMITH_API_URL
        if self.LANGSMITH_SAMPLE_RATE:
            os.environ["LANGSMITH_SAMPLE_RATE"] = str(self.LANGSMITH_SAMPLE_RATE)

        if self.LANGFUSE_ENABLED:
            os.environ["LANGFUSE_ENABLED"] = "true"
        else:
            os.environ.pop("LANGFUSE_ENABLED", None)
        if self.LANGFUSE_PUBLIC_KEY:
            os.environ["LANGFUSE_PUBLIC_KEY"] = self.LANGFUSE_PUBLIC_KEY
        else:
            os.environ.pop("LANGFUSE_PUBLIC_KEY", None)
        if self.LANGFUSE_SECRET_KEY:
            os.environ["LANGFUSE_SECRET_KEY"] = self.LANGFUSE_SECRET_KEY
        else:
            os.environ.pop("LANGFUSE_SECRET_KEY", None)
        if self.LANGFUSE_HOST:
            os.environ["LANGFUSE_HOST"] = self.LANGFUSE_HOST

    @field_validator("DEBUG", mode="before")
    @classmethod
    def _normalize_debug_mode(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value

        normalized = value.strip().lower()
        if normalized in {"release", "prod", "production"}:
            return False
        if normalized in {"debug", "dev", "development"}:
            return True
        return value

    def get_s3_config(self) -> "S3Config":
        """Get S3 storage configuration."""
        from src.infra.storage.s3 import S3Config, S3Provider

        provider_map = {
            "aws": S3Provider.AWS,
            "aliyun": S3Provider.ALIYUN,
            "tencent": S3Provider.TENCENT,
            "minio": S3Provider.MINIO,
            "custom": S3Provider.CUSTOM,
            "local": S3Provider.LOCAL,
        }
        provider = provider_map.get(self.S3_PROVIDER.lower(), S3Provider.AWS)

        return S3Config(
            provider=provider,
            endpoint_url=self.S3_ENDPOINT_URL,
            access_key=self.S3_ACCESS_KEY,
            secret_key=self.S3_SECRET_KEY,
            region=self.S3_REGION,
            bucket_name=self.S3_BUCKET_NAME,
            custom_domain=self.S3_CUSTOM_DOMAIN,
            path_style=self.S3_PATH_STYLE,
            max_file_size=self.S3_MAX_FILE_SIZE,
            internal_max_upload_size=self.S3_INTERNAL_UPLOAD_MAX_SIZE,
            presigned_url_expires=self.S3_PRESIGNED_URL_EXPIRES,
            storage_path=self.LOCAL_STORAGE_PATH,
        )

    @property
    def postgres_url(self) -> str:
        """Construct PostgreSQL connection URL from components."""
        return f"postgresql://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"

    @property
    def checkpoint_postgres_url(self) -> str:
        """Construct checkpoint PostgreSQL connection URL. Falls back to shared POSTGRES_* when CHECKPOINT_PG_HOST is empty."""
        host = self.CHECKPOINT_PG_HOST or self.POSTGRES_HOST
        port = self.CHECKPOINT_PG_PORT
        user = self.CHECKPOINT_PG_USER or self.POSTGRES_USER
        password = self.CHECKPOINT_PG_PASSWORD or self.POSTGRES_PASSWORD
        db = self.CHECKPOINT_PG_DB or self.POSTGRES_DB
        return f"postgresql://{user}:{password}@{host}:{port}/{db}"


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()


# Global settings instance
settings = get_settings()
