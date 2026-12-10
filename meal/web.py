"""Web 服务：食材录入 API + 一个聊天式测试页面。

启动：python -m uvicorn meal.web:app --reload --port 8000
然后浏览器打开 http://localhost:8000
"""

from __future__ import annotations

import base64
import io
import time
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image
from pydantic import BaseModel, Field
from sqlalchemy.exc import OperationalError

from .agent import build_agent
from .agent.sessions import Session, SessionStore
from .deepseek_client import DeepSeekError
from .ingredients import parse_from_text, recognize_from_image_with_preview
from .database import Pantry, ProfileBook, ShelfLifeBook, item_to_dict, profile_entry_to_dict, shelf_life_to_dict
from .shelf_life import Estimator, estimate_with_llm, fill_expiry
from .tool_use import FatalToolError, ToolContext

STATIC_DIR = Path(__file__).parent / "static"
MAX_IMAGE_BYTES = 20 * 1024 * 1024

app = FastAPI(title="Meal")


@app.exception_handler(OperationalError)
async def _db_unavailable(_, exc: OperationalError) -> JSONResponse:
    return JSONResponse(status_code=503, content={
        "detail": "连不上数据库，先启动 PostgreSQL：docker compose up -d"})


class TextIn(BaseModel):
    text: str


@app.get("/")
def index() -> FileResponse:
    """首页就是 Meal 助手（对话）。"""
    return FileResponse(STATIC_DIR / "agent.html")


@app.get("/test")
def recognize_test_page() -> FileResponse:
    """食材识别测试页（文字 → DeepSeek、图片 → YOLO），开发调试用，会显示原始 JSON。"""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/pantry")
def pantry_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "pantry.html")


@app.post("/api/ingredients/text")
def ingredients_from_text(body: TextIn) -> dict:
    start = time.perf_counter()
    try:
        items = parse_from_text(body.text)
    except DeepSeekError as e:
        raise HTTPException(502, str(e))
    return _response(items, start)


@app.post("/api/ingredients/image")
async def ingredients_from_image(file: UploadFile = File(...)) -> dict:
    """本地 YOLO 果蔬检测。额外返回 preview：画好检测框的图片（data URL），方便测试时核对。"""
    data = await file.read()
    if not data:
        raise HTTPException(400, "图片为空")
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(413, "图片超过 20MB")

    start = time.perf_counter()
    try:
        items, preview = await run_in_threadpool(recognize_from_image_with_preview, data)
    except OSError as e:  # Pillow 打不开的文件
        raise HTTPException(400, f"无法读取图片：{e}")
    resp = _response(items, start)
    resp["preview"] = _to_data_url(preview)
    return resp


def _response(items, start: float) -> dict:
    return {
        "ingredients": [i.to_dict() for i in items],
        "elapsed_ms": round((time.perf_counter() - start) * 1000),
    }


def _to_data_url(img: Image.Image, max_side: int = 1280) -> str:
    img = img.copy()
    img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


# ---------- 食材仓库 ----------

@lru_cache(maxsize=1)
def get_pantry() -> Pantry:
    """第一次用到仓库时才连数据库，这样没开数据库也能用食材识别。"""
    return Pantry()


@lru_cache(maxsize=1)
def get_shelf_life_book() -> ShelfLifeBook:
    return ShelfLifeBook(get_pantry().engine)


@lru_cache(maxsize=1)
def get_profile_book() -> ProfileBook:
    return ProfileBook(get_pantry().engine)


def get_estimator() -> Estimator:
    """表里没有的食材用它估算保质期。测试时用 app.dependency_overrides 换掉。"""
    return estimate_with_llm


class PantryItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    quantity: float | None = Field(default=None, ge=0)
    unit: str | None = None
    category: str = "其他"
    expires_at: date | None = None
    note: str | None = None


class PantryAddIn(BaseModel):
    items: list[PantryItemIn] = Field(min_length=1)
    source: Literal["text", "image", "manual"] = "manual"


class PantryUpdateIn(BaseModel):
    """只传要改的字段。"""
    name: str | None = Field(default=None, min_length=1, max_length=64)
    quantity: float | None = Field(default=None, ge=0)
    unit: str | None = None
    category: str | None = None
    expires_at: date | None = None
    note: str | None = None


class ConsumeIn(BaseModel):
    name: str = Field(min_length=1)
    quantity: float | None = Field(default=None, ge=0)   # 不传 = 全部用完
    unit: str | None = None


@app.get("/api/pantry")
def pantry_list(category: str | None = None, name: str | None = None,
                pantry: Pantry = Depends(get_pantry)) -> dict:
    return {"items": [item_to_dict(i) for i in pantry.list(category=category, name=name)]}


