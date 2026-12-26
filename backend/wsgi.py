"""WSGI 入口（生产部署用）。

单进程多线程：LocalGraphStore 的连接/缓存与 SimulationRunner 的运行态都在进程内，
多 worker 会各自持有连接且互相看不到运行中的模拟，所以必须 `--workers 1`。

  waitress-serve --listen=0.0.0.0:5001 --threads=8 wsgi:app
  # 或：gunicorn -w 1 --threads 8 -b 0.0.0.0:5001 wsgi:app
"""

from app import create_app

app = create_app()
