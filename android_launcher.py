import os
import threading
import uvicorn

_started = False


def start_bot_server(data_dir: str, port: int = 8785):
    global _started
    if _started:
        return
    _started = True
    os.makedirs(data_dir, exist_ok=True)
    os.environ["OGIMIDAS_CHAQUOPY"] = "1"
    os.environ["OGIMIDAS_DATA_DIR"] = data_dir
    os.environ["OGIMIDAS_DB_PATH"] = os.path.join(data_dir, "ogimidas_users.db")

    def _run():
        import server
        uvicorn.run(server.app, host="127.0.0.1", port=port, log_level="warning")

    t = threading.Thread(target=_run, daemon=True)
    t.start()