@app.get("/api/pantry/summary")
def pantry_summary(pantry: Pantry = Depends(get_pantry)) -> dict:
    return {"items": pantry.summary()}


@app.get("/api/pantry/expiring")
def pantry_expiring(days: int = 3, pantry: Pantry = Depends(get_pantry)) -> dict:
    return {"items": [item_to_dict(i) for i in pantry.expiring(days)]}


@app.post("/api/pantry")
def pantry_add(body: PantryAddIn, pantry: Pantry = Depends(get_pantry),
               book: ShelfLifeBook = Depends(get_shelf_life_book),
               estimator: Estimator = Depends(get_estimator)) -> dict:
    """入库。没填保质期的条目自动按 今天 + 保质期表里的天数 填上（表里没有就先问 LLM）。

    auto_expiry：被自动填了保质期的名称；LLM 失败时这些条目保质期留空，照样入库。
    """
    items = [i.model_dump() for i in body.items]
    auto = fill_expiry(items, book, estimator)
    added = _bad_request(lambda: [pantry.add(**i, source=body.source) for i in items])
    return {"items": [item_to_dict(i) for i in added], "auto_expiry": auto}


@app.patch("/api/pantry/{item_id}")
def pantry_update(item_id: int, body: PantryUpdateIn, pantry: Pantry = Depends(get_pantry)) -> dict:
    item = _bad_request(lambda: pantry.update(item_id, **body.model_dump(exclude_unset=True)))
    if item is None:
        raise HTTPException(404, "没有这条库存")
    return item_to_dict(item)


@app.delete("/api/pantry/{item_id}")
def pantry_delete(item_id: int, pantry: Pantry = Depends(get_pantry)) -> dict:
    if not pantry.delete(item_id):
        raise HTTPException(404, "没有这条库存")
    return {"ok": True}


@app.post("/api/pantry/consume")
def pantry_consume(body: ConsumeIn, pantry: Pantry = Depends(get_pantry)) -> dict:
    return _bad_request(lambda: pantry.consume(body.name, body.quantity, body.unit))


# ---------- 保质期表 ----------

class ShelfLifeIn(BaseModel):
    days: int = Field(ge=1, le=3650)
    storage: Literal["常温", "冷藏", "冷冻"] | None = None


@app.get("/api/shelf-life")
def shelf_life_list(book: ShelfLifeBook = Depends(get_shelf_life_book)) -> dict:
    return {"items": [shelf_life_to_dict(r) for r in book.list()]}


@app.put("/api/shelf-life/{name}")
def shelf_life_set(name: str, body: ShelfLifeIn, book: ShelfLifeBook = Depends(get_shelf_life_book)) -> dict:
    """手动设置某种食材能放几天（之后 LLM 不会覆盖）。只影响以后入库的批次。"""
    return shelf_life_to_dict(_bad_request(lambda: book.set_manual(name, body.days, body.storage)))


@app.delete("/api/shelf-life/{name}")
def shelf_life_delete(name: str, book: ShelfLifeBook = Depends(get_shelf_life_book)) -> dict:
    """删掉后，下次入库这种食材会重新问 LLM。"""
    if not book.delete(name):
        raise HTTPException(404, "保质期表里没有这种食材")
    return {"ok": True}


# ---------- 用户画像 ----------

class ProfileEntryIn(BaseModel):
    kind: Literal["restriction", "preference", "staple"]
    content: str = Field(min_length=1, max_length=100)
    avoid: list[str] = Field(default_factory=list, max_length=30)


@app.get("/api/profile")
def profile_list(book: ProfileBook = Depends(get_profile_book)) -> dict:
    return {"items": [profile_entry_to_dict(e) for e in book.list()]}


@app.post("/api/profile")
def profile_add(body: ProfileEntryIn, book: ProfileBook = Depends(get_profile_book)) -> dict:
    """手动加一条（source=manual）。内容相同的已存在就合并 avoid。"""
    return profile_entry_to_dict(_bad_request(
        lambda: book.add(body.kind, body.content, body.avoid, source="manual")))


@app.delete("/api/profile/{entry_id}")
def profile_delete(entry_id: int, book: ProfileBook = Depends(get_profile_book)) -> dict:
    if book.remove(entry_id) is None:
        raise HTTPException(404, "画像里没有这一条")
    return {"ok": True}


def _bad_request(fn):
    """仓库层参数校验失败（ValueError）转成 400。"""
    try:
        return fn()
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------- Agent：对话里查询、入库、消耗、修改食材 ----------

