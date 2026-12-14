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
python -m evals.run -n 3 -v                            # 真模型评测（L1 工具调用），要 DEEPSEEK_API_KEY
```

评测用例在 `evals/cases/*.json`（库存、画像、用户这句话、必须 / 不能调用的工具），检查规则见 `evals/trajectory.py`；
每次运行的完整轨迹存在 `evals/runs/`（不进 git），报告会和上一次对比。

可选环境变量：`MEAL_YOLO_WEIGHTS`（权重路径）、`MEAL_YOLO_CONF`（置信度阈值，默认 0.3）、`MEAL_TEXT_MODEL`、`MEAL_REQUEST_TIMEOUT`、`MEAL_AGENT_MODEL`（默认 deepseek-flash）、`MEAL_AGENT_THINKING`（设为 1 开启思考，默认关）、`MEAL_AGENT_MAX_TURNS`（默认 8）、`MEAL_DB_CONNECT_TIMEOUT`（连数据库超时秒数，默认 5）、`MEAL_SHELF_LIFE_MODEL`（保质期估算用的模型，默认 deepseek-flash）。

## 第三步：Agent 用工具管理库存

模型自己决定什么时候调用哪个工具，在对话里查询、入库、消耗、修改食材。推荐吃什么见第四步。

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
| `meal_check` | ✓ | 推荐前核对方案（见第四步） |
| `profile_update` | | 新增 / 删除用户画像条目（见第四步） |

权限在 `build_agent()` 里配置：只读的工具（`pantry_list`、`pantry_batches`、`recognize_image`、`meal_check`）直接放行；
改数据的工具（`pantry_add` / `consume` / `update` / `delete`、`profile_update`）放在 `ask`，执行前由页面弹框确认；
`pantry_delete` 和 `profile_update` 在 `always_ask` 里，每次都要确认，不能"本会话一律允许"。工具和循环都不用改。

回复按 Markdown 渲染（[agent.html](meal/static/agent.html) 里的极简渲染器：表格、列表、加粗，先转义 HTML，不引第三方库）。
推荐时模型先用一两句话给结论，再用表格对比方案（菜名 / 用到的库存 / 要买 / 耗时 / 亮点）。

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

## 第四步：推荐吃什么（库存 + 本次要求 + 用户画像）

菜由模型自己想（DeepSeek 熟悉家常菜，暂时不建菜谱库），但它会编：用库里没有的食材、数量不够、忘了用户过敏。
所以流程是 **生成 → 代码核对 → 修改**：

1. 模型用 `pantry_batches` 查库存和保质期；
2. 从用户这次的话里提取要求（多久做好、几个人、能不能买菜……），结合用户画像想 2–3 个方案；
3. 调用 `meal_check` 核对，有 problems 就改了再核对，没通过的方案不推荐；
4. 回复方案、用到的快过期食材、要买什么、为什么适合。

### 用户画像

存在数据库的 `profile_entries` 表（代码在 [meal/database/profile.py](meal/database/profile.py)），每次运行 agent 都读出最新的拼进 system prompt
（[prompts.py](meal/agent/prompts.py) 的 `build_system_prompt`），所以模型不用查、跨会话也记得。读画像失败不影响聊天，提示词里会说明画像暂时读不到。

| kind | 含义 | 用法 |
|---|---|---|
| `restriction` | 硬约束：过敏、忌口、没有烤箱 | 绝不能违反；`avoid` 里的具体食材名由 `meal_check` 在代码里检查（子串匹配：花生 会命中 花生油） |
| `preference` | 偏好：口味、饮食目标、几口人、厨艺 | 只影响怎么选 |
| `staple` | 常备调料 | 库存里没有也默认家里有。空画像第一次打开时写入默认的 油、盐、糖、生抽…… 之后可以删改 |

对话里用户说到长期信息（"我对海鲜过敏"）时模型调用 `profile_update` 记下，每次都弹框确认；只针对这一顿的要求不记。读画像不需要确认。

| 接口 | 说明 |
|---|---|
| `GET /api/profile` | 全部画像条目 |
| `POST /api/profile` | 手动加一条：`{"kind": "restriction", "content": "对花生过敏", "avoid": ["花生"]}`（source=manual）；同类同内容的已存在就合并 avoid |
| `DELETE /api/profile/{id}` | 删除一条 |

### meal_check 查什么

| 检查 | 结果 |
|---|---|
| `uses` 里的食材名不在库里 | problem，并给出库里相近的名称（番茄 / 西红柿 这类同义词由模型自己对照） |
| 用量超过库里同单位的总量 | problem；单位不同（不换算）或库里数量没记就不核对 |
| 菜名、uses、buy、staples 命中硬约束的 `avoid` | problem |
| 用户要求只用家里的（`pantry_only`）却有 buy；超过 `max_minutes` | problem |
| 用到已过期的批次；调料既不在常备调料里也不在库里 | warning（回复里要告诉用户） |
| 3 天内过期的食材 | 列出来，并标明哪些方案用上了 |

`together=true` 表示几个菜是同一顿一起做的，还会按总量核对库存；默认是几个备选方案任选其一。
`servings`、`notes` 只记录，不核对。用户说"就做这个"时模型不会自动扣库存，会先问要不要扣（之后用 `pantry_consume`）。

还没做（第二期）：记录吃过什么（`meal_log`）、做完一键扣库存、避免连续推荐同一道菜、从反馈里学偏好。
