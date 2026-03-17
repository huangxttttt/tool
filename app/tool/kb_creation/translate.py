# app/translate.py

import os
from typing import Optional

from docutranslate.exporter.docx.docx2html_exporter import Docx2HTMLExporterConfig
from docutranslate.translator.ai_translator.docx_translator import DocxTranslatorConfig
from docutranslate.workflow.docx_workflow import DocxWorkflowConfig, DocxWorkflow
from docutranslate.workflow.txt_workflow import TXTWorkflow, TXTWorkflowConfig
from docutranslate.translator.ai_translator.txt_translator import TXTTranslatorConfig
from docutranslate.exporter.txt.txt2html_exporter import TXT2HTMLExporterConfig

import docutranslate.agents.thinking.thinking_factory as thinking_factory
thinking_factory.thinking_mode["default"] = ("reasoning_effort", "medium", None)

from app.tool.kb_creation.file_path import output_dir

class TxtTranslator:
    def __init__(self, base_url, api_key, model_id, to_lang="Chinese"):
        self.base_url = base_url
        self.api_key = api_key
        self.model_id = model_id
        self.to_lang = to_lang

    async def translate_txt(self, input_path: str, output_name: Optional[str] = None):
        name_wo, _ = os.path.splitext(os.path.basename(input_path))
        output_name = output_name or f"{name_wo}_translated.txt"

        cfg = TXTTranslatorConfig(
            base_url=self.base_url,
            api_key=self.api_key,
            model_id=self.model_id,
            to_lang=self.to_lang,
        )
        wcfg = TXTWorkflowConfig(
            translator_config=cfg,
            html_exporter_config=TXT2HTMLExporterConfig(cdn=True),
        )
        wf = TXTWorkflow(config=wcfg)
        wf.read_path(input_path)
        await wf.translate_async()
        wf.save_as_txt(name=output_name, output_dir=output_dir)
        full_path = os.path.join(output_dir, output_name)
        out_path = os.path.normpath(full_path)
        return out_path

class DocxTranslator:
    def __init__(self, base_url, api_key, model_id, to_lang="Chinese"):
        self.base_url = base_url
        self.api_key = api_key
        self.model_id = model_id
        self.to_lang = to_lang

    async def translate_docx(self, input_path: str, output_name: Optional[str] = None):
        name_wo, _ = os.path.splitext(os.path.basename(input_path))
        output_name = output_name or f"{name_wo}_translated.docx"

        cfg = DocxTranslatorConfig(
            base_url=self.base_url,
            api_key=self.api_key,
            model_id=self.model_id,
            to_lang=self.to_lang,
            insert_mode="replace",
            separator="\n",
        )
        wcfg = DocxWorkflowConfig(
            translator_config=cfg,
            html_exporter_config=Docx2HTMLExporterConfig(cdn=True),
        )
        wf = DocxWorkflow(config=wcfg)
        wf.read_path(input_path)
        await wf.translate_async()
        wf.save_as_docx(name=output_name, output_dir=output_dir)
        full_path = os.path.join(output_dir, output_name)
        out_path = os.path.normpath(full_path)
        return out_path