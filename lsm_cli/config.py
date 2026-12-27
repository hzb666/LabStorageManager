from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "http://127.0.0.1:8000/api"
CONFIG_DIR_NAME = "LabStorageManager"
CONFIG_FILE_NAME = "cli.json"
FALLBACK_FILE_NAME = ".labstoragemanager-cli.json"


def _write_config_atomic(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    content = json.dumps(data, ensure_ascii=False, indent=2)
    try:
        temp_path.write_text(content, encoding="utf-8")
        if os.name != "nt":
            temp_path.chmod(0o600)
        temp_path.replace(path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return path


def get_config_path() -> Path:
    # Windows 优先放到 APPDATA，缺失时退回用户目录隐藏文件，避免写进仓库工作区。
    appdata = os.getenv("APPDATA")
    if appdata:
        return Path(appdata) / CONFIG_DIR_NAME / CONFIG_FILE_NAME
    return Path.home() / FALLBACK_FILE_NAME


def load_config() -> dict[str, Any]:
    path = get_config_path()
    if not path.exists():
        return {"base_url": DEFAULT_BASE_URL}
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise TypeError("CLI config must be a JSON object")
    return config


def save_config(data: dict[str, Any]) -> Path:
    return _write_config_atomic(get_config_path(), data)


def clear_config() -> Path:
    path = get_config_path()
    if path.exists():
        path.unlink()
    return path


def clear_auth_data() -> Path:
    path = get_config_path()
    config = load_config()
    # logout 清理认证数据，服务地址继续沿用上次配置。
    config.pop("access_token", None)
    config.pop("token_type", None)
    config.pop("user", None)
    return _write_config_atomic(path, config)
