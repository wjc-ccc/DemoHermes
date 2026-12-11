"""启动黄金原文与问题只读浏览器：python scripts/serve_golden_dashboard.py。"""
from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.golden_data import DataNotFound, GoldenData
from scripts.daily_eval_view import DailyEvalView


def make_server(database, *, port=8765, evals_root=None):
    dashboard = GoldenData(database)
    daily = DailyEvalView(evals_root or ROOT / "data/evals")
    static = ROOT / "frontend/golden-dashboard"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            # 正常请求不逐条打印，错误保留在页面和HTTP响应中。
            return

        def send(self, status, value, mime="application/json; charset=utf-8"):
            body = json.dumps(value, ensure_ascii=False).encode("utf-8") if isinstance(value, dict) else value
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            route = urlsplit(self.path)
            params = {key: values[-1] for key, values in parse_qs(route.query).items()}
            try:
                if route.path == "/api/health":
                    return self.send(200, dict(status="ok", read_only=True))
                if route.path == "/api/datasets":
                    return self.send(200, dict(datasets=[dict(dataset_id="golden", kind="golden", title="黄金长短轨迹")]
                                               + daily.datasets()))
                if route.path == "/api/daily-overview":
                    return self.send(200, daily.overview(params.get("dataset_id", "")))
                if route.path == "/api/daily-case":
                    return self.send(200, daily.case(params.get("dataset_id", ""), params.get("case_id", "")))
                if route.path == "/api/daily-task":
                    return self.send(200, daily.task(params.get("dataset_id", ""), params.get("task_id", "")))
                if route.path == "/api/daily-source":
                    return self.send(200, daily.source(params.get("dataset_id", ""), params.get("card_id", ""),
                        params.get("source_type", ""), params.get("source_id", "")))
                if route.path == "/api/overview":
                    return self.send(200, dashboard.overview())
                if route.path == "/api/evaluation":
                    return self.send(200, dashboard.evaluation(params.get("run_id") or None))
                if route.path == "/api/eval-answer" and params.get('task_id'):
                    return self.send(200, dashboard.eval_answer(params['task_id']))
                if route.path == "/api/scenario":
                    allowed = {key: value for key, value in params.items() if key in ("scenario_id", "variant", "checkpoint_id", "offset")}
                    if "scenario_id" not in allowed:
                        return self.send(400, dict(error="请选择场景"))
                    return self.send(200, dashboard.scenario(**allowed))
                if route.path == "/api/message":
                    if not all(params.get(key) for key in ("raw_hash", "message_id", "checkpoint_id")):
                        return self.send(400, dict(error="缺少原文、消息或检查点标识"))
                    return self.send(200, dashboard.message(params["raw_hash"], params["message_id"], params["checkpoint_id"]))
                assets = {"/": ("index.html", "text/html; charset=utf-8"), "/index.html": ("index.html", "text/html; charset=utf-8"),
                          "/styles.css": ("styles.css", "text/css; charset=utf-8"), "/app.js": ("app.js", "application/javascript; charset=utf-8")}
                if route.path not in assets:
                    return self.send(404, dict(error="页面不存在"))
                filename, mime = assets[route.path]
                return self.send(200, (static / filename).read_bytes(), mime)
            except DataNotFound as exc:
                self.send(404, dict(error=str(exc)))
            except ValueError as exc:
                self.send(400, dict(error=str(exc)))
            except Exception:
                self.send(500, dict(error="读取数据失败，请检查数据库路径及结构"))

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=ROOT / "data/evals/complex-300k-v2-final-answer.db")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--evals-root", type=Path, default=ROOT / "data/evals")
    args = parser.parse_args()
    server = make_server(args.database, port=args.port, evals_root=args.evals_root)
    print(f"黄金数据只读浏览器：http://127.0.0.1:{server.server_port}（不调用模型）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
