"""recognize_image：识别用户上传的图片里有哪些果蔬（本地 YOLO，只读，不入库）。

图片本身不发给模型：用户上传后得到一个编号（如 img1），模型按编号调用本工具，拿到的是识别结果。
识别结果要不要入库、数量对不对，由模型和用户确认后再调用 pantry_add。
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from ..base import Tool, ToolContext, ToolError


class RecognizeImageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_id: str = Field(description="图片编号，如 img1（用户消息里会写明）")


class RecognizedItem(BaseModel):
    name: str
    quantity: float | None
    unit: str | None
    category: str
    confidence: float = Field(description="0~1，低于 0.6 的结果可能不准")


class RecognizeImageOutput(BaseModel):
    image_id: str
    items: list[RecognizedItem]
    note: str = "只能识别 63 类常见果蔬；鸡蛋、肉类、包装食品等识别不到，需要用户用文字补充"


class RecognizeImageTool(Tool[RecognizeImageInput, RecognizeImageOutput]):
    name = "recognize_image"
    description = (
        "识别用户上传的图片里有哪些果蔬及数量（本地 YOLO 检测）。只识别，不入库。"
        "用户发了图片时调用；识别结果确认后再用 pantry_add（source=image）存入仓库。"
    )
    Input = RecognizeImageInput
    Output = RecognizeImageOutput
    read_only = True
    destructive = False

    def run(self, args: RecognizeImageInput, ctx: ToolContext) -> RecognizeImageOutput:
        data = ctx.images.get(args.image_id)
        if data is None:
            have = "、".join(ctx.images) or "无"
            raise ToolError(f"没有编号为 {args.image_id} 的图片。本次会话的图片：{have}")

        recognize = ctx.image_recognizer
        if recognize is None:
            from ...ingredients import recognize_from_image   # 延迟导入：YOLO 加载慢
            recognize = recognize_from_image
        try:
            found = recognize(data)
        except OSError as e:   # Pillow 打不开的文件
            raise ToolError(f"无法读取图片：{e}") from e

        items = [RecognizedItem(name=i.name, quantity=i.quantity, unit=i.unit,
                                category=i.category, confidence=round(i.confidence, 2)) for i in found]
        return RecognizeImageOutput(image_id=args.image_id, items=items)
