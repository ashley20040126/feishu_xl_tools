"""
千川直播数据截图 → 飞书多维表格 自动录入工具
后端服务：FastAPI + 定时自动截图
"""

import os
import json
import base64
import uuid
import asyncio
import logging
from datetime import datetime
from typing import Optional
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import httpx

# ============================================================
# 配置
# ============================================================
FEISHU_APP_ID = os.getenv("FEISHU_APP_ID", "")
FEISHU_APP_SECRET = os.getenv("FEISHU_APP_SECRET", "")
FEISHU_BASE_URL = "https://open.feishu.cn/open-apis"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

app = FastAPI(title="千川数据录入工具", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ============================================================
# 定时任务存储
# ============================================================
scheduled_tasks: dict[str, dict] = {}
running_loops: dict[str, asyncio.Task] = {}
task_logs: dict[str, list] = {}
TASKS_FILE = "/app/data/tasks.json"


def save_tasks_to_file():
    os.makedirs(os.path.dirname(TASKS_FILE), exist_ok=True)
    serializable = {}
    for tid, config in scheduled_tasks.items():
        c = {k: v for k, v in config.items()}
        serializable[tid] = c
    with open(TASKS_FILE, "w") as f:
        json.dump(serializable, f, ensure_ascii=False, indent=2)


def load_tasks_from_file():
    global scheduled_tasks
    if os.path.exists(TASKS_FILE):
        try:
            with open(TASKS_FILE, "r") as f:
                scheduled_tasks = json.load(f)
            logger.info(f"从文件加载了 {len(scheduled_tasks)} 个任务")
        except Exception as e:
            logger.error(f"加载任务文件失败: {e}")


# ============================================================
# 飞书相关接口
# ============================================================

async def get_tenant_access_token() -> str:
    if not FEISHU_APP_ID or not FEISHU_APP_SECRET:
        raise HTTPException(status_code=500, detail="服务器未配置飞书应用凭证")
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{FEISHU_BASE_URL}/auth/v3/tenant_access_token/internal",
            json={"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET},
        )
        data = resp.json()
        if data.get("code") != 0:
            raise HTTPException(status_code=500, detail=f"获取飞书Token失败: {data.get('msg')}")
        return data["tenant_access_token"]


async def get_table_fields(app_token: str, table_id: str) -> list[dict]:
    token = await get_tenant_access_token()
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{FEISHU_BASE_URL}/bitable/v1/apps/{app_token}/tables/{table_id}/fields",
            headers={"Authorization": f"Bearer {token}"},
            params={"page_size": 100},
        )
        data = resp.json()
        if data.get("code") != 0:
            raise HTTPException(
                status_code=400,
                detail=f"读取表格字段失败: {data.get('msg')} (请检查ID和权限)",
            )
        items = data.get("data", {}).get("items", [])
        return [
            {"field_id": f.get("field_id"), "field_name": f.get("field_name"),
             "type": f.get("type"), "ui_type": f.get("ui_type")}
            for f in items
        ]


async def write_table_record(app_token: str, table_id: str, fields: dict) -> dict:
    token = await get_tenant_access_token()
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{FEISHU_BASE_URL}/bitable/v1/apps/{app_token}/tables/{table_id}/records",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"fields": fields},
        )
        data = resp.json()
        if data.get("code") != 0:
            raise Exception(f"写入记录失败: {data.get('msg')}")
        return data


async def batch_write_table_records(app_token: str, table_id: str, records: list[dict]) -> dict:
    token = await get_tenant_access_token()
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{FEISHU_BASE_URL}/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_create",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"records": [{"fields": r} for r in records]},
        )
        data = resp.json()
        if data.get("code") != 0:
            raise Exception(f"批量写入失败: {data.get('msg')}")
        return data


# ============================================================
# 类型转换
# ============================================================

async def convert_record_types(record_list: list[dict], app_token: str, table_id: str):
    try:
        fields = await get_table_fields(app_token, table_id)
        field_type_map = {f["field_name"]: f["type"] for f in fields}
    except Exception:
        field_type_map = {}

    for rec in record_list:
        for key, val in list(rec.items()):
            ftype = field_type_map.get(key)
            if val is None or val == "":
                del rec[key]
                continue
            if ftype == 5 and isinstance(val, str):
                for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d", "%Y-%m-%d %H:%M"):
                    try:
                        dt = datetime.strptime(val.strip(), fmt)
                        rec[key] = int(dt.timestamp() * 1000)
                        break
                    except ValueError:
                        continue
            elif ftype == 2:
                try:
                    s = str(val).replace(",", "").replace("，", "").strip()
                    rec[key] = float(s) if "." in s else int(s)
                except (ValueError, TypeError):
                    pass
            elif ftype == 1:
                rec[key] = str(val)

    return [r for r in record_list if r]


