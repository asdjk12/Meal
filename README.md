# Meal

根据家里已有食材推荐餐食。

## 第一步：食材录入

两种方式，输出同一种结构（`meal.Ingredient`：name / quantity / unit / category / confidence）：

| 方式 | 函数 | 实现 |
|---|---|---|
| 图片识别 | `recognize_from_image(path_or_bytes)` | 本地 YOLOv8m 果蔬检测（63 类），按检测框计数 |
| 文字输入 | `parse_from_text(text)` | DeepSeek `deepseek-flash` |

图片识别**只认识果蔬**（类别见 [meal/detector.py](meal/detector.py) 的 `CLASS_MAP`），鸡蛋、肉类、包装食品等请用文字录入。

### 安装

```bash
pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
pip install -r requirements.txt
```

权重文件放在 `weight/`（不进 git）：

- `weight/fruit_vegetable_yolov8m.pt`：<https://huggingface.co/Senu-12/snapstock-fruit-vegetable-detector>（`yolov8/fruit_vegetable_yolov8m.pt`）。原始来源是 Henning Heyen 的 Fruits-And-Vegetables-Detection-Dataset，许可证标注为 other，商用前需确认。

文字录入需要环境变量 `DEEPSEEK_API_KEY`。

### 测试页面（聊天式 UI）

```bash
python -m uvicorn meal.web:app --reload --port 8000
```

打开 http://localhost:8000 ：输入文字，或点 📎 / 粘贴 / 拖入果蔬照片；图片结果会附带画好检测框的预览图。

API：`POST /api/ingredients/text` `{"text": "..."}`；`POST /api/ingredients/image`（multipart：`file`，响应里 `preview` 为检测框预览图）。

## 第二步：食材仓库

识别 / 输入的食材可以存进仓库（PostgreSQL，用 Docker 跑）。数据库相关代码都在 [meal/database/](meal/database/)：表结构 [models.py](meal/database/models.py)、连接 [engine.py](meal/database/engine.py)、仓库逻辑 [pantry.py](meal/database/pantry.py)；Docker 配置是根目录的 [docker-compose.yml](docker-compose.yml)。

- 一行 = 一批食材：名称、数量、单位、分类、保质期（可空）、来源（text / image / manual）、备注。
- 入库时名称、单位、保质期都相同就合并数量，否则新开一批（同样是鸡蛋，不同保质期分开记）。
- 入库时间自动记录（`added_at`）。没填保质期时自动估算，见下面的“保质期表”。
- 消耗时先扣保质期最近的批次，扣到 0 自动删除；不填数量 = 全部用完。
- 不做单位换算：斤 和 克 分开记。

### 启动数据库

先打开 Docker Desktop，然后：

```bash
docker compose up -d          # 启动 PostgreSQL（第一次会下载镜像）
docker compose ps             # STATUS 显示 healthy 就可以用了
docker compose stop           # 停止，数据保留
docker compose down -v        # 删除容器和全部数据
```

表在第一次访问仓库时自动创建。默认连接 `postgresql+psycopg://meal:meal@127.0.0.1:5432/meal`，可用环境变量 `MEAL_DATABASE_URL` 修改；5432 端口被占用时可以 `MEAL_DB_PORT=5433 docker compose up -d`，并相应修改 `MEAL_DATABASE_URL`。

数据库没启动时，食材识别照常可用，只有仓库接口会返回 503。

### 页面和 API

- http://localhost:8000/pantry ：仓库页面，可手动入库、搜索、用掉、改数量、删除。
- 录入页的识别结果下面有"全部存入仓库"按钮，可顺便填保质期（不填则自动估算）。

| 接口 | 说明 |
|---|---|
| `GET /api/pantry?category=&name=` | 库存列表，按保质期排序 |
| `GET /api/pantry/summary` | 按 名称+单位 汇总 |
| `GET /api/pantry/expiring?days=3` | 已过期或 N 天内过期 |
| `POST /api/pantry` | 入库：`{"items": [{"name", "quantity", "unit", "category", "expires_at"}], "source": "text"}`；响应里 `auto_expiry` 是被自动填了保质期的名称 |
| `GET /api/shelf-life` | 保质期表 |
| `PUT /api/shelf-life/{name}` | 手动设置能放几天：`{"days": 7, "storage": "冷藏"}`，之后 LLM 不会覆盖 |
| `DELETE /api/shelf-life/{name}` | 从保质期表删除，下次入库重新问 LLM |
| `PATCH /api/pantry/{id}` | 修改某一批（只传要改的字段） |
| `DELETE /api/pantry/{id}` | 删除某一批 |
| `POST /api/pantry/consume` | 消耗：`{"name": "鸡蛋", "quantity": 2, "unit": "个"}` |

### 保质期表

入库时没填保质期，就用 **入库日期 + 这种食材能放几天** 作为保质期。“能放几天”记在数据库的 `shelf_life` 表里（代码在 [meal/shelf_life.py](meal/shelf_life.py)、[meal/database/shelf_life.py](meal/database/shelf_life.py)）：

1. 先查表，表里有就直接用；
2. 表里没有的食材，一次请求全部发给 DeepSeek 估算（按家庭常见保存方式，给保守的整数天数和 常温/冷藏/冷冻），结果记进表里，下次同名食材不再问；
3. LLM 调用失败不影响入库：那几样保质期留空，也不记进表，下次入库再问。

