from unittest.mock import MagicMock

from PySide6.QtCore import Qt

from src.ui_qt.views.onboarding_dialog import OnboardingDialog


def test_wizard_has_three_plain_language_steps(qtbot):
    controller = MagicMock()
    dialog = OnboardingDialog(controller, new_apps=[])
    qtbot.addWidget(dialog)
    assert dialog.step_titles == ["欢迎", "连接 MCP 服务", "选择应用"]
    assert "WebSocket" not in dialog.visible_copy()
    assert "DPAPI" not in dialog.visible_copy()


def test_endpoint_is_masked_and_can_be_revealed(qtbot):
    controller = MagicMock()
    dialog = OnboardingDialog(controller, new_apps=[])
    qtbot.addWidget(dialog)
    dialog.show_step(1)
    assert dialog.endpoint_edit.echoMode().name == "Password"
    qtbot.mouseClick(dialog.reveal_button, Qt.MouseButton.LeftButton)
    assert dialog.endpoint_edit.echoMode().name == "Normal"


def test_only_checked_new_apps_are_completed(qtbot):
    controller = MagicMock()
    apps = [MagicMock(app_id="a", display_name="微信"), MagicMock(app_id="b", display_name="剪映")]
    dialog = OnboardingDialog(controller, new_apps=apps)
    qtbot.addWidget(dialog)
    dialog.show_step(2)
    dialog.app_checks["a"].setChecked(True)
    dialog.app_checks["b"].setChecked(False)
    qtbot.mouseClick(dialog.next_button, Qt.MouseButton.LeftButton)
    controller.complete.assert_called_once_with(["a"])


def test_new_apps_checkboxes_default_unchecked(qtbot):
    """新发现的软件在向导列表中必须默认不勾选。"""
    controller = MagicMock()
    apps = [MagicMock(app_id="a", display_name="微信"), MagicMock(app_id="b", display_name="剪映")]
    dialog = OnboardingDialog(controller, new_apps=apps)
    qtbot.addWidget(dialog)
    dialog.show_step(2)
    assert dialog.app_checks["a"].isChecked() is False
    assert dialog.app_checks["b"].isChecked() is False


def test_verification_success_reenables_complete_button_and_saves_config(qtbot):
    """完整走完第 1 -> 2 -> 3 步：验证成功后“完成设置”按钮必须恢复可点击，并能保存配置完成向导。"""
    from src.core.config import AppConfig
    from src.ui_qt.controllers.onboarding_controller import OnboardingController

    config = MagicMock()
    config.load_config.return_value = AppConfig()
    catalog = MagicMock()
    controller = OnboardingController(
        config,
        catalog,
        tester=lambda endpoint: (True, "ok"),
    )
    dialog = OnboardingDialog(controller, new_apps=[])
    qtbot.addWidget(dialog)
    dialog.show()

    # 第 1 步 -> 第 2 步
    qtbot.mouseClick(dialog.next_button, Qt.MouseButton.LeftButton)
    assert dialog.stack.currentIndex() == 1

    # 第 2 步输入连接码并点击验证
    dialog.endpoint_edit.setText("wss://api.xiaozhi.me/mcp/?token=GOOD_TOKEN")
    with qtbot.waitSignal(controller.validation_succeeded, timeout=2000):
        qtbot.mouseClick(dialog.next_button, Qt.MouseButton.LeftButton)

    # 切到第 3 步后，完成设置按钮必须恢复启用状态
    assert dialog.stack.currentIndex() == 2
    assert dialog.next_button.text() == "完成设置"
    assert dialog.next_button.isEnabled() is True
    assert dialog.back_button.isEnabled() is True

    # 点击完成设置应能成功保存配置并触发 completed
    with qtbot.waitSignal(controller.completed, timeout=2000):
        qtbot.mouseClick(dialog.next_button, Qt.MouseButton.LeftButton)

    config.save_config.assert_called_once()
    saved_cfg = config.save_config.call_args[0][0]
    assert saved_cfg.mcp_endpoint == "wss://api.xiaozhi.me/mcp/?token=GOOD_TOKEN"
    assert saved_cfg.scan_agreed is True


def test_step3_save_failure_shows_inline_error_and_keeps_finish_button(qtbot):
    """第 3 步保存配置失败时，应在第 3 步显示错误并保持“完成设置”文案与可点击状态。"""
    from src.core.config import AppConfig
    from src.ui_qt.controllers.onboarding_controller import OnboardingController

    config = MagicMock()
    config.load_config.return_value = AppConfig()
    config.save_config.side_effect = RuntimeError("DPAPI failed")
    controller = OnboardingController(
        config,
        MagicMock(),
        tester=lambda endpoint: (True, "ok"),
    )
    controller.pending_endpoint = "wss://api.xiaozhi.me/mcp/?token=GOOD_TOKEN"
    dialog = OnboardingDialog(controller, new_apps=[])
    qtbot.addWidget(dialog)
    dialog.show_step(2)

    with qtbot.waitSignal(controller.save_failed, timeout=1000):
        qtbot.mouseClick(dialog.next_button, Qt.MouseButton.LeftButton)

    assert dialog.stack.currentIndex() == 2
    assert dialog.next_button.isEnabled() is True
    assert dialog.next_button.text() == "完成设置"
    assert "未能安全保存" in dialog.save_error_label.text()


def test_apps_scroll_area_uses_light_card_surface_and_empty_hint(qtbot):
    """第 3 步应用滚动容器复用白底透明滚动样式，且无新增应用时展示友好提示。"""
    from src.ui_qt.theme import load_stylesheet

    controller = MagicMock()
    dialog = OnboardingDialog(controller, new_apps=[])
    qtbot.addWidget(dialog)
    dialog.show_step(2)

    assert dialog.apps_scroll.objectName() == "appListScrollArea"
    assert dialog.apps_host.objectName() == "appListHost"

    dialog.set_new_apps([])
    assert "未发现新增应用" in dialog.visible_copy()
    assert "QPushButton#primary:disabled" in load_stylesheet()
