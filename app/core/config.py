from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    FILE_URL: str
    ES_HOST: str
    ES_USERNAME: str
    ES_PASSWORD: str
    ES_INDEX: str
    # structured extraction llm
    llm_enabled: bool = False
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout: int = 60
    match_source_batch_size: int = 5
    match_source_batch_max_prompt_tokens: int = 12000
    ocr_backend: str = "remote_api"
    ocr_url: str
    poppler_path: str = ""
    soffice_path: str = ""
    paddleocr_lang: str = "ch"
    paddleocr_use_angle_cls: bool = True
    paddleocr_use_gpu: bool = False
    paddleocr_device: str = ""
    paddleocr_show_log: bool = False
    paddleocr_table_only: bool = False
    paddlex_cache_home: str = ""
    paddlex_disable_model_source_check: bool = True
    paddlex_enable_mkldnn_bydefault: bool = False
    ocr_debug_dump_enabled: bool = False
    ocr_scan_result_dump_enabled: bool = False
    ocr_scan_result_dump_dir: str = ""
    ocr_pdf_dpi: int = 200
    ocr_page_concurrency: int = 4
    ocr_global_scan_concurrency: int = 8
    ocr_scan_timeout: int = 120
    ocr_scan_retries: int = 1
    ocr_scan_retry_backoff_seconds: float = 1.0
    extract_all_tables_batch_file_concurrency: int = 2
    redis_host: str = ""
    redis_port: int = 6379
    redis_db: int = 0
    redis_username: str = ""
    redis_password: str = ""
    redis_ssl: bool = False
    redis_connect_timeout: float = 3.0
    redis_socket_timeout: float = 3.0
    redis_extract_completed_topic: str = "aiExtractTopic"
    # translate配置
    translate_url: str
    translate_api_key: str
    translate_model_id: str
    language: str
    translate_enabled: bool
    # dify配置
    dify_api_key: str
    dify_api_url: str
    # 知识库配置
    dataset_name: str
    dataset_description: str
    dataset_id: str
    url_dataset_name: str = ""
    url_dataset_description: str = ""
    url_dataset_id: str = ""
    # 索引模式配置
    indexing_technique: str
    # embedding 配置
    embedding_model: str
    embedding_model_provider: str
    # 检索配置
    search_method: str
    top_k: int
    hybrid_alpha: float
    reranking_enable: bool
    reranking_provider_name: str
    reranking_model_name: str
    score_threshold_enabled: bool
    score_threshold: float
    # 文档处理配置
    max_tokens: int
    separator: str
    remove_extra_spaces: bool
    remove_urls_emails: bool

    # Límites
    MAX_FILE_SIZE: int = 10 * 1024 * 1024 * 10  # 10MB
    ALLOWED_EXTENSIONS: set = {".jpg", ".jpeg", ".png", ".pdf", ".webp"}

    # Rutas
    UPLOAD_DIR: str = "/app/uploads"
    OUTPUT_DIR: str = "/app/outputs"

    # v2 里不再用内部 Config 类，而是用 model_config
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",  # 多余的环境变量忽略，不报错
    )

settings = Settings()