class AgentChatIn(BaseModel):
    message: str = Field(default="", max_length=2000)
    session_id: str | None = Field(default=None, description="不传 = 新开一个会话；响应里会返回")
    image_ids: list[str] = Field(default_factory=list, description="本条消息附带的图片（先调 /api/agent/images 上传）")


@lru_cache(maxsize=1)
def get_agent():
    return build_agent()


@lru_cache(maxsize=1)
def get_sessions() -> SessionStore:
    return SessionStore()


def agent_context(session: Session, estimator: Estimator) -> ToolContext:
    # 传 provider 而不是实例：只有模型真的调用仓库工具时才连数据库（"你好"不需要数据库）。
    # 经过 dependency_overrides 取，测试时能换成内存数据库。
    dep = lambda fn: app.dependency_overrides.get(fn, fn)
    return ToolContext(pantry_provider=dep(get_pantry), shelf_life_provider=dep(get_shelf_life_book),
                       profile_provider=dep(get_profile_book),
                       estimator=estimator, images=session.images, approvals=session.approvals())


def _run_agent(session: Session, fn) -> dict:
    """跑一次 agent（新消息或确认后继续），按结果更新会话：暂停就存 pending，完成就存历史。
    调用方要持有 session.lock。"""
    try:
        result = fn()
    except FatalToolError as e:
        raise HTTPException(503, str(e))
    except DeepSeekError as e:
        raise HTTPException(502, str(e))
    session.pending = result.paused
    if result.paused is None:
        session.set_history(result.history)
    return {"session_id": session.id, **result.to_dict()}


@app.get("/agent")
def agent_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "agent.html")


@app.post("/api/agent/images")
async def agent_upload_image(file: UploadFile = File(...), session_id: str | None = Form(None),
                             sessions: SessionStore = Depends(get_sessions)) -> dict:
    """上传一张图片到会话，返回图片编号；之后在 /api/agent/chat 的 image_ids 里带上它。"""
    data = await file.read()
    if not data:
        raise HTTPException(400, "图片为空")
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(413, "图片超过 20MB")
    session = sessions.get_or_create(session_id)
    return {"session_id": session.id, "image_id": session.add_image(data)}


@app.post("/api/agent/chat")
def agent_chat(body: AgentChatIn, sessions: SessionStore = Depends(get_sessions),
               estimator: Estimator = Depends(get_estimator)) -> dict:
    """多轮对话。返回回答、session_id 和每次工具调用的记录（tool_calls）。

    status 为 needs_approval 时，pending 里是要用户确认的操作，用 /api/agent/sessions/{id}/approve 回复；
    不回复直接发新消息，那些操作就当作没执行。"""
    session = sessions.get_or_create(body.session_id)
    missing = [i for i in body.image_ids if i not in session.images]
    if missing:
        raise HTTPException(400, f"会话里没有这些图片：{', '.join(missing)}，请重新上传")
    text = " ".join(f"[图片 {i}]" for i in body.image_ids)
    text = f"{text}\n{body.message.strip()}".strip()
    if not text:
        raise HTTPException(400, "消息不能为空")

    with session.lock:   # 同一会话的请求排队，避免历史错乱
        agent = get_agent()
        history = agent.abandon(session.pending) if session.pending else session.history
        return _run_agent(session, lambda: agent.run(text, agent_context(session, estimator), history=history))


class ApproveIn(BaseModel):
    decision: Literal["allow", "deny", "always"] = Field(
        description="allow = 允许这次；deny = 拒绝；always = 允许，并且本会话里同类操作不再询问（删除除外）")


@app.post("/api/agent/sessions/{session_id}/approve")
def agent_approve(session_id: str, body: ApproveIn, sessions: SessionStore = Depends(get_sessions),
                  estimator: Estimator = Depends(get_estimator)) -> dict:
    """对暂停中的那一轮做决定（一次对这一轮所有待确认的操作生效），然后接着跑。返回格式同 /api/agent/chat。"""
    session = sessions.get(session_id)
    if session is None:
        raise HTTPException(404, "会话不存在或已过期，请重新发消息")
    with session.lock:
        pending = session.pending
        if pending is None:
            raise HTTPException(409, "没有等待确认的操作（可能已经处理过了）")
        ctx = agent_context(session, estimator)
        for r in pending.waiting:
            ctx.approvals.decisions[r.call_id] = body.decision != "deny"
            if body.decision == "always" and r.can_always_allow:
                session.always_allow.add(r.name)
        return _run_agent(session, lambda: get_agent().resume(pending, ctx))


@app.delete("/api/agent/sessions/{session_id}")
def agent_reset(session_id: str, sessions: SessionStore = Depends(get_sessions)) -> dict:
    """清空会话（对话历史和图片）。"""
    return {"deleted": sessions.delete(session_id)}
