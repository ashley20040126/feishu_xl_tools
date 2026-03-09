# 千川直播数据截图 → 飞书多维表格 自动录入工具

## 功能概述

团队成员上传千川后台直播数据截图，AI（Qwen 视觉模型）自动识别截图中的数据指标，按照字段映射关系写入飞书多维表格。

**角色分工：**
- **开发者（你）**：在服务器部署时配置飞书应用的 App ID 和 App Secret
- **使用者（同事）**：在前端界面填写自己的 AI API Key、飞书多维表格 ID、Table ID，以及自定义字段映射指令

## 架构

```
前端 (HTML/JS)  ──▶  Nginx  ──▶  后端 (FastAPI)
                                    │
                      ┌─────────────┼─────────────┐
                      ▼             ▼             ▼
                 飞书 API       Qwen 视觉     飞书 API
                (读取字段)     (识别截图)     (写入数据)
```

## 快速部署

### 1. 前置准备

**飞书开放平台（开发者操作）：**
1. 前往 https://open.feishu.cn 创建企业自建应用
2. 添加权限：`bitable:app` （多维表格读写权限）
3. 发布应用并获取 App ID 和 App Secret
4. 确保应用已被授权访问目标多维表格

**Qwen API（使用者自备）：**
- 前往 https://dashscope.console.aliyun.com 获取 API Key
- 确保开通了 qwen-vl-max 模型的调用权限

### 2. Docker 部署（推荐）

```bash
# 克隆项目
cd feishu-tool

# 修改 docker-compose.yml 中的飞书凭证
# FEISHU_APP_ID=cli_xxxxx
# FEISHU_APP_SECRET=xxxxx

# 启动
docker-compose up -d
```

访问 `http://your-server-ip` 即可使用。

### 3. 手动部署

**后端：**
```bash
cd backend
pip install -r requirements.txt

# 设置环境变量
export FEISHU_APP_ID="cli_xxxxx"
export FEISHU_APP_SECRET="xxxxx"

# 启动
python main.py
```

**前端：**
将 `frontend/index.html` 部署到任意 Web 服务器（Nginx、Caddy 等），并配置 `/api/` 路径反向代理到后端 `http://localhost:8000`。

## 使用流程

### Step 1：填写配置
- **后端服务地址**：部署后的服务器地址
- **AI API Key**：你自己的 Qwen API Key
- **模型名称**：默认 `qwen-vl-max`（支持视觉识别的模型）
- **多维表格 App Token**：从飞书多维表格链接中获取（`/base/` 后面的部分）
- **数据表 Table ID**：从链接中获取（`table=` 后面的部分）

### Step 2：编写映射指令（重要）
由于不同项目组的表格表头不同，你需要在"自定义映射指令"中说明截图数据与表格字段的对应关系。

**示例指令：**
```
- 截图中的"成交金额"对应表格中的"GMV"字段
- 截图中的"千次观看成交金额"对应表格中的"GPM"字段
- 截图中的"直播间观看人次"对应表格中的"PV"字段
- "日期"字段请填写今天的日期
- "直播间"字段固定填写"XX品牌直播间"
- 如果有多个商品的数据，每个商品生成一条记录
```

### Step 3：上传截图
上传千川后台的直播数据截图，点击"开始识别"。

### Step 4：预览并确认
AI 识别完成后会显示预览表格，你可以直接编辑修正，确认无误后点击"写入飞书表格"。

## 注意事项

1. **截图清晰度**：请确保截图清晰，数据指标文字可读
2. **字段映射**：写清楚映射关系可以大幅提高识别准确率
3. **数据校验**：写入前务必在预览步骤检查数据是否正确
4. **API 费用**：Qwen 视觉模型调用会产生费用，由各使用者自己的 API Key 承担
5. **权限**：飞书应用需要被授权访问目标多维表格，否则会报权限错误

## 项目结构

```
feishu-tool/
├── backend/
│   ├── main.py              # FastAPI 后端服务
│   ├── requirements.txt     # Python 依赖
│   └── Dockerfile
├── frontend/
│   └── index.html           # 前端单页应用
├── docker-compose.yml        # Docker 编排
├── nginx.conf               # Nginx 配置
└── README.md
```
