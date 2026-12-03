"""配置加载。API 密钥只从环境变量读取。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class ModelProfile:
    key: str
    name: str
    price_input: float   # 元 / 百万 token
    price_output: float
    image_patch_px: int = 32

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

    def api_key(self) -> str | None:
        return os.environ.get(self.api.get("api_key_env", "DASHSCOPE_API_KEY"))


def _resolve(p: str | Path) -> Path:
    p = Path(p)
    return p if p.is_absolute() else PROJECT_ROOT / p


def load_settings(path: str | Path | None = None) -> Settings:
    if path is None:
        path = PROJECT_ROOT / "config" / "settings.yaml"
        if not path.exists():
            path = PROJECT_ROOT / "config" / "settings.example.yaml"
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    models = {
        k: ModelProfile(key=k, name=v["name"], price_input=float(v["price_input"]),
                        price_output=float(v["price_output"]),
                        image_patch_px=int(v.get("image_patch_px", 32)))
        for k, v in raw["models"].items()
    }
    work_dir = _resolve(raw.get("work_dir", "data/work"))
    work_dir.mkdir(parents=True, exist_ok=True)
    return Settings(raw=raw, work_dir=work_dir, models=models)


def load_categories(path: str | Path | None = None) -> CategoryRules:
    if path is None:
        path = PROJECT_ROOT / "config" / "categories.yaml"
        if not path.exists():
            path = PROJECT_ROOT / "config" / "categories.example.yaml"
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
