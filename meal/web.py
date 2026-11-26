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

from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image
from pydantic import BaseModel, Field
from sqlalchemy.exc import OperationalError

from .agent import build_agent
from .deepseek_client import DeepSeekError
from .ingredients import parse_from_text, recognize_from_image_with_preview
from .database import Pantry, ShelfLifeBook, item_to_dict, shelf_life_to_dict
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


def _bad_request(fn):
    """仓库层参数校验失败（ValueError）转成 400。"""
    try:
        return fn()
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------- Agent：模型通过工具查库存后回答 ----------

class AgentChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


@lru_cache(maxsize=1)
def get_agent():
    return build_agent()


@app.post("/api/agent/chat")
def agent_chat(body: AgentChatIn) -> dict:
    """单轮对话。返回回答和每次工具调用的记录（tool_calls），方便核对模型查了什么。"""
    ctx = ToolContext(pantry_provider=get_pantry)
    try:
        return get_agent().run(body.message, ctx).to_dict()
    except FatalToolError as e:
        raise HTTPException(503, str(e))
    except DeepSeekError as e:
        raise HTTPException(502, str(e))
