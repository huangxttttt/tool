from fastapi import APIRouter,Body
from app.core.config import settings
import aiohttp
import os
import asyncio
from typing import List
from datetime import date  # ✅ 新增导入
from pydantic import BaseModel

router = APIRouter(prefix="/file", tags=["文件下载模块"])


@router.get("")
async def download(url: str):
    # ✅ 以当前日期创建子目录
    today_dir = os.path.join(settings.FILE_URL, str(date.today()))
    os.makedirs(today_dir, exist_ok=True)

    filename = os.path.basename(url)
    save_path = os.path.join(today_dir, filename)

    async with aiohttp.ClientSession() as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                return {"error": f"下载失败，状态码: {resp.status}"}
            with open(save_path, "wb") as f:
                f.write(await resp.read())

    return {"message": "下载成功", "file_path": save_path}

class DownloadBatchRequest(BaseModel):
    urls: List[str]

@router.post("/download_batch")
async def download_batch(req: DownloadBatchRequest):
# async def download_batch(urls: List[str] = Body(...)):
    """
    批量下载文件接口
    参数格式：form-data，键名 urls，多值
    """
    # ✅ 以日期命名文件夹
    today_dir = os.path.join(settings.FILE_URL, str(date.today()))
    os.makedirs(today_dir, exist_ok=True)
    urls = req.urls
    async def download_file(session, url):
        filename = os.path.basename(url)
        save_path = os.path.join(today_dir, filename)

        try:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return {"url": url, "status": f"失败({resp.status})"}

                with open(save_path, "wb") as f:
                    f.write(await resp.read())

            return {"url": url, "status": "成功", "file_path": save_path}

        except Exception as e:
            return {"url": url, "status": f"异常: {str(e)}"}

    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        results = await asyncio.gather(*(download_file(session, url) for url in urls))

    return {
        "message": "批量下载完成",
        "save_dir": today_dir,
        "results": results
    }