仓库页底部可以查看和修改这张表。改过的标记为“手动”，LLM 不会覆盖；修改只影响以后入库的批次。表按名称匹配，名称写法不同（番茄 / 西红柿）会被当成两种食材。`shelf_life` 表会在第一次连接时自动创建，已有数据库不用手动建表。

单元测试默认用内存 SQLite，不需要启动 Docker；设置 `MEAL_TEST_DATABASE_URL` 可在真实 PostgreSQL 上跑（会清空表）。

### 命令行

```bash
python -m meal image fruits.jpg --save detected.jpg
python -m meal text "两个番茄、半斤五花肉、几个鸡蛋"
python -m meal ask "三天内要吃掉什么？"
python -m meal ask "刚买了两斤土豆、一盒牛奶"          # agent 直接入库
python -m meal ask "存进去" --image fruits.jpg         # 附图片，可重复 --image
python -m unittest discover -s tests -t .
```

可选环境变量：`MEAL_YOLO_WEIGHTS`（权重路径）、`MEAL_YOLO_CONF`（置信度阈值，默认 0.3）、`MEAL_TEXT_MODEL`、`MEAL_REQUEST_TIMEOUT`、`MEAL_AGENT_MODEL`（默认 deepseek-flash）、`MEAL_AGENT_THINKING`（设为 1 开启思考，默认关）、`MEAL_AGENT_MAX_TURNS`（默认 8）、`MEAL_DB_CONNECT_TIMEOUT`（连数据库超时秒数，默认 5）、`MEAL_SHELF_LIFE_MODEL`（保质期估算用的模型，默认 deepseek-flash）。

## 第三步：Agent 用工具管理库存

模型自己决定什么时候调用哪个工具，在对话里查询、入库、消耗、修改食材。还不生成菜谱。

页面：http://localhost:8000/agent （多轮对话，可附图片；每条回复下面列出调用了哪些工具，可展开看参数和结果）。

| 工具 | 只读 | 作用 |
|---|---|---|
| `pantry_list` | ✓ | 按 名称+单位 汇总库存（有什么、有多少） |
| `pantry_batches` | ✓ | 按批次查，带 id、保质期、剩余天数；可筛 N 天内过期 |
| `recognize_image` | ✓ | 识别本次会话上传的图片（本地 YOLO），只识别不入库 |
| `pantry_add` | | 入库；不填保质期时和 `POST /api/pantry` 一样自动估算并补充保质期表 |
| `pantry_consume` | | 用掉，先过期先扣；返回扣完后还剩多少 |
| `pantry_update` | | 纠正某一批录错的信息（按 id） |
| `pantry_delete` | | 删除某一批（按 id）；提示词要求模型先向用户确认 |

改库存的工具在 `build_agent()` 里通过 `PermissionPolicy(allow=PANTRY_WRITE_TOOLS)` 放行；要收紧（比如删除必须经过确认界面），把它们挪进 `ask` / `deny` 即可，工具和循环都不用改。

工具层在 [meal/tool_use/](meal/tool_use/)，结构参照 Claude Code：

| 文件 | 作用 |
|---|---|
| `base.py` | `Tool` 基类（名称、说明、Pydantic 输入/输出、`read_only` / `destructive` 标记）、`ToolCall`、`ToolContext`、`ToolResult` |
| `registry.py` | 登记工具，导出给模型的 schema（支持 `pantry_*` 这样的通配符） |
| `permissions.py` | 权限：deny → ask → allow；默认只读工具放行，其他需要用户确认（没有确认回调时拒绝）；agent 默认配置对改库存的工具放行 |
| `hooks.py` | 执行前（可拦截）/ 执行后（日志）钩子 |
| `executor.py` | 唯一执行入口：查找 → 校验 → 钩子 → 权限 → 执行 → 截断 → 钩子 |
| `tools/` | 具体工具，新增工具写在这里并加进 `BUILTIN_TOOLS` |

错误分两种：普通失败（参数错、工具不存在、`ToolError`）作为工具结果返回给模型，让它自己修正；`FatalToolError`（如数据库连不上）中止整个对话，接口返回 503，避免模型在没有数据时编造库存。

agent 循环在 [meal/agent/](meal/agent/)，只认识模型接口和 `ToolExecutor`，加工具不用改循环。

`pantry_list` 按 名称+单位 汇总数量，可按分类筛选，不含保质期（保质期用 `pantry_batches` 查）；不支持按名称搜索：库里可能是"西红柿"而用户问"番茄"，交给模型自己对照。

API（需要 `DEEPSEEK_API_KEY`）：

| 接口 | 说明 |
|---|---|
| `POST /api/agent/chat` | `{"message": "...", "session_id": "可选", "image_ids": ["img1"]}`；返回 `session_id`、`answer`、`status`（`success` / `error_max_turns`）和 `tool_calls`（每次调用的参数和结果）。带上 `session_id` 就是多轮对话 |
| `POST /api/agent/images` | multipart：`file`，可选 `session_id`；返回 `session_id` 和 `image_id`，之后在 chat 的 `image_ids` 里引用 |
| `DELETE /api/agent/sessions/{id}` | 清空会话 |

会话（对话历史 + 图片）存在进程内存里，服务重启就没了（见 [sessions.py](meal/agent/sessions.py)）。
