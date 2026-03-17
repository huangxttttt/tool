from fastapi import FastAPI
import uvicorn
from contextlib import asynccontextmanager
from fastapi.middleware.cors import CORSMiddleware
from app.core.logger import logger
from app.tool.download import file_download as download_router
from app.tool.html import catch_html as catch_router
from app.tool.codegen import codegen as codegen_router
from app.tool.kb_creation import file_upload as upload_router
from app.tool.kb_url_upload import file_url_upload as url_upload_router
from app.tool.html.catch_html import ensure_es_index
from app.tool.ocr import ocr as ocr_router

@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动时
    logger.info("✅ start.")
    # ensure_es_index()

    yield
    # 关闭时

    logger.info("🛑 stopped.")


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],          # 开发阶段先放开，生产环境可以只写你的扩展 origin
    allow_credentials=True,
    allow_methods=["*"],          # 或者 ["POST", "OPTIONS"]
    allow_headers=["*"],          # 至少要包含 "Content-Type"
)

@app.post("/")
def read_root():
    return {"message": "Hello FastAPI"}



# 注册模块化路由
app.include_router(download_router.router)
app.include_router(catch_router.router)
app.include_router(upload_router.router)
app.include_router(url_upload_router.router)
app.include_router(codegen_router.router)
app.include_router(ocr_router.router)


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
