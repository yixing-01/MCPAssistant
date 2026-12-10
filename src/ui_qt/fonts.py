"""MCP助手内嵌开源字体加载与高 DPI 清晰渲染配置模块。

统一加载随包内嵌的 Noto Sans SC 多字重字体（Regular / Medium / Bold），
并在 Windows 分数倍高 DPI 缩放下启用 DirectWrite 无强制微调与抗锯齿策略，
彻底消除旧版 GDI 渲染下中文字体发虚、笔画粗细不均以及缺少 Medium 字重的问题。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Sequence

from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication

# 内嵌字体文件名（按常规、中等、粗体顺序注册）
BUNDLED_FONT_FILES: tuple[str, ...] = (
    "NotoSansSC-Regular.otf",
    "NotoSansSC-Medium.otf",
    "NotoSansSC-Bold.otf",
)

# 内嵌主字体家族名与系统安全回退链
BUNDLED_FONT_PRIMARY_FAMILY = "Noto Sans SC"
FALLBACK_FONT_FAMILIES: tuple[str, ...] = (
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "Segoe UI",
)

# 记录已注册的字体文件绝对路径与对应家族，避免重复加载
_REGISTERED_FONT_PATHS: dict[str, list[str]] = {}


def get_fonts_dir() -> Path:
    """获取内嵌字体资源目录（兼容源码运行与 PyInstaller 打包运行）。"""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = Path(sys._MEIPASS)
        candidate = base / "src" / "ui_qt" / "resources" / "fonts"
        if candidate.exists():
            return candidate
        candidate2 = base / "resources" / "fonts"
        if candidate2.exists():
            return candidate2
    return Path(__file__).resolve().parent / "resources" / "fonts"


def register_bundled_fonts(fonts_dir: Path | None = None) -> list[str]:
    """注册内嵌的 Noto Sans SC 字体文件，返回可用主字体家族列表（幂等）。"""
    target_dir = fonts_dir if fonts_dir is not None else get_fonts_dir()
    loaded_families: list[str] = []

    if not target_dir.exists():
        return loaded_families

    for filename in BUNDLED_FONT_FILES:
        font_path = target_dir / filename
        if not font_path.is_file():
            continue

        resolved_key = str(font_path.resolve())
        if resolved_key in _REGISTERED_FONT_PATHS:
            families = _REGISTERED_FONT_PATHS[resolved_key]
        else:
            font_id = QFontDatabase.addApplicationFont(resolved_key)
            if font_id == -1:
                continue
            families = list(QFontDatabase.applicationFontFamilies(font_id))
            _REGISTERED_FONT_PATHS[resolved_key] = families

        for family in families:
            # 优先收集主家族名（例如 "Noto Sans SC"），避免子样式别名污染主顺序
            if family == BUNDLED_FONT_PRIMARY_FAMILY and family not in loaded_families:
                loaded_families.insert(0, family)
            elif family not in loaded_families and not family.endswith((" Medium", " Bold", " Regular")):
                loaded_families.append(family)

    return loaded_families


def build_application_font(
    base_font: QFont | None = None,
    primary_families: Sequence[str] | None = None,
    pixel_size: int = 14,
) -> QFont:
    """构造具备多字重支持、安全回退链及清晰抗锯齿策略的全局 QFont。"""
    font = QFont(base_font) if base_font is not None else QFont()

    # 汇总按优先级排列的字体家族回退链：内嵌 Noto Sans SC -> Windows 系统 UI 字体 -> 原默认字体
    ordered_families: list[str] = []
    for fam in primary_families or ():
        if fam and fam not in ordered_families:
            ordered_families.append(fam)
    for fam in FALLBACK_FONT_FAMILIES:
        if fam not in ordered_families:
            ordered_families.append(fam)
    if base_font is not None:
        base_fam = base_font.family()
        if base_fam and base_fam not in ordered_families:
            ordered_families.append(base_fam)

    if ordered_families:
        font.setFamilies(ordered_families)

    font.setPixelSize(pixel_size)
    # 在 Windows 分数倍高 DPI 下使用 PreferNoHinting 触发 DirectWrite 现代渲染，避免 GDI 细笔画发虚
    font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    return font


def apply_application_fonts(app: QApplication, fonts_dir: Path | None = None) -> list[str]:
    """注册内嵌字体并将优化后的全局字体配置应用到 QApplication。"""
    loaded_families = register_bundled_fonts(fonts_dir=fonts_dir)
    app_font = build_application_font(
        base_font=app.font(),
        primary_families=loaded_families,
    )
    app.setFont(app_font)
    return loaded_families
