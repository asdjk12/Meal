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
- 录入页的识别结果下面有"全部存入仓库"按钮，可顺便填保质期。

| 接口 | 说明 |
|---|---|
| `GET /api/pantry?category=&name=` | 库存列表，按保质期排序 |
| `GET /api/pantry/summary` | 按 名称+单位 汇总 |
| `GET /api/pantry/expiring?days=3` | 已过期或 N 天内过期 |
| `POST /api/pantry` | 入库：`{"items": [{"name", "quantity", "unit", "category", "expires_at"}], "source": "text"}` |
| `PATCH /api/pantry/{id}` | 修改某一批（只传要改的字段） |
| `DELETE /api/pantry/{id}` | 删除某一批 |
| `POST /api/pantry/consume` | 消耗：`{"name": "鸡蛋", "quantity": 2, "unit": "个"}` |

单元测试默认用内存 SQLite，不需要启动 Docker；设置 `MEAL_TEST_DATABASE_URL` 可在真实 PostgreSQL 上跑（会清空表）。

### 命令行

```bash
python -m meal image fruits.jpg --save detected.jpg
python -m meal text "两个番茄、半斤五花肉、几个鸡蛋"
python -m unittest discover -s tests -t .
```

可选环境变量：`MEAL_YOLO_WEIGHTS`（权重路径）、`MEAL_YOLO_CONF`（置信度阈值，默认 0.3）、`MEAL_TEXT_MODEL`、`MEAL_REQUEST_TIMEOUT`。
