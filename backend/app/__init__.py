"""
MiroFish Backend - Flask应用工厂
"""

import json
import os
import warnings

# 抑制 multiprocessing resource_tracker 的警告（来自第三方库如 transformers）
# 需要在所有其他导入之前设置
warnings.filterwarnings("ignore", message=".*resource_tracker.*")

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

from .config import Config
from .utils.logger import setup_logger, get_logger


def create_app(config_class=Config):
    """Flask应用工厂函数"""
    app = Flask(__name__)
    app.config.from_object(config_class)
    
    # 设置JSON编码：确保中文直接显示（而不是 \uXXXX 格式）
    # Flask >= 2.3 使用 app.json.ensure_ascii，旧版本使用 JSON_AS_ASCII 配置
    if hasattr(app, 'json') and hasattr(app.json, 'ensure_ascii'):
        app.json.ensure_ascii = False
    
    # 设置日志
    logger = setup_logger('mirofish')
    
    # 只在 reloader 子进程中打印启动信息（避免 debug 模式下打印两次）
    is_reloader_process = os.environ.get('WERKZEUG_RUN_MAIN') == 'true'
    debug_mode = app.config.get('DEBUG', False)
    should_log_startup = not debug_mode or is_reloader_process
    
    if should_log_startup:
        logger.info("=" * 50)
        logger.info("MiroFish Backend 启动中...")
        logger.info("=" * 50)
    
    # 启用CORS
    CORS(app, resources={r"/api/*": {"origins": "*"}})
    
    # 注册模拟进程清理函数（确保服务器关闭时终止所有模拟进程）
    from .services.simulation_runner import SimulationRunner
    SimulationRunner.register_cleanup()
    if should_log_startup:
        logger.info("已注册模拟进程清理函数")
    
    # API 访问控制（配置 MIROFISH_API_TOKEN 后生效；未配置时不鉴权）
    from .utils.auth import enforce_api_token

    @app.before_request
    def require_api_token():
        return enforce_api_token()

    # 请求日志中间件
    @app.before_request
    def log_request():
        logger = get_logger('mirofish.request')
        logger.debug(f"请求: {request.method} {request.path}")
        if request.content_type and 'json' in request.content_type:
            logger.debug(f"请求体: {request.get_json(silent=True)}")
    
    @app.after_request
    def log_response(response):
        logger = get_logger('mirofish.request')
        logger.debug(f"响应: {response.status_code}")
        return response
    
    # 注册蓝图
    from .api import graph_bp, simulation_bp, report_bp
    app.register_blueprint(graph_bp, url_prefix='/api/graph')
    app.register_blueprint(simulation_bp, url_prefix='/api/simulation')
    app.register_blueprint(report_bp, url_prefix='/api/report')
    
    # 健康检查 / 就绪检查（不鉴权，供容器探针与运维使用）
    @app.route('/health')
    def health():
        from .api.system import health_payload

        payload = health_payload()
        return jsonify(payload), (200 if payload.get('ready') else 503)

    # 前端构建产物同源托管（对外部署用；开发模式下没有 dist 就不注册路由）
    dist_dir = os.environ.get('FRONTEND_DIST') or os.path.abspath(
        os.path.join(os.path.dirname(__file__), '..', '..', 'frontend', 'dist')
    )
    if os.path.isfile(os.path.join(dist_dir, 'index.html')):
        dist_root = os.path.abspath(dist_dir)

        def render_index():
            """SPA index：运行时把第一个 API Token 注入 window.__MIROFISH_TOKEN__。

            离线安装器在目标机生成 Token 后无需重建前端：前端 axios 优先读这个全局变量。
            """
            with open(os.path.join(dist_root, 'index.html'), encoding='utf-8') as handle:
                html = handle.read()
            token = (os.environ.get('MIROFISH_API_TOKEN') or '').split(',')[0].strip()
            if token and '</head>' in html:
                snippet = f'<script>window.__MIROFISH_TOKEN__={json.dumps(token)};</script>'
                html = html.replace('</head>', snippet + '</head>', 1)
            response = app.response_class(html, mimetype='text/html')
            response.headers['Cache-Control'] = 'no-store'
            return response

        @app.route('/', defaults={'path': ''})
        @app.route('/<path:path>')
        def serve_frontend(path):
            if path == 'api' or path.startswith('api/'):
                return jsonify({'success': False, 'error': 'Not Found'}), 404
            candidate = os.path.abspath(os.path.join(dist_root, path))
            if path and candidate.startswith(dist_root + os.sep) and os.path.isfile(candidate):
                return send_from_directory(dist_root, path)
            return render_index()

        if should_log_startup:
            logger.info(f"前端静态托管: {dist_root}")
    
    if should_log_startup:
        logger.info(f"图谱后端: {Config.GRAPH_BACKEND}（local=SQLite+FTS5+向量；zep=Zep Cloud）")
        logger.info("MiroFish Backend 启动完成")
    
    return app

