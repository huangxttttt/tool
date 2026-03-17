# app/dify_client.py

import json
import requests
from app.core.config import settings

class DifyClient:
    def __init__(
        self,
        *,
        dataset_name: str | None = None,
        dataset_description: str | None = None,
    ):
        self.base_url = settings.dify_api_url
        self.api_key = settings.dify_api_key

        # Dataset 配置
        self.dataset_name = dataset_name if dataset_name is not None else settings.dataset_name
        self.dataset_description = (
            dataset_description if dataset_description is not None else settings.dataset_description
        )
        
        self.embedding_model = settings.embedding_model
        self.embedding_model_provider = settings.embedding_model_provider

        self.search_method = settings.search_method
        self.top_k = settings.top_k
        self.hybrid_alpha = settings.hybrid_alpha
        self.reranking_enable = settings.reranking_enable
        self.reranking_provider_name = settings.reranking_provider_name
        self.reranking_model_name = settings.reranking_model_name
        self.score_threshold_enabled = settings.score_threshold_enabled
        self.score_threshold = settings.score_threshold

        # 文档处理规则
        self.indexing_technique = settings.indexing_technique
        self.max_tokens = settings.max_tokens
        self.separator = settings.separator
        self.remove_extra_spaces = settings.remove_extra_spaces
        self.remove_urls_emails = settings.remove_urls_emails

        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
        }

    # ------------------------
    # 创建 Dataset
    # ------------------------
    def create_dataset(self, name: str, description: str):
        url = f"{self.base_url}/datasets"

        payload = {
            "name": name,
            "description": description,
            "indexing_technique": self.indexing_technique,
            "embedding_model": self.embedding_model,
            "embedding_model_provider": self.embedding_model_provider,
            "retrieval_model": {
                "search_method": self.search_method,
                "top_k": self.top_k,
                "reranking_enable": self.reranking_enable,
                "score_threshold_enabled": self.score_threshold_enabled,
                "score_threshold": self.score_threshold
            }
        }

        r = requests.post(url, headers=self.headers, json=payload)
        r.raise_for_status()
        data = r.json()
        print(f"[Dify] Created dataset: {data}")
        return data["id"]

    # ------------------------
    # 上传文档
    # ------------------------
    def upload_file(self, dataset_id: str, filepath: str):
        url = f"{self.base_url}/datasets/{dataset_id}/document/create_by_file"

        process_rule = {
            "indexing_technique": self.indexing_technique,
            "process_rule": {
                "rules": {
                    "pre_processing_rules": [
                        {"id": "remove_extra_spaces", "enabled": self.remove_extra_spaces},
                        {"id": "remove_urls_emails", "enabled": self.remove_urls_emails}
                    ],
                    "segmentation": {
                        "separator": self.separator,
                        "max_tokens": self.max_tokens
                    }
                },
                "mode": "custom"
            }
        }

        with open(filepath, "rb") as f:
            files = {"file": f}
            data = {"data": json.dumps(process_rule, ensure_ascii=False)}
            r = requests.post(url, headers=self.headers, files=files, data=data)

        r.raise_for_status()
        resp = r.json()
        print(f"[Dify] Uploaded file to dataset {dataset_id}: {resp}")
        return resp

    # ------------------------
    # 知识库自动检查/自动创建
    # ------------------------
    def ensure_dataset(self, dataset_id_env: str | None):
        if dataset_id_env and dataset_id_env.strip():
            print(f"[Dify] Using existing dataset id: {dataset_id_env}")
            return dataset_id_env
        else:
            print("[Dify] No dataset_id found → Creating new dataset...")
            new_id = self.create_dataset(
                name=self.dataset_name,
                description=self.dataset_description,
            )
            print(new_id)
        return new_id
