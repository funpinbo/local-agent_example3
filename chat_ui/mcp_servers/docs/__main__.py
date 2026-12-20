"""python -m chat_ui.mcp_servers.docs  [--port 8302]"""

import argparse
import os

import uvicorn

from chat_ui.agent.mcp_host import load_env_file
from chat_ui.mcp_servers.docs.server import app

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8302)
    args = ap.parse_args()
    for k, v in load_env_file().items():          # .env의 DOCS_MCP_KEY (선택)
        os.environ.setdefault(k, v)
    uvicorn.run(app(), host="127.0.0.1", port=args.port)
