# dify-tool 接口文档

本文档基于当前代码实现整理，重点说明 OCR 扫描、表格结构提取、批量任务和字段匹配相关接口。实际服务基于 FastAPI 运行，默认启动地址示例为 `http://127.0.0.1:8000`。

## 1. 服务概览

当前项目已挂载的 OCR 路由统一带有 `/ocr` 前缀，核心能力包括：

- 基础 OCR 文本识别
- 按指定 schema 提取结构化表数据
- 整份 PDF 的全部表格提取
- 多 PDF 批量表格提取
- 目标表字段与扫描结果字段映射

挂载入口见 [main.py](/E:/dify-tool/main.py) ，OCR 路由定义见 [app/tool/ocr/ocr.py](/E:/dify-tool/app/tool/ocr/ocr.py) 。

## 2. 基础信息

### 2.1 Base URL

本地默认示例：

```text
http://127.0.0.1:8000
```

### 2.2 Content-Type 约定

- 文件上传类接口：`multipart/form-data`
- JSON 请求体接口：`application/json`

### 2.3 返回格式约定

接口整体没有完全统一成单一响应模型，但大致遵循以下规则：

- 成功时通常返回 `200 OK` 或 `202 Accepted`
- 异步提交任务时通常返回：

```json
{
  "success": true,
  "message": "Job accepted",
  "job": {}
}
```

- 失败时通常返回 FastAPI 标准错误结构：

```json
{
  "detail": "错误说明"
}
```

### 2.4 文件类型与大小限制

由配置项控制，当前默认：

- 允许扩展名：`.jpg`、`.jpeg`、`.png`、`.pdf`、`.webp`
- 最大文件大小：`100MB`