# ============================================================
# AI 模型调用
# ============================================================

async def call_qwen_vision(
    api_key: str, api_base: str, model: str,
    system_prompt: str, user_prompt: str,
    image_base64: str, image_mime: str = "image/png",
) -> str:
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:{image_mime};base64,{image_base64}"}},
            {"type": "text", "text": user_prompt},
        ]},
    ]
    payload = {"model": model, "messages": messages, "max_tokens": 4096, "temperature": 0.1}
    url = api_base.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code != 200:
            raise Exception(f"AI模型调用失败: {resp.text}")
        data = resp.json()
        return data["choices"][0]["message"]["content"]


def parse_ai_json(ai_result: str) -> list[dict]:
    cleaned = ai_result.strip()
    if cleaned.startswith("```"):
        lines = cleaned.split("\n")
        json_lines = []
        inside = False
        for line in lines:
            if line.strip().startswith("```") and not inside:
                inside = True
                continue
            if line.strip() == "```" and inside:
                inside = False
                continue
            if inside:
                json_lines.append(line)
        cleaned = "\n".join(json_lines)

    parsed = json.loads(cleaned)
    if isinstance(parsed, dict) and "records" in parsed:
        return parsed["records"]
    elif isinstance(parsed, list):
        return parsed
    else:
        return [parsed]


# ============================================================
# Playwright 截图
# ============================================================

async def take_screenshot(url: str, cookies: list[dict], wait_seconds: int = 5) -> bytes:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
                   "--single-process", "--disable-setuid-sandbox"]
        )
        context = await browser.new_context(
            viewport={"width": 1920, "height": 1080},
            locale="zh-CN",
        )
        if cookies:
            await context.add_cookies(cookies)

        page = await context.new_page()
        try:
            await page.goto(url, wait_until="networkidle", timeout=60000)
            await page.wait_for_timeout(wait_seconds * 1000)
            screenshot = await page.screenshot(full_page=False, type="png")
        finally:
            await browser.close()

    return screenshot


# ============================================================
# 定时任务逻辑
# ============================================================

