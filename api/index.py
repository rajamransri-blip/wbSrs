import base64
import json
import os
from typing import Optional

import httpx
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

app = FastAPI(title="Web APK Builder API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ADMIN_CHAT_ID = str(os.environ.get("ADMIN_CHAT_ID", ""))
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
ENCRYPTION_KEY = os.environ.get("ENCRYPTION_KEY", "")

fernet = Fernet(ENCRYPTION_KEY.encode()) if ENCRYPTION_KEY else None


def sb_headers() -> dict:
    return {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }


async def set_config(key: str, raw_value: str, encrypt: bool = False):
    value = fernet.encrypt(raw_value.encode()).decode() if (encrypt and fernet) else raw_value
    async with httpx.AsyncClient() as client:
        r = await client.post(
            f"{SUPABASE_URL}/rest/v1/bot_config?on_conflict=key",
            headers={**sb_headers(), "Prefer": "resolution=merge-duplicates"},
            json={"key": key, "value": value},
        )
        r.raise_for_status()


async def get_config(key: str, decrypt: bool = False) -> Optional[str]:
    async with httpx.AsyncClient() as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/bot_config?key=eq.{key}&select=value",
            headers=sb_headers(),
        )
        r.raise_for_status()
        rows = r.json()
        if not rows:
            return None
        val = rows[0]["value"]
        return fernet.decrypt(val.encode()).decode() if (decrypt and fernet) else val


async def tg_call(method: str, payload: dict):
    async with httpx.AsyncClient() as client:
        await client.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}",
            json=payload,
        )


class BuildRequest(BaseModel):
    app_name: str = "SketchPyApp"
    package_name: str = "com.sketchpy.app"
    layout_xml: Optional[str] = None
    main_activity_java: Optional[str] = None


@app.get("/")
async def health():
    return {"ok": True, "service": "web-apk-builder"}


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    update = await request.json()
    msg = update.get("message") or {}
    chat_id = str(msg.get("chat", {}).get("id", ""))
    message_id = msg.get("message_id")
    text = (msg.get("text") or "").strip()

    if not chat_id or chat_id != ADMIN_CHAT_ID:
        return {"ok": True}

    if text.startswith("/settoken "):
        token = text.split(" ", 1)[1].strip()
        await set_config("github_token", token, encrypt=True)
        if message_id:
            await tg_call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        await tg_call("sendMessage", {"chat_id": chat_id, "text": "GitHub token encrypted & saved. Message deleted."})

    elif text.startswith("/setrepo "):
        repo = text.split(" ", 1)[1].strip()
        await set_config("github_repo", repo, encrypt=False)
        await tg_call("sendMessage", {"chat_id": chat_id, "text": f"Target repo set to: {repo}"})

    elif text.startswith("/status"):
        has_token = bool(await get_config("github_token", decrypt=False))
        repo = await get_config("github_repo", decrypt=False) or "Not set"
        await tg_call("sendMessage", {"chat_id": chat_id, "text": f"Token configured: {has_token}\nRepo: {repo}"})

    else:
        await tg_call(
            "sendMessage",
            {"chat_id": chat_id, "text": "Commands:\n/settoken <github_pat>\n/setrepo <owner/repo>\n/status"},
        )
    return {"ok": True}


@app.post("/build")
async def trigger_build(req: BuildRequest):
    gh_token = await get_config("github_token", decrypt=True)
    gh_repo = await get_config("github_repo", decrypt=False)
    if not gh_token or not gh_repo:
        raise HTTPException(status_code=503, detail="Builder not configured via Telegram bot yet.")

    async with httpx.AsyncClient() as client:
        # 1. Create job in Supabase
        job_res = await client.post(
            f"{SUPABASE_URL}/rest/v1/build_jobs",
            headers=sb_headers(),
            json={"app_name": req.app_name, "status": "queued"},
        )
        job_res.raise_for_status()
        job_id = job_res.json()[0]["id"]

        # 2. Encode optional custom code/layout
        payload_dict = {
            k: v
            for k, v in {
                "layout_xml": req.layout_xml,
                "main_activity_java": req.main_activity_java,
            }.items()
            if v
        }
        project_b64 = base64.b64encode(json.dumps(payload_dict).encode()).decode() if payload_dict else ""

        # 3. Trigger GitHub Actions workflow_dispatch
        gh_res = await client.post(
            f"https://api.github.com/repos/{gh_repo}/actions/workflows/build_apk.yml/dispatches",
            headers={
                "Authorization": f"Bearer {gh_token}",
                "Accept": "application/vnd.github+json",
            },
            json={
                "ref": "main",
                "inputs": {
                    "job_id": job_id,
                    "app_name": req.app_name,
                    "package_name": req.package_name,
                    "project_b64": project_b64,
                },
            },
        )
        if gh_res.status_code not in (200, 204):
            raise HTTPException(status_code=502, detail=f"GitHub trigger failed: {gh_res.text}")

    return {"job_id": job_id, "status": "queued"}


@app.get("/status/{job_id}")
async def build_status(job_id: str):
    async with httpx.AsyncClient() as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/build_jobs?id=eq.{job_id}&select=id,app_name,status,apk_url,created_at",
            headers=sb_headers(),
        )
        r.raise_for_status()
        rows = r.json()
        if not rows:
            raise HTTPException(status_code=404, detail="Job not found")
        return rows[0]
