"""
TodoList API — FastAPI Serverless Backend (Vercel)
Handles CRUD operations for todos with Supabase JWT auth.
"""

import os
import json
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import httpx

# ── App Setup ──────────────────────────────────────────────
app = FastAPI(title="TodoList API", version="1.0.0")

# CORS — allow frontend origins
ALLOWED_ORIGINS = os.getenv("ALLOWED_ORIGINS", "http://localhost:5500,http://127.0.0.1:5500").split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Supabase config
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY", "")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")


# ── Models ─────────────────────────────────────────────────
class TodoCreate(BaseModel):
    title: str
    description: Optional[str] = ""
    due_date: str  # ISO 8601 datetime string


class TodoUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    due_date: Optional[str] = None
    is_completed: Optional[bool] = None


# ── Auth Helper ────────────────────────────────────────────
async def get_current_user(request: Request) -> dict:
    """Extract and verify user from Supabase JWT token."""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")

    token = auth_header.split(" ")[1]

    # Verify token with Supabase
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{SUPABASE_URL}/auth/v1/user",
            headers={
                "Authorization": f"Bearer {token}",
                "apikey": SUPABASE_ANON_KEY,
            },
        )

    if response.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    return response.json()


# ── Supabase DB Helper ─────────────────────────────────────
async def supabase_request(
    method: str,
    table: str,
    token: str,
    params: dict = None,
    body: dict = None,
    filters: str = "",
):
    """Make authenticated request to Supabase REST API."""
    url = f"{SUPABASE_URL}/rest/v1/{table}{filters}"
    headers = {
        "apikey": SUPABASE_ANON_KEY,
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }

    async with httpx.AsyncClient() as client:
        response = await client.request(
            method=method,
            url=url,
            headers=headers,
            params=params,
            json=body,
        )

    if response.status_code >= 400:
        raise HTTPException(
            status_code=response.status_code,
            detail=f"Database error: {response.text}",
        )

    if response.status_code == 204:
        return None

    return response.json()


def extract_token(request: Request) -> str:
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing token")
    return auth_header.split(" ")[1]


# ── Routes ─────────────────────────────────────────────────

@app.get("/api/health")
async def health_check():
    return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}


@app.get("/api/todos")
async def get_todos(request: Request, user: dict = Depends(get_current_user)):
    """Get all todos for the authenticated user."""
    token = extract_token(request)
    todos = await supabase_request(
        method="GET",
        table="todos",
        token=token,
        filters=f"?user_id=eq.{user['id']}&order=due_date.asc",
    )
    return todos or []


@app.post("/api/todos")
async def create_todo(
    todo: TodoCreate,
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Create a new todo."""
    token = extract_token(request)
    result = await supabase_request(
        method="POST",
        table="todos",
        token=token,
        body={
            "user_id": user["id"],
            "title": todo.title,
            "description": todo.description or "",
            "due_date": todo.due_date,
        },
    )
    return result[0] if result else {}


@app.put("/api/todos/{todo_id}")
async def update_todo(
    todo_id: str,
    todo: TodoUpdate,
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Update a todo."""
    token = extract_token(request)
    update_data = {k: v for k, v in todo.dict().items() if v is not None}

    if "is_completed" in update_data and update_data["is_completed"]:
        update_data["completed_at"] = datetime.now(timezone.utc).isoformat()

    result = await supabase_request(
        method="PATCH",
        table="todos",
        token=token,
        filters=f"?id=eq.{todo_id}&user_id=eq.{user['id']}",
        body=update_data,
    )
    return result[0] if result else {}


@app.delete("/api/todos/{todo_id}")
async def delete_todo(
    todo_id: str,
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Delete a todo."""
    token = extract_token(request)
    await supabase_request(
        method="DELETE",
        table="todos",
        token=token,
        filters=f"?id=eq.{todo_id}&user_id=eq.{user['id']}",
    )
    return {"message": "Todo deleted"}


# ── Overdue notification endpoint (called by cron) ─────────
@app.post("/api/notify-overdue")
async def notify_overdue(request: Request):
    """Check for overdue todos and send email notifications via Resend."""
    # Verify service role key
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")

    token = auth_header.split(" ")[1]
    if token != SUPABASE_SERVICE_ROLE_KEY:
        raise HTTPException(status_code=403, detail="Forbidden")

    resend_api_key = os.getenv("RESEND_API_KEY", "")
    if not resend_api_key:
        return {"message": "RESEND_API_KEY not configured, skipping notifications"}

    # Fetch overdue, incomplete, un-notified todos using service role
    async with httpx.AsyncClient() as client:
        now = datetime.now(timezone.utc).isoformat()
        response = await client.get(
            f"{SUPABASE_URL}/rest/v1/todos"
            f"?is_completed=eq.false&notification_sent=eq.false&due_date=lt.{now}"
            f"&select=*,profiles(email,full_name)",
            headers={
                "apikey": SUPABASE_SERVICE_ROLE_KEY,
                "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
            },
        )

    if response.status_code != 200:
        raise HTTPException(status_code=500, detail="Failed to fetch overdue todos")

    overdue_todos = response.json()
    sent_count = 0

    for todo in overdue_todos:
        profile = todo.get("profiles", {})
        email = profile.get("email", "")
        name = profile.get("full_name", "User")

        if not email:
            continue

        # Send email via Resend
        async with httpx.AsyncClient() as client:
            email_response = await client.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {resend_api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "from": os.getenv("FROM_EMAIL", "TodoList <onboarding@resend.dev>"),
                    "to": [email],
                    "subject": f"⏰ Overdue Task: {todo['title']}",
                    "html": f"""
                        <div style="font-family: 'Inter', sans-serif; max-width: 500px; margin: 0 auto; padding: 32px;">
                            <h2 style="color: #7c3aed;">📋 TodoList — Overdue Reminder</h2>
                            <p>Hi {name},</p>
                            <p>Your task <strong>"{todo['title']}"</strong> was due on
                            <strong>{todo['due_date'][:16].replace('T', ' at ')}</strong> and is now overdue.</p>
                            <p>Please complete it as soon as possible!</p>
                            <hr style="border: 1px solid #e5e7eb; margin: 24px 0;" />
                            <p style="color: #9ca3af; font-size: 12px;">
                                This is an automated notification from TodoList.
                            </p>
                        </div>
                    """,
                },
            )

        if email_response.status_code == 200:
            # Mark notification as sent
            async with httpx.AsyncClient() as client:
                await client.patch(
                    f"{SUPABASE_URL}/rest/v1/todos?id=eq.{todo['id']}",
                    headers={
                        "apikey": SUPABASE_SERVICE_ROLE_KEY,
                        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
                        "Content-Type": "application/json",
                    },
                    json={"notification_sent": True},
                )
            sent_count += 1

    return {"message": f"Sent {sent_count} overdue notifications"}