def add_task_log(task_id: str, level: str, message: str):
    if task_id not in task_logs:
        task_logs[task_id] = []
    entry = {"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "level": level, "msg": message}
    task_logs[task_id].append(entry)
    if len(task_logs[task_id]) > 50:
        task_logs[task_id] = task_logs[task_id][-50:]
    logger.info(f"[任务 {task_id[:8]}] [{level}] {message}")


async def execute_task(task_id: str, config: dict):
    add_task_log(task_id, "INFO", "开始执行定时任务")
    try:
        # 1. 截图
        add_task_log(task_id, "INFO", f"正在截图: {config['target_url']}")
        screenshot_bytes = await take_screenshot(
            config["target_url"], config.get("cookies", []), config.get("wait_seconds", 5)
        )
        image_base64 = base64.b64encode(screenshot_bytes).decode("utf-8")
        add_task_log(task_id, "INFO", f"截图成功，大小 {len(screenshot_bytes) // 1024} KB")

        # 2. 读取字段
        fields = await get_table_fields(config["app_token"], config["table_id"])
        fields_desc = json.dumps(fields, ensure_ascii=False, indent=2)

        # 3. AI 识别
        add_task_log(task_id, "INFO", "正在调用 AI 识别...")
        system_prompt = f"""你是一个数据识别助手。你的任务是：
1. 分析千川后台直播数据截图
2. 识别截图中的所有数据指标及其数值
3. 根据目标飞书多维表格的字段结构映射数据
4. 输出严格的 JSON 格式

目标飞书表格字段：
{fields_desc}

规则：
- 仅输出 JSON：{{"records": [{{"字段名1": "值1", "字段名2": 值2}}]}}
- 数值字段输出纯数字，文本字段输出字符串
- 日期字段使用毫秒时间戳
- 找不到对应数据的字段跳过"""

        user_prompt = "请识别这张千川后台截图中的所有数据，按表格字段映射。"
        if config.get("user_instruction", "").strip():
            user_prompt += f"\n\n【用户补充说明】\n{config['user_instruction']}"

        ai_result = await call_qwen_vision(
            api_key=config["ai_api_key"],
            api_base=config.get("ai_api_base", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
            model=config.get("ai_model", "qwen-vl-max"),
            system_prompt=system_prompt, user_prompt=user_prompt,
            image_base64=image_base64,
        )

        records = parse_ai_json(ai_result)
        add_task_log(task_id, "INFO", f"AI 识别出 {len(records)} 条记录")

        # 4. 类型转换 + 写入
        records = await convert_record_types(records, config["app_token"], config["table_id"])
        if not records:
            add_task_log(task_id, "WARN", "没有有效记录可写入")
            return

        if len(records) == 1:
            await write_table_record(config["app_token"], config["table_id"], records[0])
        else:
            await batch_write_table_records(config["app_token"], config["table_id"], records)

        add_task_log(task_id, "SUCCESS", f"成功写入 {len(records)} 条记录")

    except Exception as e:
        add_task_log(task_id, "ERROR", f"任务执行失败: {str(e)}")


async def task_scheduler_loop(task_id: str):
    while True:
        config = scheduled_tasks.get(task_id)
        if not config or not config.get("enabled", True):
            break

        now = datetime.now()
        schedule_type = config.get("schedule_type", "hourly")
        trigger_minutes = config.get("trigger_minutes", [0])
        trigger_hours = config.get("trigger_hours", [])
        should_run = False

        if schedule_type == "interval":
            interval = config.get("interval_minutes", 60)
            last_run = config.get("_last_run")
            if last_run is None:
                should_run = True
            else:
                last_dt = datetime.fromisoformat(last_run)
                if (now - last_dt).total_seconds() >= interval * 60:
                    should_run = True

        elif schedule_type == "hourly":
            if now.minute in trigger_minutes:
                last_run = config.get("_last_run")
                if last_run is None or datetime.fromisoformat(last_run).hour != now.hour:
                    should_run = True

        elif schedule_type == "daily":
            for h in trigger_hours:
                for m in trigger_minutes:
                    if now.hour == h and now.minute == m:
                        last_run = config.get("_last_run")
                        if last_run is None or datetime.fromisoformat(last_run).date() != now.date():
                            should_run = True

        if should_run:
            config["_last_run"] = now.isoformat()
            config["status"] = "running"
            try:
                await execute_task(task_id, config)
                config["status"] = "idle"
            except Exception as e:
                config["status"] = "error"
                add_task_log(task_id, "ERROR", str(e))

        await asyncio.sleep(30)


# ============================================================
# API 路由 - 手动操作
# ============================================================

class FetchFieldsRequest(BaseModel):
    app_token: str
    table_id: str


@app.post("/api/fields")
async def api_get_fields(req: FetchFieldsRequest):
    fields = await get_table_fields(req.app_token, req.table_id)
    return {"fields": fields}


@app.post("/api/recognize")
async def api_recognize(
    image: UploadFile = File(...),
    app_token: str = Form(...),
    table_id: str = Form(...),
    ai_api_key: str = Form(...),
    ai_api_base: str = Form(default="https://dashscope.aliyuncs.com/compatible-mode/v1"),
    ai_model: str = Form(default="qwen-vl-max"),
    user_instruction: str = Form(default=""),
):
    fields = await get_table_fields(app_token, table_id)
    fields_desc = json.dumps(fields, ensure_ascii=False, indent=2)
    image_bytes = await image.read()
    image_base64 = base64.b64encode(image_bytes).decode("utf-8")
    image_mime = image.content_type or "image/png"

    system_prompt = f"""你是一个数据识别助手。你的任务是：
1. 分析千川后台直播数据截图，识别所有数据指标
2. 根据目标飞书表格字段结构映射数据
3. 输出严格 JSON

目标表格字段：
{fields_desc}

规则：
- 仅输出 JSON：{{"records": [{{"字段名1": "值1", "字段名2": 值2}}]}}
- 数值字段输出纯数字（不带单位逗号），文本字段输出字符串
- 日期字段使用毫秒时间戳
- 找不到对应数据的字段跳过"""

    user_prompt = "请识别这张千川后台截图中的所有数据，按表格字段映射。"
    if user_instruction.strip():
        user_prompt += f"\n\n【用户补充说明】\n{user_instruction}"

    ai_result = await call_qwen_vision(
        api_key=ai_api_key, api_base=ai_api_base, model=ai_model,
        system_prompt=system_prompt, user_prompt=user_prompt,
        image_base64=image_base64, image_mime=image_mime,
    )

    try:
        records = parse_ai_json(ai_result)
    except json.JSONDecodeError:
        return {"success": False, "ai_raw_response": ai_result,
                "error": "AI返回无法解析为JSON"}

    return {"success": True, "recognized_records": records, "fields": fields, "ai_raw_response": ai_result}


@app.post("/api/write")
async def api_write_records(
    app_token: str = Form(...),
    table_id: str = Form(...),
    records: str = Form(...),
):
    try:
        record_list = json.loads(records)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="records 格式错误")

    record_list = await convert_record_types(record_list, app_token, table_id)
    if not record_list:
        raise HTTPException(status_code=400, detail="没有要写入的记录")

    if len(record_list) == 1:
        result = await write_table_record(app_token, table_id, record_list[0])
    else:
        result = await batch_write_table_records(app_token, table_id, record_list)
    return {"success": True, "result": result}


# ============================================================
# API 路由 - 定时任务
# ============================================================

class TaskCreateRequest(BaseModel):
    target_url: str
    cookies: list[dict]
    wait_seconds: int = 5
    ai_api_key: str
    ai_api_base: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    ai_model: str = "qwen-vl-max"
    user_instruction: str = ""
    app_token: str
    table_id: str
    task_name: str = "我的定时任务"
    schedule_type: str = "hourly"
    trigger_minutes: list[int] = [0]
    trigger_hours: list[int] = []
    interval_minutes: int = 60


@app.post("/api/tasks")
async def create_task(req: TaskCreateRequest):
    task_id = str(uuid.uuid4())
    config = req.dict()
    config["enabled"] = True
    config["status"] = "idle"
    config["created_at"] = datetime.now().isoformat()
    config["_last_run"] = None
    scheduled_tasks[task_id] = config
    save_tasks_to_file()

    loop_task = asyncio.create_task(task_scheduler_loop(task_id))
    running_loops[task_id] = loop_task
    add_task_log(task_id, "INFO", f"任务已创建: {config['task_name']}")
    return {"task_id": task_id, "message": "定时任务已创建"}


@app.get("/api/tasks")
async def list_tasks():
    result = []
    for tid, config in scheduled_tasks.items():
        result.append({
            "task_id": tid,
            "task_name": config.get("task_name", ""),
            "target_url": config.get("target_url", ""),
            "schedule_type": config.get("schedule_type", ""),
            "trigger_minutes": config.get("trigger_minutes", []),
            "trigger_hours": config.get("trigger_hours", []),
            "interval_minutes": config.get("interval_minutes", 60),
            "enabled": config.get("enabled", False),
            "status": config.get("status", "unknown"),
            "created_at": config.get("created_at", ""),
            "last_run": config.get("_last_run"),
        })
    return {"tasks": result}


@app.get("/api/tasks/{task_id}/logs")
async def get_task_logs(task_id: str):
    return {"task_id": task_id, "logs": task_logs.get(task_id, [])}


@app.post("/api/tasks/{task_id}/toggle")
async def toggle_task(task_id: str):
    config = scheduled_tasks.get(task_id)
    if not config:
        raise HTTPException(status_code=404, detail="任务不存在")
    config["enabled"] = not config.get("enabled", True)
    save_tasks_to_file()

    if config["enabled"]:
        if task_id in running_loops:
            running_loops[task_id].cancel()
        running_loops[task_id] = asyncio.create_task(task_scheduler_loop(task_id))
        add_task_log(task_id, "INFO", "任务已启用")
    else:
        if task_id in running_loops:
            running_loops[task_id].cancel()
            del running_loops[task_id]
        add_task_log(task_id, "INFO", "任务已暂停")

    return {"task_id": task_id, "enabled": config["enabled"]}


@app.post("/api/tasks/{task_id}/run")
async def run_task_now(task_id: str):
    config = scheduled_tasks.get(task_id)
    if not config:
        raise HTTPException(status_code=404, detail="任务不存在")
    asyncio.create_task(execute_task(task_id, config))
    return {"message": "任务已触发，请查看日志"}


@app.delete("/api/tasks/{task_id}")
async def delete_task(task_id: str):
    if task_id in running_loops:
        running_loops[task_id].cancel()
        del running_loops[task_id]
    scheduled_tasks.pop(task_id, None)
    task_logs.pop(task_id, None)
    save_tasks_to_file()
    return {"message": "任务已删除"}


@app.post("/api/auto")
async def api_auto_recognize_and_write(
    image: UploadFile = File(...),
    app_token: str = Form(...),
    table_id: str = Form(...),
    ai_api_key: str = Form(...),
    ai_api_base: str = Form(default="https://dashscope.aliyuncs.com/compatible-mode/v1"),
    ai_model: str = Form(default="qwen-vl-max"),
    user_instruction: str = Form(default=""),
):
    """
    一步到位接口：上传截图 → AI识别 → 类型转换 → 写入飞书
    适合 RPA / 自动化工具调用
    """
    # 1. 读取表格字段
    fields = await get_table_fields(app_token, table_id)
    fields_desc = json.dumps(fields, ensure_ascii=False, indent=2)

    # 2. 读取图片
    image_bytes = await image.read()
    image_base64 = base64.b64encode(image_bytes).decode("utf-8")
    image_mime = image.content_type or "image/png"

    # 3. AI 识别
    system_prompt = f"""你是一个数据识别助手。你的任务是：
1. 分析千川后台直播数据截图，识别所有数据指标
2. 根据目标飞书表格字段结构映射数据
3. 输出严格 JSON

目标表格字段：
{fields_desc}

规则：
- 仅输出 JSON：{{"records": [{{"字段名1": "值1", "字段名2": 值2}}]}}
- 数值字段输出纯数字（不带单位逗号），文本字段输出字符串
- 日期字段使用毫秒时间戳
- 找不到对应数据的字段跳过"""

    user_prompt = "请识别这张千川后台截图中的所有数据，按表格字段映射。"
    if user_instruction.strip():
        user_prompt += f"\n\n【用户补充说明】\n{user_instruction}"

    ai_result = await call_qwen_vision(
        api_key=ai_api_key, api_base=ai_api_base, model=ai_model,
        system_prompt=system_prompt, user_prompt=user_prompt,
        image_base64=image_base64, image_mime=image_mime,
    )

    # 4. 解析
    try:
        records = parse_ai_json(ai_result)
    except json.JSONDecodeError:
        return {"success": False, "step": "parse", "ai_raw_response": ai_result,
                "error": "AI返回无法解析为JSON"}

    if not records:
        return {"success": False, "step": "parse", "error": "未识别到数据", "ai_raw_response": ai_result}

    # 5. 类型转换
    records = await convert_record_types(records, app_token, table_id)
    if not records:
        return {"success": False, "step": "convert", "error": "类型转换后无有效记录"}

    # 6. 写入飞书
    try:
        if len(records) == 1:
            result = await write_table_record(app_token, table_id, records[0])
        else:
            result = await batch_write_table_records(app_token, table_id, records)
    except Exception as e:
        return {"success": False, "step": "write", "error": str(e), "recognized_records": records}

    return {
        "success": True,
        "records_written": len(records),
        "recognized_records": records,
        "ai_raw_response": ai_result,
    }


@app.post("/api/test-screenshot")
async def test_screenshot(
    target_url: str = Form(...),
    cookies: str = Form(default="[]"),
    wait_seconds: int = Form(default=5),
):
    try:
        cookie_list = json.loads(cookies)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="cookies 格式错误")
    screenshot_bytes = await take_screenshot(target_url, cookie_list, wait_seconds)
    image_base64 = base64.b64encode(screenshot_bytes).decode("utf-8")
    return {"success": True, "image_base64": image_base64, "size_kb": len(screenshot_bytes) // 1024}


@app.on_event("startup")
async def startup_event():
    load_tasks_from_file()
    for task_id, config in scheduled_tasks.items():
        if config.get("enabled", False):
            running_loops[task_id] = asyncio.create_task(task_scheduler_loop(task_id))
            logger.info(f"已恢复任务: {config.get('task_name', task_id[:8])}")


@app.get("/api/health")
async def health():
    pw = False
    try:
        import playwright
        pw = True
    except ImportError:
        pass
    return {
        "status": "ok",
        "feishu_configured": bool(FEISHU_APP_ID and FEISHU_APP_SECRET),
        "playwright_installed": pw,
        "active_tasks": len([t for t in scheduled_tasks.values() if t.get("enabled")]),
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
