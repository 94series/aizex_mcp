"""Prompt 模板加载器。"""

import logging
import os
from pathlib import Path
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

# 模板搜索路径（按优先级）
TEMPLATE_DIRS = [
    Path.home() / ".aizex" / "templates",  # 用户自定义（最高优先）
    Path(__file__).parent,  # 内置模板
]


def _load_yaml(path: str) -> dict:
    """加载单个 YAML 文件。"""
    try:
        import yaml
    except ImportError:
        raise ImportError("模板功能需要 pyyaml：pip install pyyaml")
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def list_templates() -> List[dict]:
    """列出所有可用模板。返回 [{name, title, description, recipe, prompt, variables}, ...]"""
    templates = {}  # name -> dict，后加载的覆盖先加载的

    for template_dir in reversed(TEMPLATE_DIRS):  # 倒序加载，用户自定义覆盖内置
        if not template_dir.exists():
            continue
        for f in sorted(template_dir.glob("*.yaml")):
            if f.name.startswith("_") or f.name == "__init__.py":
                continue
            try:
                data = _load_yaml(str(f))
                name = f.stem
                templates[name] = {
                    "name": name,
                    "title": data.get("title", name),
                    "description": data.get("description", ""),
                    "recipe": data.get("recipe", "upload_and_process"),
                    "prompt": data.get("prompt", ""),
                    "variables": data.get("variables", {}),
                    "path": str(f),
                }
            except Exception as e:
                logger.warning(f"加载模板 {f} 失败: {e}")

    return list(templates.values())


def get_template(name: str) -> Optional[dict]:
    """按名称获取模板。"""
    for t in list_templates():
        if t["name"] == name:
            return t
    return None


def resolve_template_prompt(template_name: str, variables: dict = None) -> str:
    """解析模板并填充变量，返回最终 prompt。"""
    tmpl = get_template(template_name)
    if not tmpl:
        raise ValueError(f"模板不存在: {template_name}")

    prompt = tmpl["prompt"]

    # 填充变量：用 defaults 覆盖后再用用户传入的 variables 覆盖
    all_vars = {}
    for var_name, var_def in tmpl.get("variables", {}).items():
        if isinstance(var_def, dict):
            all_vars[var_name] = var_def.get("default", "")
        else:
            all_vars[var_name] = var_def

    if variables:
        all_vars.update(variables)

    # 简单的 {variable_name} 替换
    for key, value in all_vars.items():
        prompt = prompt.replace(f"{{{key}}}", str(value))

    return prompt
