"""
千川直播数据截图 → 飞书多维表格 自动录入工具
后端服务：FastAPI
"""

import os
import json
import base64
import logging
from typing import Optional
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import httpx

# ============================================================
# 配置：飞书应用凭证由开发者在服务器环境变量中设置
# ============================================================
FEISHU_APP_ID = os.getenv("FEISHU_APP_ID", "")
FEISHU_APP_SECRET = os.getenv("FEISHU_APP_SECRET", "")

FEISHU_BASE_URL = "https://open.feishu.cn/open-apis"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="千川数据录入工具", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ============================================================
# 飞书相关接口
# ============================================================

async def get_tenant_access_token() -> str:
    """获取飞书 tenant_access_token"""
    if not FEISHU_APP_ID or not FEISHU_APP_SECRET:
        raise HTTPException(status_code=500, detail="服务器未配置飞书应用凭证 (FEISHU_APP_ID / FEISHU_APP_SECRET)")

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
    """读取飞书多维表格的字段列表"""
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
                detail=f"读取表格字段失败: {data.get('msg')} (请检查多维表格ID和数据表ID是否正确，以及飞书应用是否有权限)",
            )
        items = data.get("data", {}).get("items", [])
        return [
            {
                "field_id": f.get("field_id"),
                "field_name": f.get("field_name"),
                "type": f.get("type"),
                "ui_type": f.get("ui_type"),
            }
            for f in items
        ]


async def write_table_record(app_token: str, table_id: str, fields: dict) -> dict:
    """向飞书多维表格写入一条记录"""
    token = await get_tenant_access_token()
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{FEISHU_BASE_URL}/bitable/v1/apps/{app_token}/tables/{table_id}/records",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"fields": fields},
        )
        data = resp.json()
        if data.get("code") != 0:
            raise HTTPException(status_code=400, detail=f"写入记录失败: {data.get('msg')}")
        return data


async def batch_write_table_records(app_token: str, table_id: str, records: list[dict]) -> dict:
    """向飞书多维表格批量写入记录"""
    token = await get_tenant_access_token()
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{FEISHU_BASE_URL}/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_create",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"records": [{"fields": r} for r in records]},
        )
        data = resp.json()
        if data.get("code") != 0:
            raise HTTPException(status_code=400, detail=f"批量写入失败: {data.get('msg')}")
        return data


# ============================================================
# AI 模型调用
# ============================================================

async def call_qwen_vision(
    api_key: str,
    api_base: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    image_base64: str,
    image_mime: str = "image/png",
) -> str:
    """调用 Qwen 视觉模型（兼容 OpenAI 格式接口）"""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    # 构建消息体 - OpenAI 兼容的 vision 格式
    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": [
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{image_mime};base64,{image_base64}",
                    },
                },
                {"type": "text", "text": user_prompt},
            ],
        },
    ]

    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": 4096,
        "temperature": 0.1,
    }

    # 确保 api_base 以正确的路径结尾
    url = api_base.rstrip("/")
    if not url.endswith("/chat/completions"):
        url = url.rstrip("/") + "/chat/completions"

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code != 200:
            raise HTTPException(
                status_code=resp.status_code,
                detail=f"AI模型调用失败: {resp.text}",
            )
        data = resp.json()
        return data["choices"][0]["message"]["content"]


# ============================================================
# API 路由
# ============================================================

class FetchFieldsRequest(BaseModel):
    app_token: str
    table_id: str


@app.post("/api/fields")
async def api_get_fields(req: FetchFieldsRequest):
    """获取飞书多维表格字段列表"""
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
    """
    核心接口：识别截图 + 写入飞书表格
    1. 读取飞书表格字段结构
    2. 调用 AI 视觉模型识别截图
    3. 将识别结果写入飞书表格
    """
    # 1. 读取表格字段
    fields = await get_table_fields(app_token, table_id)
    fields_desc = json.dumps(fields, ensure_ascii=False, indent=2)

    # 2. 读取上传图片
    image_bytes = await image.read()
    image_base64 = base64.b64encode(image_bytes).decode("utf-8")
    image_mime = image.content_type or "image/png"

    # 3. 构造 AI Prompt
    system_prompt = f"""你是一个数据识别助手。你的任务是：
1. 分析用户上传的千川后台直播数据截图
2. 识别截图中的所有数据指标及其数值
3. 根据目标飞书多维表格的字段结构，将识别出的数据映射到对应字段
4. 输出严格的 JSON 格式结果

目标飞书表格的字段结构如下：
{fields_desc}

【重要规则】
- 仅输出 JSON，不要输出任何其他内容
- JSON 格式为：{{"records": [{{"字段名1": "值1", "字段名2": 值2}}]}}
- 数值类型字段请输出数字，不要带单位或逗号
- 如果截图中包含多行数据（如多个时间段/多个商品），请输出多条记录
- 如果某个字段在截图中找不到对应数据，跳过该字段不要填写
- 飞书多维表格中类型为 1 的是文本字段，类型为 2 的是数字字段，类型为 5 的是日期字段
- 对于数字字段，确保值为纯数字（整数或浮点数）
- 对于日期字段，使用时间戳（毫秒）或 "yyyy-MM-dd" 格式"""

    user_prompt = "请识别这张千川后台直播数据截图中的所有数据，并按照目标表格字段进行映射。"

    if user_instruction.strip():
        user_prompt += f"\n\n【用户补充说明】\n{user_instruction}"

    # 4. 调用 AI
    ai_result = await call_qwen_vision(
        api_key=ai_api_key,
        api_base=ai_api_base,
        model=ai_model,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        image_base64=image_base64,
        image_mime=image_mime,
    )

    # 5. 解析 AI 返回的 JSON
    try:
        # 尝试从可能的 markdown 代码块中提取 JSON
        cleaned = ai_result.strip()
        if cleaned.startswith("```"):
            # 去掉 ```json 和 ```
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
            records = parsed["records"]
        elif isinstance(parsed, list):
            records = parsed
        else:
            # 可能是单条记录
            records = [parsed]
    except json.JSONDecodeError:
        return {
            "success": False,
            "ai_raw_response": ai_result,
            "error": "AI返回的内容无法解析为JSON，请检查截图是否清晰或调整指令说明",
        }

    # 6. 返回识别结果（先预览，不直接写入）
    return {
        "success": True,
        "recognized_records": records,
        "fields": fields,
        "ai_raw_response": ai_result,
    }


@app.post("/api/write")
async def api_write_records(
    app_token: str = Form(...),
    table_id: str = Form(...),
    records: str = Form(...),  # JSON string
):
    """确认写入：将识别结果写入飞书表格"""
    try:
        record_list = json.loads(records)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="records 格式错误")

    if not record_list:
        raise HTTPException(status_code=400, detail="没有要写入的记录")

    if len(record_list) == 1:
        result = await write_table_record(app_token, table_id, record_list[0])
    else:
        result = await batch_write_table_records(app_token, table_id, record_list)

    return {"success": True, "result": result}


@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "feishu_configured": bool(FEISHU_APP_ID and FEISHU_APP_SECRET),
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
