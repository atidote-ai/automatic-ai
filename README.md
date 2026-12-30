# Delivery Note Reconciliation Workbench（送货单智能识别与自动对账工具）

面向仓储与中小企业的轻量级多模态送货单识别与确定性自动对账工具。项目采用单进程本地架构，无需数据库集群、消息队列或前端构建脚手架，单条命令即可完整运行。

## 核心处理链路

```mermaid
flowchart LR
    A["图片轻量预处理\n(EXIF转正 + 长边<=1800px)"] --> B["Gemini 结构化抽取\n(严格抄录 + 视觉风险拆分)"]
    B --> C["Python Decimal 确定性核账\n(乘法/加总/大小写/完整性)"]
    C -->|RED 红灯| D["带线索二次复审\n(最多 1 轮 · 严禁篡改原单)"]
    D --> C2["复审后确定性核账"]
    C -->|GREEN / YELLOW| E["双条件防重单检测与入库\n(SQLite + ai_raw_json 留痕)"]
    C2 --> E
    E --> F["左图右表人工复核工作台\n(原图缩放拖拽 + 实时重算 + edit_diff)"]
    F --> G["财务级双 Sheet Excel 导出\n(单据汇总表 + 商品明细表)"]
```

## 界面与报表预览

### 1. 主工作台（双日期筛选、红黄绿灯错因摘要与动态汇总）

![主工作台预览](docs/screenshots/dashboard.png)

### 2. 左图右表复核工作台（原图缩放拖拽、红灯诊断卡片与实时重算）

![左图右表复核工作台预览](docs/screenshots/review.png)

### 3. 财务级双 Sheet Excel 对账报表

![双 Sheet Excel 对账报表预览](docs/screenshots/excel.png)

## 核心工程设计

- **大模型只抄数、代码做裁决**：模型通过 Structured Outputs 按纸面原样输出十进制字符串，提示词明确禁止自行算账改错；全部财务核对与金额汇总由纯 Python `Decimal` 引擎完成（覆盖行内乘法、纵向加总、中文及英文大写金额确定性解析、关键数值非空非负校验），全链路禁用 `float`。
- **红灯带线索自查闭环**：常规提取（第 1 轮）仅在触发红灯异常时，将具体报错线索回传模型执行定向视觉复审（最多触发 1 轮，两轮思考等级统一保持 `medium`），在纠偏视觉误读的同时坚守原单真实错账并控制调用成本。
- **风控隔离与审计留痕**：视觉风险拆分为独立的 `visual_risks` 结构化列表（涂改、印章遮挡、模糊位置互不串台）；入库前按「相同单号」或「客户 + 单据日期 + 精确金额」执行双条件防重单降级；数据库永久保留不可覆盖的 `ai_raw_json` 与人工改数差异 `edit_diff_json`。
- **极致轻量架构**：后端基于 FastAPI + Python 标准库 `sqlite3`，前端采用原生 HTML5 / CSS3 / 模块化 Vanilla JS 零构建方案，通过 `uvicorn` 单命令即可拉起完整服务，同时保留 `cli_test.py` 命令行批量验收入口。

## 项目目录结构

```text
.
├── app/
│   ├── __init__.py          # 包导出
│   ├── config.py            # .env 配置加载与思考等级校验
│   ├── models.py            # 结构化输出 Schema、Decimal 业务模型与 ValidationIssue
│   ├── image_utils.py       # Pillow EXIF 自动转正与等比缩放
│   ├── amount_parser.py     # 中英文大写金额确定性解析器（输出 Decimal）
│   ├── reconciler.py        # 4 红线 + 2 黄线确定性核账引擎
│   ├── gemini_extractor.py  # google-genai 结构化视觉抽取（常规 + 红灯复审）
│   ├── pipeline.py          # 识别与核账核心流水线编排
│   ├── schemas_api.py       # FastAPI 请求与响应 Schema
│   ├── database.py          # 标准库 sqlite3 仓储、防重单、双日期查询与修改留痕
│   ├── exporter.py          # openpyxl 财务级双 Sheet Excel 导出
│   ├── errors.py            # 全局统一中文异常处理（ApiErrorResponse）
│   └── main.py              # FastAPI 路由入口与前端静态工作台挂载
├── frontend/
│   ├── index.html           # 左图右表单页工作台页面结构
│   ├── styles.css           # 浅色高对比度财务排版样式（tabular-nums）
│   └── app.js               # 原图缩放拖拽审阅器、实时重算与审核状态机
├── docs/
│   └── screenshots/         # 界面与报表展示截图目录
├── samples/                 # 4 张合成测试送货单样图（覆盖绿/黄/红灯场景）
├── tests/
│   └── test_stage2_api.py   # 全接口、SQLite、防重单、留痕与 Excel 导出单元测试
├── cli_test.py              # 命令行单图 / 目录批量验收脚本
├── .env.example             # 环境变量配置模板
├── .gitignore               # Git 忽略规则（严格忽略 .env 与 data/）
└── requirements.txt         # Python 极简依赖清单
```

## 快速开始

环境要求：Python 3.10+。

### 1. 创建虚拟环境并安装依赖

Windows PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Linux / macOS：

```bash
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
```

### 2. 配置环境变量

复制模板文件为 `.env`，填入有效的 Gemini API Key：

```powershell
# Windows PowerShell
Copy-Item .env.example .env

# Linux / macOS
cp .env.example .env
```

`.env` 配置项：

```ini
GEMINI_API_KEY=your_api_key_here
GEMINI_MODEL=gemini-3.8-flash
GEMINI_THINKING_LEVEL=medium
```

### 3. 命令行快速验收（使用自带 4 张样图）

```powershell
# Windows PowerShell
.\.venv\Scripts\python.exe cli_test.py

# Linux / macOS
./.venv/bin/python cli_test.py
```

也可传入单张图片路径（如 `cli_test.py samples/送货单修改金额_154c7160.jpg`）。

### 4. 启动本地全栈 Web 工作台

```powershell
# Windows PowerShell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

# Linux / macOS
./.venv/bin/python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

启动后访问：
- Web 对账工作台：`http://127.0.0.1:8000/`
- OpenAPI 文档：`http://127.0.0.1:8000/docs`

### 5. 运行离线单元测试（Mock 模型调用，零 API 消耗）

```powershell
# Windows PowerShell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# Linux / macOS
./.venv/bin/python -m unittest discover -s tests -v
```