配置定义见 [app/core/config.py](/E:/dify-tool/app/core/config.py#L1) 。

### 2.5 依赖服务

#### OCR 远端扫描服务

本服务不会在本地直接做 OCR 识别，而是调用远端：

```text
POST ${ocr_url}/api/v1/ocr/scan
```

相关逻辑见 [app/tool/ocr/ocr.py](/E:/dify-tool/app/tool/ocr/ocr.py#L86) 。

#### LLM 依赖

以下接口依赖 `llm_enabled=true`：

- `/ocr/api/extract`
- `/ocr/api/extract-all-tables`
- `/ocr/api/extract-all-tables/batch`
- `/ocr/api/match-table-fields/sync`
- `/ocr/api/match-table-fields`

若未开启，会返回：

```json
{
  "detail": "LLM extraction is disabled. Set llm_enabled=true to enable this endpoint."
}
```

## 3. 健康检查与基础接口

### 3.1 根接口

- 方法：`GET`
- 路径：`/ocr/`
- 说明：返回 OCR 模块基础信息和可用路由清单

响应示例：

```json
{
  "message": "OCR API",
  "version": "1.0.0",
  "mode": "remote_scan",
  "endpoints": {
    "health": "/health",
    "ocr": "/api/ocr",
    "extract": "/api/extract",
    "extract_all_tables_submit": "/api/extract-all-tables",
    "extract_all_tables_job": "/api/extract-all-tables/jobs/{job_id}",
    "extract_all_tables_batch_submit": "/api/extract-all-tables/batch",
    "extract_all_tables_batch_job": "/api/extract-all-tables/batch/{batch_job_id}",
    "match_table_fields_submit": "/api/match-table-fields",
    "match_table_fields_job": "/api/match-table-fields/jobs/{job_id}",
    "match_table_fields_sync": "/api/match-table-fields/sync",
    "docs": "/docs"
  }
}
```

### 3.2 健康检查

- 方法：`GET`
- 路径：`/ocr/health`
- 说明：检查 OCR 模块、OCR 扫描服务地址和 LLM 配置状态

响应示例：

```json
{
  "status": "healthy",
  "mode": "remote_scan",
  "scan_api_url": "http://127.0.0.1:1224/api/v1/ocr/scan",
  "llm_enabled": true,
  "llm_configured": true,
  "timestamp": "2026-03-11T10:00:00.000000"
}
```

### 3.3 可用 OCR 模式

- 方法：`GET`
- 路径：`/ocr/api/modes`
- 说明：返回基础 OCR 接口可选的 `mode`

响应示例：

```json
{
  "modes": {
    "free_ocr": {
      "description": "OCR rapido sin estructura",
      "speed": "fast",
      "use_case": "Extraccion de texto general"
    },
    "markdown": {
      "description": "Convierte documento a Markdown con estructura",
      "speed": "medium",
      "use_case": "Documentos con formato"
    },
    "grounding": {
      "description": "OCR con coordenadas de bounding boxes",
      "speed": "slow",
      "use_case": "Analisis detallado con ubicaciones"
    },
    "parse_figure": {
      "description": "Extrae informacion de figuras y diagramas",
      "speed": "medium",
      "use_case": "Graficos, tablas, diagramas"
    },
    "detailed": {
      "description": "Descripcion detallada de la imagen",
      "speed": "very_fast",
      "use_case": "Analisis de contenido visual"
    }
  }
}
```

### 3.4 清理历史文件

- 方法：`DELETE`
- 路径：`/ocr/api/cleanup`
- Query 参数：
  - `days`：可选，默认 `7`
- 说明：清理上传目录和输出目录中超过指定天数的历史文件

调用示例：

```bash
curl -X DELETE "http://127.0.0.1:8000/ocr/api/cleanup?days=7"
```

响应示例：

```json
{
  "success": true,
  "cleaned": {
    "uploads": 3,
    "outputs": 1
  },
  "days": 7
}
```

## 4. 基础 OCR 文本识别

### 4.1 接口说明

- 方法：`POST`
- 路径：`/ocr/api/ocr`
- Content-Type：`multipart/form-data`
- 说明：对图片或 PDF 执行 OCR，返回拼接后的文本

### 4.2 请求参数

| 字段名 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `file` | file | 是 | 图片或 PDF 文件 |
| `mode` | string | 否 | 可选值：`free_ocr`、`markdown`、`grounding`、`parse_figure`、`detailed`，默认 `markdown` |
| `custom_prompt` | string | 否 | 当前代码中接收但未实际参与处理 |

### 4.3 调用示例

```bash
curl -X POST "http://127.0.0.1:8000/ocr/api/ocr" \
  -F "file=@./samples/demo.pdf" \
  -F "mode=markdown"
```

### 4.4 成功响应

```json
{
  "text": "# 文档标题\n\n表格内容或普通文本..."
}
```

### 4.5 失败示例

```json
{
  "detail": "Tipo de archivo no permitido. Usar: {'.jpg', '.jpeg', '.png', '.pdf', '.webp'}"
}
```

## 5. 按 Schema 提取结构化表数据

### 5.1 接口说明

- 方法：`POST`
- 路径：`/ocr/api/extract`
- Content-Type：`multipart/form-data`
- 说明：从指定起始页开始逐页 OCR，结合 `schema_json` 提取结构化数据
- 限制：当前仅支持 `PDF`
- 前置条件：`llm_enabled=true`

### 5.2 请求参数

| 字段名 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `file` | file | 是 | PDF 文件 |
| `start_page` | int | 是 | 从第几页开始提取，页码从 `1` 开始 |
| `schema_json` | string | 是 | JSON 字符串，描述目标表及字段 |
| `mode` | string | 否 | `markdown` 或 `grounding`，默认 `markdown` |

`schema_json` 示例：

```json
{
  "table_id": "invoice_items",
  "table_name": "发票明细",
  "description": "提取发票表格中的核心字段",
  "fields": [
    {
      "field_name": "invoice_no",
      "field_type": "string",
      "description": "发票号码"
    },
    {
      "field_name": "supplier",
      "field_type": "string",
      "description": "供应商名称"
    },
    {
      "field_name": "issue_date",
      "field_type": "string",
      "description": "开票日期，格式 YYYY-MM-DD"
    },
    {
      "field_name": "amount",
      "field_type": "string",
      "description": "含税金额"
    }
  ]
}
```

### 5.3 调用示例

```bash
curl -X POST "http://127.0.0.1:8000/ocr/api/extract" \
  -F "file=@./samples/invoice.pdf" \
  -F "start_page=3" \
  -F "mode=markdown" \
  -F 'schema_json={"table_id":"invoice_items","table_name":"发票明细","description":"提取发票表格中的核心字段","fields":[{"field_name":"invoice_no","field_type":"string","description":"发票号码"},{"field_name":"supplier","field_type":"string","description":"供应商名称"},{"field_name":"issue_date","field_type":"string","description":"开票日期，格式 YYYY-MM-DD"},{"field_name":"amount","field_type":"string","description":"含税金额"}]}'
```

### 5.4 成功响应示例

```json
{
  "success": true,
  "table_id": "invoice_items",
  "table_name": "发票明细",
  "data": [
    {
      "invoice_no": "INV-2026-0001",
      "supplier": "ABC Trading Co., Ltd.",
      "issue_date": "2026-01-15",
      "amount": "12800.50"
    },
    {
      "invoice_no": "INV-2026-0002",
      "supplier": "XYZ Industrial",
      "issue_date": "2026-01-20",
      "amount": null
    }
  ],
  "meta": {
    "start_page": 3,
    "end_page": 5,
    "pages_total": 12,
    "rows": 2,
    "mode": "markdown",
    "processing_time": 18.47
  }
}
```

### 5.5 常见错误

```json
{
  "detail": "schema_json is not valid JSON: Expecting value: line 1 column 1 (char 0)"
}
```

```json
{
  "detail": "start_page out of range. PDF total pages: 12"
}
```

## 6. 整份 PDF 全表提取

### 6.1 接口说明

该能力用于扫描整份 PDF，识别其中所有表格片段，并自动进行续表合并。服务端采用异步任务模式：

- 提交任务后立即返回 `job_id`
- 客户端通过轮询查询状态
- 完成后返回最终提取结果

前置条件：

- 仅支持 `PDF`
- 需要 `llm_enabled=true`

### 6.2 提交单文件任务

- 方法：`POST`
- 路径：`/ocr/api/extract-all-tables`
- Content-Type：`multipart/form-data`

请求参数：

| 字段名 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `file` | file | 是 | PDF 文件 |

调用示例：

```bash
curl -X POST "http://127.0.0.1:8000/ocr/api/extract-all-tables" \
  -F "file=@./samples/invoice.pdf"
```

提交成功响应示例：

```json
{
  "success": true,
  "message": "Job accepted",
  "job": {
    "job_id": "0fd81f1f0993465ab235e6d88f0d32a7",
    "status": "queued",
    "filename": "invoice.pdf",
    "created_at": "2026-03-04 10:30:00",
    "updated_at": "2026-03-04 10:30:00",
    "progress": {
      "pages_total": null,
      "pages_scanned": 0,
      "table_segments_found": 0,
      "tables_merged": 0,
      "tables_parsed": 0,
      "processing_time": 0,
      "page_stats": [],
      "errors": []
    }
  }
}
```

### 6.3 查询单文件任务

- 方法：`GET`
- 路径：`/ocr/api/extract-all-tables/jobs/{job_id}`

调用示例：

```bash
curl "http://127.0.0.1:8000/ocr/api/extract-all-tables/jobs/0fd81f1f0993465ab235e6d88f0d32a7"
```

任务执行中响应示例：

```json
{
  "success": true,
  "status": "running",
  "job": {
    "job_id": "0fd81f1f0993465ab235e6d88f0d32a7",
    "status": "running",
    "filename": "invoice.pdf",
    "created_at": "2026-03-04 10:30:00",
    "updated_at": "2026-03-04 10:31:05",
    "progress": {
      "pages_total": 12,
      "pages_scanned": 8,
      "table_segments_found": 6,
      "tables_merged": 3,
      "tables_parsed": 3,
      "processing_time": 15.42,
      "page_stats": [],
      "errors": []
    }
  }
}
```

任务完成响应示例：

```json
{
  "success": true,
  "status": "completed",
  "tables": [
    {
      "table_index": 1,
      "start_page": 2,
      "end_page": 3,
      "table_info": {
        "table_name": "采购明细",
        "headers": [
          "物料编码",
          "物料名称",
          "数量",
          "单价"
        ],
        "rows": [
          {
            "物料编码": "A001",
            "物料名称": "零件A",
            "数量": "10",
            "单价": "23.50"
          }
        ],
        "summary": "采购明细表"
      }
    }
  ],
  "meta": {
    "pages_total": 12,
    "pages_scanned": 12,
    "table_segments_found": 6,
    "tables_merged": 3,
    "tables_parsed": 3,
    "processing_time": 26.18,
    "page_stats": [],
    "errors": []
  }
}
```

说明：

- `tables` 为整份 PDF 识别出的逻辑表列表
- `table_info` 由扫描结果汇总得到，不对表头和行内容做二次改写
- `page_stats` 与 `errors` 用于展示逐页扫描情况和异常

### 6.4 取消单文件任务

- 方法：`DELETE`
- 路径：`/ocr/api/extract-all-tables/jobs/{job_id}`

调用示例：

```bash
curl -X DELETE "http://127.0.0.1:8000/ocr/api/extract-all-tables/jobs/0fd81f1f0993465ab235e6d88f0d32a7"
```

响应示例：

```json
{
  "success": true,
  "status": "cancelling",
  "message": "Cancellation requested",
  "job": {
    "job_id": "0fd81f1f0993465ab235e6d88f0d32a7",
    "status": "cancelling",
    "filename": "invoice.pdf",
    "created_at": "2026-03-04 10:30:00",
    "updated_at": "2026-03-04 10:31:20",
    "progress": {
      "pages_total": 12,
      "pages_scanned": 8,
      "table_segments_found": 6,
      "tables_merged": 3,
      "tables_parsed": 3,
      "processing_time": 15.42,
      "page_stats": [],
      "errors": []
    }
  }
}
```

### 6.5 任务状态说明

单文件任务常见状态：

- `queued`：已提交，等待执行
- `running`：执行中
- `cancelling`：已请求取消
- `completed`：执行完成
- `failed`：执行失败
- `cancelled`：已取消

## 7. 批量 PDF 全表提取

### 7.1 提交批量任务

- 方法：`POST`
- 路径：`/ocr/api/extract-all-tables/batch`
- Content-Type：`multipart/form-data`
- 说明：一次提交多个 PDF，每个文件独立提取、独立产出结果

请求参数：

| 字段名 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `files` | file[] | 是 | 多个 PDF 文件 |

调用示例：

```bash
curl -X POST "http://127.0.0.1:8000/ocr/api/extract-all-tables/batch" \
  -F "files=@./samples/invoice-a.pdf" \
  -F "files=@./samples/invoice-b.pdf"
```

提交成功响应示例：

```json
{
  "success": true,
  "message": "Batch job accepted",
  "batch_job": {
    "batch_job_id": "4f6a1d6f95fe4a2da0bc271377a8a4b7",
    "status": "queued",
    "created_at": "2026-03-04 11:00:00",
    "updated_at": "2026-03-04 11:00:00",
    "batch_options": {
      "file_concurrency": 2
    },
    "progress": {
      "files_total": 2,
      "files_queued": 2,
      "files_running": 0,
      "files_completed": 0,
      "files_failed": 0,
      "files_cancelled": 0,
      "pages_total": null,
      "pages_scanned": 0,
      "table_segments_found": 0,
      "tables_merged": 0,
      "tables_parsed": 0,
      "processing_time": 0
    },
    "files": [
      {
        "file_job_id": "job_file_1",
        "status": "queued",
        "filename": "invoice-a.pdf",
        "created_at": "2026-03-04 11:00:00",
        "updated_at": "2026-03-04 11:00:00",
        "progress": {
          "pages_total": null,
          "pages_scanned": 0,
          "table_segments_found": 0,
          "tables_merged": 0,
          "tables_parsed": 0,
          "processing_time": 0,
          "page_stats": [],
          "errors": []
        }
      }
    ]
  }
}
```

### 7.2 查询批量任务

- 方法：`GET`
- 路径：`/ocr/api/extract-all-tables/batch/{batch_job_id}`

调用示例：

```bash
curl "http://127.0.0.1:8000/ocr/api/extract-all-tables/batch/4f6a1d6f95fe4a2da0bc271377a8a4b7"
```

完成响应示例：

```json
{
  "success": true,
  "status": "completed",
  "batch_job": {
    "batch_job_id": "4f6a1d6f95fe4a2da0bc271377a8a4b7",
    "status": "completed",
    "created_at": "2026-03-04 11:00:00",
    "updated_at": "2026-03-04 11:02:10",
    "batch_options": {
      "file_concurrency": 2
    },
    "progress": {
      "files_total": 2,
      "files_queued": 0,
      "files_running": 0,
      "files_completed": 2,
      "files_failed": 0,
      "files_cancelled": 0,
      "pages_total": 21,
      "pages_scanned": 21,
      "table_segments_found": 9,
      "tables_merged": 5,
      "tables_parsed": 5,
      "processing_time": 41.36
    },
    "files": [
      {
        "file_job_id": "job_file_1",
        "status": "completed",
        "filename": "invoice-a.pdf",
        "created_at": "2026-03-04 11:00:00",
        "updated_at": "2026-03-04 11:01:30",
        "progress": {
          "pages_total": 10,
          "pages_scanned": 10,
          "table_segments_found": 4,
          "tables_merged": 2,
          "tables_parsed": 2,
          "processing_time": 19.11,
          "page_stats": [],
          "errors": []
        },
        "result": {
          "success": true,
          "tables": [],
          "meta": {}
        }
      }
    ]
  }
}
```

补充说明：

- 若需要查询批量中的某个子任务，不需要新增接口
- 直接复用原单任务查询方式：`GET /ocr/api/extract-all-tables/jobs/{job_id}`
- 此时把 `job_id` 换成批量子任务返回的 `file_job_id` 即可
- 返回结构与单任务查询基本一致；执行中返回 `success + status + job`，完成后返回最终提取结果

批量子任务查询示例：

```bash
curl "http://127.0.0.1:8000/ocr/api/extract-all-tables/jobs/9c6a8b8d4b5f4b2b9a3f1b7c6d8e9f01"
```

批量子任务执行中响应示例：

```json
{
  "success": true,
  "status": "running",
  "job": {
    "batch_job_id": "4f6a1d6f95fe4a2da0bc271377a8a4b7",
    "file_job_id": "9c6a8b8d4b5f4b2b9a3f1b7c6d8e9f01",
    "status": "running",
    "filename": "invoice-a.pdf",
    "created_at": "2026-03-04 11:00:00",
    "updated_at": "2026-03-04 11:00:12",
    "progress": {
      "pages_total": 10,
      "pages_scanned": 4,
      "table_segments_found": 2,
      "tables_merged": 1,
      "tables_parsed": 1,
      "processing_time": 8.42,
      "page_stats": [],
      "errors": []
    }
  }
}
```

批量子任务完成响应示例：

```json
{
  "success": true,
  "status": "completed",
  "batch_job_id": "4f6a1d6f95fe4a2da0bc271377a8a4b7",
  "file_job_id": "9c6a8b8d4b5f4b2b9a3f1b7c6d8e9f01",
  "tables": [],
  "meta": {}
}
```

### 7.3 取消批量任务

- 方法：`DELETE`
- 路径：`/ocr/api/extract-all-tables/batch/{batch_job_id}`

调用示例：

```bash
curl -X DELETE "http://127.0.0.1:8000/ocr/api/extract-all-tables/batch/4f6a1d6f95fe4a2da0bc271377a8a4b7"
```

### 7.4 批量任务状态说明

批量任务常见状态：

- `queued`
- `running`
- `cancelling`
- `completed`
- `completed_with_errors`
- `failed`
- `cancelled`

其中：

- `completed_with_errors` 表示部分文件成功、部分文件失败或取消
- 单个文件的状态记录在 `batch_job.files[*].status`

### 7.5 批量任务结束后的 Redis 发布订阅通知

当配置了 Redis 后，批量任务相关通知分为两层：

- 批量任务结束态通知
- 批量子任务（单个文件）结束态通知

Redis 相关配置项：

- `redis_host`
- `redis_port`
- `redis_db`
- `redis_username`
- `redis_password`
- `redis_ssl`
- `redis_extract_completed_topic`

发布通道格式：

```text
db_{redis_db}_channel_{redis_extract_completed_topic}
```

默认 topic 为：

```text
aiExtractTopic
```

#### 批量任务事件

触发时机：

- `completed`
- `completed_with_errors`
- `failed`
- `cancelled`

payload 示例：

```json
{
  "event": "ocr_scan_batch_completed",
  "job_type": "ocr_scan_batch",
  "job_id": "4f6a1d6f95fe4a2da0bc271377a8a4b7",
  "status": "completed",
  "timestamp": "2026-03-11T10:00:00.000000",
  "batch_job_id": "4f6a1d6f95fe4a2da0bc271377a8a4b7"
}
```

#### 批量子任务事件

触发时机：

- `completed`
- `failed`
- `cancelled`

说明：

- 批量子任务的订阅消息类型与单文件任务保持一致，`job_type` 也是 `ocr_scan`
- 区分是否来自批量任务，依赖附加字段 `batch_job_id`、`file_job_id`、`filename`

payload 示例：

```json
{
  "event": "ocr_scan_completed",
  "job_type": "ocr_scan",
  "job_id": "file_job_id",
  "status": "completed",
  "timestamp": "2026-03-11T10:00:00.000000",
  "batch_job_id": "4f6a1d6f95fe4a2da0bc271377a8a4b7",
  "file_job_id": "file_job_id",
  "filename": "invoice-a.pdf"
}
```

若为失败或取消，可能附带 `message` 字段，例如：

```json
{
  "event": "ocr_scan_failed",
  "job_type": "ocr_scan",
  "job_id": "file_job_id",
  "status": "failed",
  "timestamp": "2026-03-11T10:00:00.000000",
  "batch_job_id": "4f6a1d6f95fe4a2da0bc271377a8a4b7",
  "file_job_id": "file_job_id",
  "filename": "invoice-a.pdf",
  "message": "OCR timeout"
}
```

## 8. 表字段匹配

该能力用于将“目标表定义”与“扫描得到的源表字段”进行映射，适合表结构标准化、字段对齐、入库前映射等场景。

### 8.1 同步匹配接口

- 方法：`POST`
- 路径：`/ocr/api/match-table-fields/sync`
- Content-Type：`application/json`
- 前置条件：`llm_enabled=true`

### 8.2 异步匹配接口

- 方法：`POST`
- 路径：`/ocr/api/match-table-fields`
- Content-Type：`application/json`
- 前置条件：`llm_enabled=true`

### 8.3 查询异步匹配任务

- 方法：`GET`
- 路径：`/ocr/api/match-table-fields/jobs/{job_id}`

### 8.4 取消异步匹配任务

- 方法：`DELETE`
- 路径：`/ocr/api/match-table-fields/jobs/{job_id}`

### 8.5 请求体结构

请求体字段：

| 字段名 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `target_tables` | array | 是 | 目标表定义列表 |
| `selected_source_tables` | array | 是 | 待匹配的源表列表 |

请求示例：

```json
{
  "target_tables": [
    {
      "table_id": "purchase_detail",
      "table_name": "采购明细",
      "fields": [
        {
          "field_id": "material_code",
          "field_name": "物料编码",
          "description": "采购物料编码"
        },
        {
          "field_id": "qty",
          "field_name": "数量",
          "description": "采购数量"
        }
      ]
    }
  ],
  "selected_source_tables": [
    {
      "table_uuid": "src_table_001",
      "headers": [
        "编码",
        "名称",
        "数量",
        "单价"
      ],
      "sample_rows": [
        {
          "编码": "A001",
          "名称": "零件A",
          "数量": "10",
          "单价": "23.50"
        }
      ]
    }
  ]
}
```

字段要求说明：

- `target_tables[*].table_id` 必须唯一且非空
- `target_tables[*].table_name` 必须非空
- `target_tables[*].fields[*].field_id` 必须唯一且非空
- `target_tables[*].fields[*].field_name` 必须非空
- `selected_source_tables[*].table_uuid` 必须唯一且非空
- `selected_source_tables[*].headers` 必须为非空数组
- `sample_rows` 可为空数组，系统只会使用前 2 行样例

### 8.6 同步调用示例

```bash
curl -X POST "http://127.0.0.1:8000/ocr/api/match-table-fields/sync" \
  -H "Content-Type: application/json" \
  -d @match-request.json
```

### 8.7 同步成功响应示例

```json
{
  "matches_by_target_table": [
    {
      "target_table_id": "purchase_detail",
      "target_table_name": "采购明细",
      "field_matches": [
        {
          "field_id": "material_code",
          "field_name": "物料编码",
          "sources": [
            {
              "table_uuid": "src_table_001",
              "source_field": "编码"
            }
          ]
        },
        {
          "field_id": "qty",
          "field_name": "数量",
          "sources": [
            {
              "table_uuid": "src_table_001",
              "source_field": "数量"
            }
          ]
        }
      ]
    }
  ],
  "meta": {
    "source_tables_total": 1,
    "target_tables_total": 1,
    "source_batch_size": 1,
    "source_batch_max_prompt_tokens": 12000,
    "batches_total": 1,
    "batches_failed": 0
  }
}
```

说明：

- 当部分 batch 失败时，响应中会附加 `partial: true`
- 同时会返回 `errors` 数组描述失败的批次

### 8.8 异步提交响应示例

```json
{
  "success": true,
  "message": "Job accepted",
  "job": {
    "job_id": "a5d2c67e3d394c0ea1d53d0f8bb8d601",
    "status": "queued",
    "created_at": "2026-03-11 10:00:00",
    "updated_at": "2026-03-11 10:00:00",
    "progress": {
      "target_tables_total": 1,
      "target_tables_done": 0,
      "source_tables_total": 1,
      "batches_total": 0,
      "batches_done": 0,
      "batches_failed": 0,
      "current_target_table_id": null,
      "processing_time": 0,
      "errors": []
    }
  }
}
```

### 8.9 异步查询响应说明

- 执行中时返回 `success + status + job`
- 完成时返回最终结果，并附加 `"status": "completed"`
- 失败或取消时返回 `success`、`status`、`job`，可能附带 `error`

字段匹配任务常见状态：

- `queued`
- `running`
- `cancelling`
- `completed`
- `failed`
- `cancelled`

## 9. 处理流程说明

### 9.1 `/ocr/api/ocr`

1. 接收上传文件
2. 若为 PDF，则先转图片
3. 按页调用远端 OCR 扫描接口
4. 拼接结果文本后返回

### 9.2 `/ocr/api/extract`

1. 从 `start_page` 开始逐页扫描
2. 从 OCR 文本中识别表格片段
3. 使用 LLM 按 `schema_json` 提取结构化字段
4. 遇到续表时继续拼接提取
5. 返回结构化数据和页码范围

### 9.3 `/ocr/api/extract-all-tables`

1. 提交异步任务
2. 后台逐页扫描 PDF
3. 从 OCR 文本中提取表格片段
4. 优先基于表头规则判断是否为续表
5. 无法确定时调用 LLM 判断是否属于同一逻辑表
6. 合并后输出 `table_info`

### 9.4 `/ocr/api/match-table-fields`

1. 校验目标表和源表输入
2. 按 batch 切分源表，控制 prompt 大小
3. 调用 LLM 进行字段候选匹配
4. 汇总各 batch 候选并做全局筛选
5. 输出目标字段与源字段的映射关系

## 10. 关键配置项

以下配置项与 OCR 文档接口最相关：

| 配置项 | 说明 | 默认值 |
| --- | --- | --- |
| `ocr_url` | 远端 OCR 服务地址 | 无 |
| `llm_enabled` | 是否启用 LLM 相关接口 | `false` |
| `llm_base_url` | LLM 服务地址 | `""` |
| `llm_api_key` | LLM 鉴权信息 | `""` |
| `llm_model` | LLM 模型名 | `""` |
| `ocr_pdf_dpi` | PDF 转图片 DPI | `200` |
| `ocr_page_concurrency` | 单 PDF 内页级并发 | `4` |
| `ocr_global_scan_concurrency` | 全局 OCR 扫描并发上限 | `8` |
| `ocr_scan_timeout` | OCR 扫描超时秒数 | `120` |
| `ocr_scan_retries` | OCR 扫描重试次数 | `1` |
| `ocr_scan_retry_backoff_seconds` | OCR 重试退避秒数 | `1.0` |
| `extract_all_tables_batch_file_concurrency` | 批量提取时文件级并发 | `2` |
| `match_source_batch_size` | 字段匹配时每批源表数 | `5` |
| `match_source_batch_max_prompt_tokens` | 字段匹配 prompt token 上限 | `12000` |

## 11. 常见错误码与排查建议

### 400 Bad Request

常见原因：

- 上传了不支持的文件类型
- `schema_json` 不是合法 JSON
- `start_page < 1`
- `start_page` 超出 PDF 页数
- 批量接口中混入了非 PDF 文件
- 字段匹配请求体结构不合法

### 404 Not Found

常见原因：

- 查询了不存在的 `job_id`
- 查询了不存在的 `batch_job_id`

### 500 Internal Server Error

常见原因：

- 文件写入失败
- PDF 转图失败
- OCR 远端扫描失败
- 内部任务执行异常

### 503 Service Unavailable

常见原因：

- 未启用 `llm_enabled=true`，但调用了依赖 LLM 的接口

## 12. 推荐调用顺序

### 场景一：只做 OCR 文本识别

1. 调用 `GET /ocr/health`
2. 调用 `POST /ocr/api/ocr`

### 场景二：提取单个固定表结构

1. 调用 `GET /ocr/health`
2. 确认 `llm_enabled=true`
3. 调用 `POST /ocr/api/extract`

### 场景三：整份 PDF 自动提取所有表

1. 调用 `POST /ocr/api/extract-all-tables`
2. 轮询 `GET /ocr/api/extract-all-tables/jobs/{job_id}`
3. 如需中断，调用 `DELETE /ocr/api/extract-all-tables/jobs/{job_id}`

### 场景四：多文件批量处理

1. 调用 `POST /ocr/api/extract-all-tables/batch`
2. 轮询 `GET /ocr/api/extract-all-tables/batch/{batch_job_id}`
3. 如需中断，调用 `DELETE /ocr/api/extract-all-tables/batch/{batch_job_id}`

### 场景五：扫描表结构与标准表字段做映射

1. 先通过 `/ocr/api/extract-all-tables` 获取源表
2. 再调用 `/ocr/api/match-table-fields/sync` 或 `/ocr/api/match-table-fields`

## 13. 代码参考

- OCR 路由主文件：[app/tool/ocr/ocr.py](/E:/dify-tool/app/tool/ocr/ocr.py)
- 应用入口：[main.py](/E:/dify-tool/main.py)
- 配置定义：[app/core/config.py](/E:/dify-tool/app/core/config.py)
