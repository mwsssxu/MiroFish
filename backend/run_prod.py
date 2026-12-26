"""生产启动入口：waitress 单进程多线程（对外部署 / Docker 用）。

单进程是硬要求：LocalGraphStore 的 SQLite 连接/缓存与 SimulationRunner 的运行态都在进程内，
多 worker 会各持一个连接且互相看不到运行中的模拟。
"""

import os

from waitress import serve

from app import create_app
from app.config import Config


def main():
    errors = Config.validate()
    if errors:
        print("配置错误:")
        for error in errors:
            print(f"  - {error}")
        raise SystemExit(1)
    host = os.environ.get("FLASK_HOST", "0.0.0.0")
    port = int(os.environ.get("FLASK_PORT", "5001"))
    threads = int(os.environ.get("MIROFISH_THREADS", "8"))
    app = create_app()
    print(
        f"MiroFish 生产服务启动: http://{host}:{port} "
        f"(threads={threads}, backend={Config.GRAPH_BACKEND})"
    )
    serve(app, host=host, port=port, threads=threads)


if __name__ == "__main__":
    main()
