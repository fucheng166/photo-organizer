"""配置加载。API 密钥从系统凭据管理器或环境变量读取，不写入配置文件。"""
from __future__ import annotations

import re

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .paths import PROJECT_ROOT, app_dir, bundle_dir  # noqa: F401


@dataclass
class ModelProfile:
    key: str
    name: str
    price_input: float   # 元 / 百万 token
    price_output: float
    image_patch_px: int = 32
    thinking: bool | None = None   # 深度思考：None=不指定（模型默认），False=关闭，True=开启

    @property
    def cache_id(self) -> str:
        """结果缓存/记账用的模型标识：深度思考开关不同，结果不同，分开缓存。"""
        if self.thinking is None:
            return self.name
        return f"{self.name}-{'think' if self.thinking else 'nothink'}"

    def cost(self, in_tokens: int, out_tokens: int) -> float:
        return (in_tokens * self.price_input + out_tokens * self.price_output) / 1_000_000


@dataclass
class Category:
    name: str
    hint: str = ""
    aliases: list[str] = field(default_factory=list)


@dataclass
class CategoryRules:
    project_name: str
    categories: list[Category]
    fallback_category: str
    non_construction_category: str

    @property
    def names(self) -> list[str]:
        return [c.name for c in self.categories]

    def canonical(self, label: str | None) -> str | None:
        """把人工文件夹名或模型输出对齐到标准分类名；无法对齐返回 None。"""
        if not label:
            return None
        s = label.strip()
        for c in self.categories:
            if s == c.name:
                return c.name
        for c in self.categories:
            if s in c.aliases:
                return c.name
        # 去掉序号前缀，如 "03-基坑开挖"、"3.基坑开挖"
        stripped = s.lstrip("0123456789.-_、 ")
        if stripped != s:
            return self.canonical(stripped)
        return None

    def canonical_loose(self, label: str | None) -> str | None:
        """模型输出的宽松对齐：先精确对齐；再去掉“名称：判断要点”中冒号后的部分、引号书名号；
        最后取输出中包含的最长分类名（如“风机基础钢筋绑扎”→“钢筋绑扎”）。"""
        c = self.canonical(label)
        if c or not label:
            return c
        s = str(label).strip().strip("'\"“”‘’「」《》[]【】 ")
        head = re.split(r"[：:（(]", s, maxsplit=1)[0].strip()
        c = self.canonical(head) or self.canonical(s)
        if c:
            return c
        names = [(n, cat.name) for cat in self.categories for n in [cat.name, *cat.aliases]
                 if len(n) >= 2 and n in head]
        if names:
            return max(names, key=lambda x: len(x[0]))[1]
        return None


@dataclass
class Settings:
    raw: dict
    work_dir: Path
    models: dict[str, ModelProfile]

    @property
    def api(self) -> dict:
        return self.raw["api"]

    @property
    def image(self) -> dict:
        return self.raw["image"]

    @property
    def budget(self) -> dict:
        return self.raw["budget"]

    def model(self, key: str | None = None) -> ModelProfile:
        key = key or self.raw.get("default_model")
        if key not in self.models:
            raise KeyError(f"未知模型档案 {key!r}，可选：{list(self.models)}")
        return self.models[key]

    @property
    def key_env(self) -> str:
        return self.api.get("api_key_env", "DASHSCOPE_API_KEY")

    def key_account(self) -> str:
        from .secret_store import account_for
        return account_for(self.api.get("base_url"))

    def api_key(self) -> str | None:
        from .secret_store import get_api_key
        return get_api_key(self.key_env, self.key_account())


def _resolve(p: str | Path) -> Path:
    p = Path(p)
    return p if p.is_absolute() else app_dir() / p


def _default_config(name: str) -> Path:
    """优先用户配置（程序目录/config/name.yaml），否则内置样例。"""
    user = app_dir() / "config" / f"{name}.yaml"
    if user.exists():
        return user
    return bundle_dir() / "config" / f"{name}.example.yaml"


def load_settings(path: str | Path | None = None) -> Settings:
    if path is None:
        path = _default_config("settings")
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    models = {
        k: ModelProfile(key=k, name=v["name"], price_input=float(v["price_input"]),
                        price_output=float(v["price_output"]),
                        image_patch_px=int(v.get("image_patch_px", 32)),
                        thinking=v.get("thinking"))
        for k, v in raw["models"].items()
    }
    import logging
    logging.getLogger(__name__).info("配置文件：%s；模型：%s", path,
                                     "、".join(f"{k}={m.name}" for k, m in models.items()))
    work_dir = _resolve(raw.get("work_dir", "data/work"))
    work_dir.mkdir(parents=True, exist_ok=True)
    return Settings(raw=raw, work_dir=work_dir, models=models)


def user_settings_path() -> Path:
    return app_dir() / "config" / "settings.yaml"


def save_model_settings(models: dict[str, dict], api: dict | None = None) -> Path:
    """保存接口和三档模型设置到 程序目录/config/settings.yaml（其他设置保持不变）。

    models: {"flash": {"name":..., "price_input":..., "price_output":...}, ...}
    api: 可选，{"base_url":..., "use_json_mode":..., "provider":...}（不含密钥，密钥只进凭据管理器）
    """
    src = _default_config("settings")
    raw = yaml.safe_load(Path(src).read_text(encoding="utf-8"))
    for k, v in models.items():
        m = dict(raw["models"].get(k) or {})
        m.update(name=str(v["name"]).strip(), price_input=float(v["price_input"]),
                 price_output=float(v["price_output"]))
        if "thinking" in v:
            if v["thinking"] is None:
                m.pop("thinking", None)
            else:
                m["thinking"] = bool(v["thinking"])
        raw["models"][k] = m
    if api:
        bad = [k for k in api if "key" in k.lower() and k != "api_key_env"]
        if bad:
            raise ValueError("密钥不能写入配置文件")
        raw["api"].update(api)
    dst = user_settings_path()
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".tmp")
    tmp.write_text("# 由“工具 → 接口与模型设置”保存；价格单位：元/百万 Token，请按服务商官方价格页核实\n"
                   "# API 密钥不保存在这里（保存在 Windows 凭据管理器）\n"
                   + yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    tmp.replace(dst)
    return dst


def load_categories(path: str | Path | None = None) -> CategoryRules:
    if path is None:
        path = _default_config("categories")
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    cats = [Category(name=c["name"], hint=c.get("hint", "") or "",
                     aliases=list(c.get("aliases") or [])) for c in raw["categories"]]
    rules = CategoryRules(
        project_name=raw.get("project_name", ""),
        categories=cats,
        fallback_category=raw.get("fallback_category", cats[-1].name),
        non_construction_category=raw.get("non_construction_category", ""),
    )
    for n in (rules.fallback_category, rules.non_construction_category):
        if n and n not in rules.names:
            raise ValueError(f"分类规则中缺少 {n!r}")
    return rules
