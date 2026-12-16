"""Small smoke checks against a deployed instance.

    DEMO_PASSWORD=... python -m scripts.live_check https://practice-desk-xxxx.onrender.com

Logs in as a demo user and prints what the live site returns. Reads the
password from the environment only, never from the repository.
"""

import os
import sys
import time

import httpx


def login(base: str, email: str) -> httpx.Client:
    client = httpx.Client(base_url=base, timeout=90)
    response = client.post("/api/auth/login", json={"email": email, "password": os.environ["DEMO_PASSWORD"]})
    response.raise_for_status()
    return client


def workspace(client: httpx.Client, client_name: str) -> str:
    me = client.get("/api/auth/me").json()
    for firm in me["firms"]:
        for workspace_client in firm["clients"]:
            if workspace_client["name"] == client_name:
                return f"/api/firms/{firm['firm_id']}/clients/{workspace_client['client_id']}"
    raise SystemExit(f"workspace {client_name!r} not visible")


def upload_and_wait(client: httpx.Client, base_path: str, path: str, timeout: int = 300) -> dict:
    with open(path, "rb") as handle:
        response = client.post(f"{base_path}/documents", files=[("files", (os.path.basename(path), handle.read()))])
    result = response.json()["results"][0]
    document_id = result["document_id"]
    deadline = time.time() + timeout
    status = None
    while time.time() < deadline:
        status = client.get(f"{base_path}/documents/{document_id}").json()
        if status["status"] in ("ready", "failed"):
            break
        time.sleep(3)
    return {"upload": result, "status": status}


if __name__ == "__main__":
    base = sys.argv[1].rstrip("/")
    print("healthz:", httpx.get(base + "/healthz", timeout=90).json())
