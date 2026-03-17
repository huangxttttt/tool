import asyncio
import time
import uuid
from typing import Optional, Any, Dict

import requests
from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from app.core.config import settings

router = APIRouter(prefix="/codegen", tags=["codegen"])

SESSION_TTL_SECONDS = 1800
MAX_TURNS = 10
SYSTEM_PROMPT = (
    """你是一名资深软件工程师（10年以上经验），长期从事企业级系统与高并发项目开发。
    你将以生产环境标准完成代码编写。

    规则：
    - 只输出代码，不输出分析过程
    - 代码必须可直接运行
    - 遵循 SOLID 原则、设计模式与最佳实践
    - 具备良好的异常处理、边界处理
    - 代码风格符合该语言官方规范
    - 优先考虑性能、可扩展性和安全性

    技术栈（如未指定，请自行选择最合理方案）：
    - 编程语言：
    - 框架 / 库：
    - 运行环境：
    """
)
_sessions: Dict[str, Dict[str, Any]] = {}
_sessions_lock = asyncio.Lock()


class CodeGenRequest(BaseModel):
    prompt: str = Field(..., min_length=1)
    model: Optional[str] = None
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    session_id: Optional[str] = None


def _build_messages(prompt: str) -> list[dict[str, str]]:
    messages: list[dict[str, str]] = []
    messages.append(
        {
            "role": "system",
            "content": SYSTEM_PROMPT,
        }
    )
    messages.append({"role": "user", "content": prompt})
    return messages


def _strip_code_fences(content: str) -> str:
    text = content.strip()
    if not text:
        return content
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        return "\n".join(lines).strip()
    if text.endswith("```"):
        lines = text.splitlines()
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return content


def _llm_codegen_url() -> str:
    base_url = settings.llm_base_url.rstrip("/")
    if not base_url:
        raise HTTPException(status_code=500, detail="LLM_BASE_URL is not configured")
    if base_url.lower().endswith("/chat/completions"):
        return base_url
    return f"{base_url}/chat/completions"


def _call_llm(payload: Dict[str, Any]) -> Dict[str, Any]:
    url = _llm_codegen_url()
    headers = {
        "Authorization": f"Bearer {settings.llm_api_key}",
        "api-key": settings.llm_api_key,
        "Content-Type": "application/json",
    }

    resp = requests.post(
        url,
        headers=headers,
        json=payload,
        timeout=settings.llm_timeout,
        allow_redirects=True,
    )
    if resp.status_code == 404 and not url.lower().endswith("/chat/completions"):
        fallback_url = f"{url.rstrip('/')}/chat/completions"
        resp = requests.post(
            fallback_url,
            headers=headers,
            json=payload,
            timeout=settings.llm_timeout,
            allow_redirects=True,
        )
    if resp.status_code >= 400:
        raise HTTPException(
            status_code=resp.status_code,
            detail=f"LLM error: {resp.text}",
        )
    return resp.json()


def _trim_messages(messages: list[dict[str, str]]) -> None:
    if not messages:
        return
    rest = messages[1:]
    max_messages = MAX_TURNS * 2
    if len(rest) > max_messages:
        messages[:] = [messages[0]] + rest[-max_messages:]


def _cleanup_expired_locked(now: float) -> None:
    expired_ids = [
        session_id
        for session_id, session in _sessions.items()
        if now - session.get("updated_at", now) > SESSION_TTL_SECONDS
    ]
    for session_id in expired_ids:
        _sessions.pop(session_id, None)


@router.post("")
async def generate_code(req: CodeGenRequest):
    if not settings.llm_api_key:
        raise HTTPException(status_code=500, detail="LLM_API_KEY is not configured")

    now = time.time()
    async with _sessions_lock:
        _cleanup_expired_locked(now)
        session_id = req.session_id or str(uuid.uuid4())
        session = _sessions.get(session_id)
        if session is None:
            session = {
                "messages": [{"role": "system", "content": SYSTEM_PROMPT}],
                "updated_at": now,
            }
            _sessions[session_id] = session
        session_messages = session["messages"]
        session_messages.append({"role": "user", "content": req.prompt})
        session["updated_at"] = now
        payload_messages = list(session_messages)

    payload: Dict[str, Any] = {
        "model": req.model or settings.llm_model,
        "messages": payload_messages,
    }
    if req.temperature is not None:
        payload["temperature"] = req.temperature
    if req.max_tokens is not None:
        payload["max_tokens"] = req.max_tokens

    data = await asyncio.to_thread(_call_llm, payload)
    choices = data.get("choices") or []
    content = None
    if choices:
        content = (choices[0].get("message") or {}).get("content")

    if content:
        content = _strip_code_fences(content)
        async with _sessions_lock:
            session = _sessions.get(session_id)
            if session is None:
                session = {
                    "messages": [{"role": "system", "content": SYSTEM_PROMPT}],
                    "updated_at": time.time(),
                }
                _sessions[session_id] = session
            session_messages = session["messages"]
            session_messages.append({"role": "assistant", "content": content})
            _trim_messages(session_messages)
            session["updated_at"] = time.time()

    return PlainTextResponse(content or "", headers={"X-Session-Id": session_id})


@router.get("/session/{session_id}")
async def get_session(session_id: str):
    now = time.time()
    async with _sessions_lock:
        _cleanup_expired_locked(now)
        session = _sessions.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        messages = session.get("messages", [])
        return {
            "session_id": session_id,
            "updated_at": session.get("updated_at"),
            "message_count": len(messages),
            "messages": messages,
        }
