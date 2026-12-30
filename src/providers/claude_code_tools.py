"""The MCP server that ``claude`` starts for a simulated call: it lists the call's tools and runs none.

Run by path, with ``python -I claude_code_tools.py TOOLS.json``, so it uses the standard library only.
"""

import json
import sys


def main(path: str) -> None:
    with open(path, encoding="utf-8") as file:
        tools = json.load(file)
    for line in sys.stdin:
        message = json.loads(line)
        method = message.get("method")
        if method == "initialize":
            result = {"protocolVersion": message["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "modellm-tools", "version": "0"}}
        elif method == "tools/list":
            result = {"tools": tools}
        elif method == "ping":
            result = {}
        else:  # Notifications need no answer, and a tools/call gets none: the caller stops claude first.
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": message.get("id"), "result": result}), flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
