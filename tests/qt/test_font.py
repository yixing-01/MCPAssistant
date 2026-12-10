"""内嵌开源中文字体（Noto Sans SC）、高 DPI 清晰渲染与样式表字体规则测试。"""

from pathlib import Path

from PySide6.QtGui import QFont, QFontDatabase, QFontInfo
from PySide6.QtWidgets import QApplication

from src.ui_qt.app import configure_application
from src.ui_qt.fonts import (
    BUNDLED_FONT_FILES,
    BUNDLED_FONT_PRIMARY_FAMILY,
    FALLBACK_FONT_FAMILIES,
    apply_application_fonts,
    get_fonts_dir,
)


def test_bundled_noto_sans_sc_font_files_exist():
    """1. 验证 Regular / Medium / Bold 三个内嵌开源字体文件均存在于资源目录。"""
    fonts_dir = get_fonts_dir()
    assert fonts_dir.is_dir(), f"内嵌字体目录不存在: {fonts_dir}"
    for filename in BUNDLED_FONT_FILES:
        font_file = fonts_dir / filename
        assert font_file.is_file(), f"缺少内嵌字体文件: {font_file}"
        assert font_file.stat().st_size > 100_000, f"字体文件体积异常过小: {font_file}"


def test_app_configuration_loads_bundled_font_and_directwrite_hinting(qtbot):
    """2. 验证 configure_application 正确加载 Noto Sans SC 多字重并启用清晰渲染策略。"""
    app = QApplication.instance() or QApplication([])

    configure_application(app)

    configured_font = app.font()
    families = configured_font.families()
    assert families[0] == BUNDLED_FONT_PRIMARY_FAMILY
    # 验证系统回退链完整保留，生僻字可安全回退
    for fallback in FALLBACK_FONT_FAMILIES:
        assert fallback in families

    # 验证高 DPI 下开启 PreferNoHinting（DirectWrite 清晰渲染）与抗锯齿
    assert configured_font.hintingPreference() == QFont.HintingPreference.PreferNoHinting
    assert bool(configured_font.styleStrategy() & QFont.StyleStrategy.PreferAntialias)

    # 验证多字重已成功注册且能被准确解析
    styles = QFontDatabase.styles(BUNDLED_FONT_PRIMARY_FAMILY)
    assert "Regular" in styles
    assert "Medium" in styles
    assert "Bold" in styles

    resolved = QFontInfo(configured_font)
    assert resolved.family() == BUNDLED_FONT_PRIMARY_FAMILY


def test_apply_application_fonts_falls_back_safely_when_fonts_dir_empty(qtbot, tmp_path):
    """3. 若字体资源目录缺失或为空，应安全回退至系统字体且保持清晰渲染策略。"""
    app = QApplication.instance() or QApplication([])
    loaded = apply_application_fonts(app, fonts_dir=tmp_path)

    assert loaded == []
    fallback_font = app.font()
    assert fallback_font.families()[0] == FALLBACK_FONT_FAMILIES[0]
    assert fallback_font.hintingPreference() == QFont.HintingPreference.PreferNoHinting

    # 恢复正常应用配置，避免影响后续测试
    configure_application(app)


def test_theme_qss_centralizes_font_family_and_avoids_tiny_cjk_sizes():
    """4. 验证 theme.qss 不分散硬编码 font-family，且已消除极小的 10px/11px 中文字号。"""
    qss_path = Path(__file__).parents[2] / "src" / "ui_qt" / "resources" / "theme.qss"
    assert qss_path.exists()
    content = qss_path.read_text(encoding="utf-8")

    assert "font-family" not in content.lower(), "字体家族应由 src/ui_qt/fonts.py 统一管理，不在 QSS 中分散声明！"
    assert "font-size: 10px" not in content, "theme.qss 中不应再保留过小的 10px 中文字号！"
    assert "font-size: 11px" not in content, "theme.qss 中不应再保留过小的 11px 中文字号！"


def test_ui_views_and_widgets_do_not_scatter_setfont_calls():
    """5. 验证视图与控件源码中不散落硬编码 setFont(QFont(...)) 调用。"""
    ui_qt_dir = Path(__file__).parents[2] / "src" / "ui_qt"
    for subdir in ("views", "widgets"):
        for py_file in (ui_qt_dir / subdir).rglob("*.py"):
            code = py_file.read_text(encoding="utf-8")
            assert "setFont(QFont(" not in code, f"{py_file.name} 中不应分散硬编码 setFont(QFont(...))"
