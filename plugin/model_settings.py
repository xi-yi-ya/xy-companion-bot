"""Local model preferences and current-user encrypted OpenAI credentials."""

import base64
import json
import os
import re
from pathlib import Path

DEFAULTS = {"active": "deepseek", "fallback": True, "reasoning_effort": "low"}
MODELS = {
    "deepseek": "deepseek-flash",
    "openai": "gpt-6.2-sol",
    "openai_astra": "gpt-6.2-astra",
}
OPENAI_MODELS = frozenset(MODELS.values()) - {MODELS["deepseek"]}
REASONING_EFFORTS = ("low", "medium", "high")


class ModelSettings:
    def __init__(self, root=None):
        if root is None:
            import api_credentials

            root = Path(api_credentials.__file__).parent
        self.root = Path(root)
        self.path = self.root / "runtime/model-settings.json"
        self.key_path = self.root / "runtime/credentials/openai.dpapi"

    def read(self):
        value = json.loads(self.path.read_text("utf-8")) if self.path.exists() else {}
        # Restore old Terra profiles with the supported Sol replacement.
        if value.get("active") == "openai_terra":
            value["active"] = "openai"
        return {**DEFAULTS, **value}

    @staticmethod
    def validate(value):
        if not isinstance(value, dict) or set(value) != set(DEFAULTS):
            raise ValueError("模型设置字段不完整")
        if value["active"] not in MODELS or type(value["fallback"]) is not bool:
            raise ValueError("模型或回退设置无效")
        if value["reasoning_effort"] not in REASONING_EFFORTS:
            raise ValueError("思考档位必须为 low、medium 或 high")
        return dict(value)

    def key(self):
        if self.key_path.exists():
            from local_secrets import dpapi

            return dpapi(base64.b64decode(self.key_path.read_bytes()), True).decode()
        return os.environ.get("OPENAI_API_KEY", "").strip()

    def save_key(self, value):
        if not isinstance(value, str) or not re.fullmatch(r"sk-[A-Za-z0-9_-]{20,}", value.strip()):
            raise ValueError("OpenAI Key 格式无效；请填写密钥，而不是密钥名称")
        from local_secrets import dpapi

        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        encoded = base64.b64encode(dpapi(value.strip().encode()))
        temp = self.key_path.with_suffix(".tmp")
        temp.write_bytes(encoded)
        temp.replace(self.key_path)

    def save(self, value):
        value = self.validate(value)
        if MODELS[value["active"]] in OPENAI_MODELS and not self.key():
            raise ValueError("请先保存 OpenAI API Key")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), "utf-8")
        temp.replace(self.path)
        return self.public()

    def public(self):
        return {
            "settings": self.read(),
            "models": MODELS,
            "openai_key_configured": bool(self.key()),
        }
