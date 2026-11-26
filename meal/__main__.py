"""命令行入口：

    python -m meal image 果蔬.jpg [--save 检测结果.jpg]
    python -m meal text "两个西红柿，半斤五花肉，还有几个鸡蛋"
    python -m meal ask "家里还有什么菜？"      （agent 查库存后回答，需要数据库和 DEEPSEEK_API_KEY）
"""

import argparse
import json
import sys

from .ingredients import parse_from_text, recognize_from_image_with_preview


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # Windows 控制台输出中文

    parser = argparse.ArgumentParser(prog="meal", description="录入家里的食材")
    sub = parser.add_subparsers(dest="mode", required=True)

    p_img = sub.add_parser("image", help="上传图片识别果蔬（本地 YOLO）")
    p_img.add_argument("path")
    p_img.add_argument("--save", help="把画好检测框的图片保存到这个路径，可选")

    p_txt = sub.add_parser("text", help="文字输入食材")
    p_txt.add_argument("text")

    p_ask = sub.add_parser("ask", help="问 agent（会调用工具查库存）")
    p_ask.add_argument("question")

    args = parser.parse_args()
    if args.mode == "ask":
        _ask(args.question)
        return
    if args.mode == "image":
        items, preview = recognize_from_image_with_preview(args.path)
        if args.save:
            preview.save(args.save)
    else:
        items = parse_from_text(args.text)

    print(json.dumps([i.to_dict() for i in items], ensure_ascii=False, indent=2))


def _ask(question: str) -> None:
    from functools import lru_cache

    from .agent import build_agent
    from .database import Pantry
    from .deepseek_client import DeepSeekError
    from .tool_use import FatalToolError, ToolContext

    try:
        result = build_agent().run(question, ToolContext(pantry_provider=lru_cache(maxsize=1)(Pantry)))
    except (FatalToolError, DeepSeekError) as e:
        sys.exit(f"出错：{e}")
    for r in result.tool_results:
        status = "ok" if r.ok else f"失败：{r.error}"
        print(f"[工具] {r.name} {json.dumps(r.arguments, ensure_ascii=False)} → {status}（{r.duration_ms}ms）")
    print(f"[{result.status}，{result.turns} 轮，{result.elapsed_ms}ms]\n")
    print(result.answer)


if __name__ == "__main__":
    main()
