import argparse
import getpass
import sys

import httpx
import uvicorn

from .config import DEFAULT_PORT, data_dir, local_key


def main():
    parser = argparse.ArgumentParser(description="Mixamo API for the current Mac user")
    parser.add_argument("command", choices=["serve", "login", "status", "key-path"])
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    root = data_dir()
    key = local_key(root)
    if args.command == "serve":
        from .app import create_app
        uvicorn.run(create_app(root), host="127.0.0.1", port=args.port, access_log=False)
        return
    if args.command == "key-path":
        print(root / "local.key")
        return
    url = f"http://127.0.0.1:{args.port}/v1/session"
    try:
        with httpx.Client(headers={"X-API-Key": key}, trust_env=False, timeout=25) as client:
            if args.command == "login":
                if not sys.stdin.isatty():
                    parser.exit(2, "Open a terminal to enter your Mixamo token privately.\n")
                token = getpass.getpass("Mixamo session token (input hidden): ").strip()
                response = client.put(url, json={"token": token})
            else:
                response = client.get(url)
            print(response.text)
            if response.is_error:
                sys.exit(1)
    except httpx.RequestError:
        parser.exit(1, "Local service unavailable. Start mixamo-local serve first.\n")


if __name__ == "__main__":
    main()
