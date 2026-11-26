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

from .deepseek_client import DeepSeekError
from .ingredients import parse_from_text, recognize_from_image_with_preview
from .database import Pantry, item_to_dict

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
def pantry_add(body: PantryAddIn, pantry: Pantry = Depends(get_pantry)) -> dict:
    added = _bad_request(lambda: [pantry.add(**i.model_dump(), source=body.source) for i in body.items])
    return {"items": [item_to_dict(i) for i in added]}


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


def _bad_request(fn):
    """仓库层参数校验失败（ValueError）转成 400。"""
    try:
        return fn()
    except ValueError as e:
        raise HTTPException(400, str(e))
