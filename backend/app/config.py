"""\n配置管理\n统一从项目根目录的 .env 文件加载配置\n"""

import os
from dotenv import load_dotenv

# 加载项目根目录的 .env 文件
# 路径: MiroFish/.env (相对于 backend/app/config.py)
project_root_env = os.path.join(os.path.dirname(__file__), '../../.env')

if os.path.exists(project_root_env):
    load_dotenv(project_root_env, override=True)
else:
    # 如果根目录没有 .env，尝试加载环境变量（用于生产环境）
    load_dotenv(override=True)


class Config:
    """Flask配置类"""
    
    # Flask配置
    SECRET_KEY = os.environ.get('SECRET_KEY', 'mirofish-secret-key')
    DEBUG = os.environ.get('FLASK_DEBUG', 'False').lower() == 'true'
    
    # JSON配置 - 禁用ASCII转义，让中文直接显示
    JSON_AS_ASCII = False
    
    # LLM配置（统一使用OpenAI格式）
    LLM_API_KEY = os.environ.get('LLM_API_KEY')
    LLM_BASE_URL = os.environ.get('LLM_BASE_URL', 'https://api.openai.com/v1')
    LLM_MODEL_NAME = os.environ.get('LLM_MODEL_NAME', 'gpt-4o-mini')
    # 可选：思考型模型的思考强度（如 none 关闭思考）；留空则不发送该参数
    LLM_REASONING_EFFORT = (os.environ.get('LLM_REASONING_EFFORT') or '').strip() or None

    # 可选：embedding 模型（配置后启用向量混合检索；留空则仅 FTS5）
    EMBEDDING_MODEL = (os.environ.get('EMBEDDING_MODEL') or '').strip()
    EMBEDDING_API_KEY = os.environ.get('EMBEDDING_API_KEY') or os.environ.get('LLM_API_KEY')
    EMBEDDING_BASE_URL = os.environ.get('EMBEDDING_BASE_URL') or os.environ.get(
        'LLM_BASE_URL', 'https://api.openai.com/v1'
    )
    # 单次 embeddings 请求的文本条数上限（DashScope 兼容网关为 10；OpenAI 可调大）
    EMBEDDING_BATCH_SIZE = max(1, int(os.environ.get('EMBEDDING_BATCH_SIZE') or 10))

    # 可选：cross-encoder 重排模型（配置后 local 后端对候选精排；留空则仅 RRF）
    RERANK_MODEL = (os.environ.get('RERANK_MODEL') or '').strip()
    RERANK_API_KEY = os.environ.get('RERANK_API_KEY') or os.environ.get('LLM_API_KEY')
    RERANK_BASE_URL = os.environ.get('RERANK_BASE_URL') or os.environ.get(
        'LLM_BASE_URL', 'https://api.openai.com/v1'
    )
    
    # Zep配置
    ZEP_API_KEY = os.environ.get('ZEP_API_KEY')

    # 图谱后端：local=本地 SQLite + FTS5 + 向量（默认，无需 ZEP_API_KEY）；zep=Zep Cloud
    SUPPORTED_GRAPH_BACKENDS = ('local', 'zep')
    GRAPH_BACKEND = (os.environ.get('GRAPH_BACKEND') or 'local').strip().lower()
    
    # 文件上传配置
    MAX_CONTENT_LENGTH = 50 * 1024 * 1024  # 50MB
    UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), '../uploads')
    GRAPH_DB_PATH = os.environ.get('GRAPH_DB_PATH') or os.path.join(
        UPLOAD_FOLDER, 'graphs', 'local_graph.sqlite3'
    )
    ALLOWED_EXTENSIONS = {'pdf', 'md', 'txt', 'markdown'}
    
    # 文本处理配置
    DEFAULT_CHUNK_SIZE = 500  # 默认切块大小
    DEFAULT_CHUNK_OVERLAP = 50  # 默认重叠大小
    
    # OASIS模拟配置
    OASIS_DEFAULT_MAX_ROUNDS = int(os.environ.get('OASIS_DEFAULT_MAX_ROUNDS', '10'))
    OASIS_SIMULATION_DATA_DIR = os.path.join(os.path.dirname(__file__), '../uploads/simulations')
    
    # OASIS平台可用动作配置
    OASIS_TWITTER_ACTIONS = [
        'CREATE_POST', 'LIKE_POST', 'REPOST', 'FOLLOW', 'DO_NOTHING', 'QUOTE_POST'
    ]
    OASIS_REDDIT_ACTIONS = [
        'LIKE_POST', 'DISLIKE_POST', 'CREATE_POST', 'CREATE_COMMENT',
        'LIKE_COMMENT', 'DISLIKE_COMMENT', 'SEARCH_POSTS', 'SEARCH_USER',
        'TREND', 'REFRESH', 'DO_NOTHING', 'FOLLOW', 'MUTE'
    ]
    
    # Report Agent配置
    REPORT_AGENT_MAX_TOOL_CALLS = int(os.environ.get('REPORT_AGENT_MAX_TOOL_CALLS', '5'))
    REPORT_AGENT_MAX_REFLECTION_ROUNDS = int(os.environ.get('REPORT_AGENT_MAX_REFLECTION_ROUNDS', '2'))
    REPORT_AGENT_TEMPERATURE = float(os.environ.get('REPORT_AGENT_TEMPERATURE', '0.5'))
    
    @classmethod
    def requires_zep(cls) -> bool:
        """当前后端是否需要 Zep Cloud 凭据。"""

        return cls.GRAPH_BACKEND == 'zep'

    @classmethod
    def validate(cls) -> list[str]:
        """验证必要配置"""
        errors: list[str] = []
        if not cls.LLM_API_KEY:
            errors.append("LLM_API_KEY 未配置")
        if cls.requires_zep() and not cls.ZEP_API_KEY:
            errors.append("ZEP_API_KEY 未配置")
        if os.environ.get("ZEP_API_URL"):
            errors.append("ZEP_API_URL 不受支持；MiroFish 仅连接 Zep Cloud")
        if cls.GRAPH_BACKEND not in cls.SUPPORTED_GRAPH_BACKENDS:
            errors.append(
                f"GRAPH_BACKEND={cls.GRAPH_BACKEND!r} 不受支持"
                f"（当前仅支持 {', '.join(cls.SUPPORTED_GRAPH_BACKENDS)}）"
            )
        if cls.DEBUG:
            import warnings
            warnings.warn("Flask DEBUG mode is enabled. Do not use in production.", RuntimeWarning)
        return errors
