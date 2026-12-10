"""第 20 轮实机交互与代码审计缺陷回归测试。

覆盖：
1. 设置页保存后保持连接状态绿色“连接码已安全保存”不误变红；
2. 高 DPI（1.75x）下应用行与首页快捷卡片图标不缩小、不降采样；
3. 纯白单色 UWP 图标自动获得可读深色圆角承托底，彩色图标保持原样；
4. 授权失败自动切换至“需要处理”时，顶部分段标签高亮同步更新；
5. “我的应用”空列表/无搜索结果展示友好空状态提示，搜索框支持一键清除；
6. “未允许”应用行不再误导性提示“可以说：打开XXX”；
7. 帮助页背景统一使用 pageRoot 样式，且左侧导航正确高亮“帮助与故障排查”；
8. 手动停止服务映射为 ProductStatusKind.STOPPED，首页右下角状态卡随状态联动；
9. 托盘“启动/重新连接”在服务运行中触发 restart_async，停止时清理右键菜单；
10. Qt 中文翻译成功加载，设置页“保存设置”固定在底部操作栏。
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from src.bridge.pipe import ServiceStatus
from src.catalog.models import AppEntry, LaunchType
from src.core.config import AppConfig
from src.ui_qt.app import configure_application
from src.ui_qt.controllers.applications_controller import ApplicationsController
from src.ui_qt.controllers.settings_controller import SettingsController
from src.ui_qt.icon_provider import _ensure_icon_contrast
from src.ui_qt.presentation.apps import AppBucket, AppListItem
from src.ui_qt.state import ProductStatus, ProductStatusKind, map_service_status
from src.ui_qt.tray import QtTrayManager
from src.ui_qt.views.applications_page import ApplicationsPage
from src.ui_qt.views.help_page import HelpPage
from src.ui_qt.views.home_page import AppShortcutCard, HomePage
from src.ui_qt.views.main_window import MainWindow
from src.ui_qt.views.settings_page import SettingsPage
from src.ui_qt.widgets.application_row import ApplicationRow


def test_settings_save_preserves_valid_endpoint_status_label(qtbot):
    """1. 设置页保存后，已配置的有效连接码状态不得误变为红色“尚未设置连接码”。"""
    cfg_mgr = MagicMock()
    cfg_mgr.load_config.return_value = AppConfig(
        mcp_endpoint="wss://api.xiaozhi.me/mcp/?token=SECRET_TEST_TOKEN_123456"
    )
    ctrl = SettingsController(
        cfg_mgr,
        get_autostart=lambda: False,
        set_autostart=lambda _v: True,
    )
    page = SettingsPage(ctrl)
    qtbot.addWidget(page)
    assert page.connection_status_label.text() == "连接码已安全保存"

    with patch.object(QMessageBox, "information"):
        ctrl.save({"minimize_to_tray_on_close": True})

    assert page.connection_status_label.text() == "连接码已安全保存"
    assert "#16845B" in page.connection_status_label.styleSheet()


def test_high_dpi_icons_preserve_logical_and_physical_size(qtbot):
    """2. 在 1.75x 高 DPI 下设置图标不应被错误二次缩小。"""
    item = AppListItem(
        app_id="dpi-1",
        display_name="微信",
        aliases=("微信",),
        category="电脑应用",
        icon_ref="",
        is_enabled=True,
        bucket=AppBucket.ALLOWED,
        voice_example="可以说：打开微信",
        launch_type="win32",
    )
    row = ApplicationRow(item)
    card = AppShortcutCard(item)
    qtbot.addWidget(row)
    qtbot.addWidget(card)

    pm_row = QPixmap(63, 63)
    pm_row.setDevicePixelRatio(1.75)
    row.set_icon_pixmap(pm_row)
    out_row = row.icon_label.pixmap()
    assert round(out_row.deviceIndependentSize().width()) == 36
    assert round(out_row.deviceIndependentSize().height()) == 36

    # 即使传入超大高分图（128x128 @ 1.75x），逻辑尺寸也应精确保持 36x36，不被缩到 ~20px
    pm_large = QPixmap(128, 128)
    pm_large.setDevicePixelRatio(1.75)
    row.set_icon_pixmap(pm_large)
    out_large = row.icon_label.pixmap()
    assert round(out_large.deviceIndependentSize().width()) == 36

    pm_card = QPixmap(56, 56)
    pm_card.setDevicePixelRatio(1.75)
    card.set_icon_pixmap(pm_card)
    out_card = card.icon_label.pixmap()
    assert round(out_card.deviceIndependentSize().width()) == 32
    assert round(out_card.deviceIndependentSize().height()) == 32


def test_white_monochrome_uwp_icon_gets_contrast_backdrop():
    """3. 纯白单色图标自动获得深色圆角承托底，普通彩色图标保持原样。"""
    white_icon = Image.new("RGBA", (36, 36), (0, 0, 0, 0))
    for x in range(8, 28):
        for y in range(8, 28):
            white_icon.putpixel((x, y), (255, 255, 255, 255))

    enhanced = _ensure_icon_contrast(white_icon)
    # 边角内侧应填充为柔和深灰蓝承托色 (71, 84, 103, 255)
    assert enhanced.getpixel((6, 6))[:3] == (71, 84, 103)

    color_icon = Image.new("RGBA", (36, 36), (0, 0, 0, 0))
    for x in range(4, 32):
        for y in range(4, 32):
            color_icon.putpixel((x, y), (40, 120, 230, 255))
    untouched = _ensure_icon_contrast(color_icon)
    assert untouched.getpixel((0, 0)) == (0, 0, 0, 0)
    assert untouched.getpixel((10, 10)) == (40, 120, 230, 255)


def test_failed_authorization_syncs_bucket_tab_highlight(qtbot):
    """4. 单项授权失败自动转入“需要处理”分组时，顶部分段标签同步高亮“需要处理”。"""
    bad_app = AppEntry(
        app_id="bad-1",
        display_name="失效扫描软件",
        exe_path=r"C:\fake\bad.exe",
        launch_target=r"C:\fake\bad.exe",
        launch_type=LaunchType.WIN32,
        source="StartMenu",
        is_enabled=False,
        is_valid=True,
    )
    cat_mock = MagicMock()
    cat_mock.apps = {"bad-1": bad_app}
    cat_mock.get_all_apps.return_value = [bad_app]
    cat_mock.set_app_enabled.return_value = False

    controller = ApplicationsController(cat_mock, MagicMock())
    page = ApplicationsPage(controller)
    qtbot.addWidget(page)

    page._select_bucket(AppBucket.NOT_ALLOWED)
    assert page.bucket_buttons[1].isChecked() is True
    assert page.bucket_buttons[2].isChecked() is False

    with patch.object(QMessageBox, "warning"):
        controller.set_enabled("bad-1", True)

    assert page.bucket_buttons[2].isChecked() is True
    assert page.bucket_buttons[1].isChecked() is False


def test_applications_page_empty_state_and_search_clear_button(qtbot):
    """5. 空列表与无搜索结果时展示友好提示，搜索框启用一键清空按钮。"""
    cat_mock = MagicMock()
    cat_mock.get_all_apps.return_value = []
    controller = ApplicationsController(cat_mock, MagicMock())
    page = ApplicationsPage(controller)
    qtbot.addWidget(page)
    page.show()

    assert page.search.isClearButtonEnabled() is True
    assert page.empty_state_label.isVisible() is True
    assert "还没有允许" in page.empty_state_label.text()

    page._select_bucket(AppBucket.NEEDS_ATTENTION)
    assert "没有需要处理" in page.empty_state_label.text()

    page.search.setText("根本不存在的软件XYZ")
    assert "没有找到匹配" in page.empty_state_label.text()


def test_not_allowed_row_copy_does_not_mislead_voice_control(qtbot):
    """6. 未允许列表中的行不误导性展示“可以说：打开XXX”。"""
    item = AppListItem(
        app_id="na-1",
        display_name="7-Zip",
        aliases=("7-Zip",),
        category="电脑应用",
        icon_ref="",
        is_enabled=False,
        bucket=AppBucket.NOT_ALLOWED,
        voice_example="可以说：打开7-Zip",
        launch_type="win32",
    )
    row = ApplicationRow(item)
    qtbot.addWidget(row)
    assert "开启右侧开关" in row.detail_label.text()
    assert "可以说：打开7-Zip" not in row.detail_label.text()


def test_help_page_background_and_sidebar_checked_state(qtbot):
    """7. 帮助页背景采用 pageRoot，左侧“帮助与故障排查”按钮具备选中高亮态。"""
    cfg = MagicMock()
    cfg.load_config.return_value = AppConfig()
    cat = MagicMock()
    cat.get_all_apps.return_value = []
    svc = MagicMock()
    win = MainWindow(
        config_manager=cfg,
        catalog_manager=cat,
        service_controller=svc,
        skip_startup=True,
        enable_tray=False,
    )
    qtbot.addWidget(win)

    assert win.help_page.objectName() == "pageRoot"
    assert win.help_page.testAttribute(Qt.WidgetAttribute.WA_StyledBackground) is True
    assert win.help_button.isCheckable() is True

    win.open_help()
    assert win.help_button.isChecked() is True
    assert all(not btn.isChecked() for btn in win.primary_navigation_buttons)

    win._select_page(0)
    assert win.help_button.isChecked() is False
    assert win.primary_navigation_buttons[0].isChecked() is True


def test_stopped_status_and_home_dynamic_connection_card(qtbot):
    """8. 手动停止服务映射为 STOPPED 而非误报故障，首页右下角状态卡随状态联动。"""
    st = map_service_status(ServiceStatus.STOPPED, "用户已停止", has_valid_endpoint=True)
    assert st.kind is ProductStatusKind.STOPPED
    assert "已暂停" in st.title

    page = HomePage()
    qtbot.addWidget(page)
    page.set_product_status(st)
    assert "已暂停" in page.conn_tip_card._title_label.text()
    with qtbot.waitSignal(page.retry_requested, timeout=1000):
        qtbot.mouseClick(page.primary_button, Qt.MouseButton.LeftButton)

    page.set_product_status(
        ProductStatus(ProductStatusKind.ACTION_REQUIRED, "需要检查连接", "请先确认网络", "开始故障排查")
    )
    assert "需要检查" in page.conn_tip_card._title_label.text()


def test_tray_reconnects_running_bridge_and_cleans_menu(qtbot):
    """9. 托盘在服务运行中点击“启动/重新连接”触发异步重启，停止时释放菜单引用。"""
    win = QWidget()
    qtbot.addWidget(win)
    svc = MagicMock()
    bridge = MagicMock()
    bridge.is_running.return_value = True
    svc.bridge = bridge

    tray = QtTrayManager(win, svc, available_check=lambda: True)
    assert tray.start() is True
    assert tray._menu is not None

    tray.start_action.trigger()
    svc.restart_async.assert_called_once()
    svc.start.assert_not_called()

    tray.stop()
    assert tray._menu is None


def test_qt_chinese_translator_and_sticky_settings_footer(qtbot):
    """10. 应用配置加载 Qt 简体中文翻译，且设置页保存按钮固定于滚动区外部底部栏。"""
    app = QApplication.instance() or QApplication([])
    configure_application(app)
    assert getattr(app, "_qt_zh_translators", None)

    page = SettingsPage(MagicMock())
    qtbot.addWidget(page)
    # 保存按钮不应位于 scroll 滚动区内，而是位于固定的底部操作栏中
    assert not page.scroll.isAncestorOf(page.save_button)
    assert page.save_button.parentWidget().objectName() == "settingsFooterBar"
