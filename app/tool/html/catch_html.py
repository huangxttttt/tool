from fastapi import APIRouter, Request
from pydantic import BaseModel
from datetime import datetime
from elasticsearch import Elasticsearch
from app.core.logger import logger
import re
from app.core.config import settings


router = APIRouter(prefix="/html", tags=["html下载"])


# =========================================
#              ES 配置
# =========================================

# =========================================

# 连接 ES

es = Elasticsearch(
    hosts=[settings.ES_HOST],
    http_auth=(settings.ES_USERNAME, settings.ES_PASSWORD),
    timeout=30,
    max_retries=3,
    retry_on_timeout=True
)

# 索引 mapping（不存在则自动创建）
ES_MAPPING = {
    "settings": {
        "analysis": {
            "analyzer": {
                "html_analyzer": {
                    "type": "custom",
                    "tokenizer": "standard",
                    "char_filter": ["html_strip"],
                    "filter": ["lowercase"]
                }
            }
        }
    },
    "mappings": {
        "properties": {
            "url": {"type": "keyword"},
            "timestamp": {"type": "date"},
            "locator": {"type": "keyword"},
            "selection_type": {"type": "keyword"},

            "html_raw": {"type": "text", "index": False},
            "text": {"type": "text", "analyzer": "html_analyzer"},

            "page_title": {"type": "text"},

            "metadata": {
                "properties": {
                    "client_ip": {"type": "ip"},
                    "user_agent": {"type": "text", "index": False},
                    "source": {"type": "keyword"}
                }
            }
        }
    }
}

# =========================================
#              FastAPI 配置
# =========================================

# 自动创建索引（如果不存在）
def ensure_es_index():
    if not es.indices.exists(index=settings.ES_INDEX):
        logger.info(f"索引不存在，正在创建：{settings.ES_INDEX}")
        es.indices.create(index=settings.ES_INDEX, body=ES_MAPPING)
        logger.info("索引创建完成")
    else:
        logger.info(f"索引已存在：{settings.ES_INDEX}")

# =========================================
#              Pydantic 模型
# =========================================
class BodyPayload(BaseModel):
    url: str = ""
    bodyHtml: str = ""
    locator: str = ""
    selectionType: str = "body"


# =========================================
#              HTML 清洗函数
# =========================================
def strip_html(html: str) -> str:
    """简单 HTML → 文本"""
    txt = re.sub(r"<[^>]+>", "", html or "")
    return txt.strip()


# =========================================
#              主接口：存储 ES
# =========================================
@router.post("/receive-body")
async def receive_body(payload: BodyPayload, request: Request):

    raw_html = payload.bodyHtml
    clean_text = strip_html(raw_html)

    client_ip = request.client.host
    user_agent = request.headers.get("user-agent", "")

    doc = {
        "url": payload.url,
        "timestamp": datetime.utcnow(),
        "locator": payload.locator,
        "selection_type": payload.selectionType,

        "html_raw": raw_html,
        "text": clean_text,

        "metadata": {
            "client_ip": client_ip,
            "user_agent": user_agent,
            "source": "chrome-extension"
        }
    }

    # 写入 ES
    res = es.index(index=settings.ES_INDEX, document=doc)

    return {
        "status": "ok",
        "es_id": res["_id"],
        "message": f"已存入 ES，HTML 长度={len(raw_html)}"
    }
