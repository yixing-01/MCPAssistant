"""MCP 受控工具端到端调用与安全审计测试"""

import os
import tempfile
import pytest
from mcp.server.fastmcp import FastMCP
from src.catalog.manager import CatalogManager
from src.core.config import ConfigManager, AppConfig
from src.core.permission import permission_engine
from src.mcp_server.tools import register_mcp_tools


@pytest.fixture
def test_env():
    """搭建隔离的测试上下文"""
    with tempfile.TemporaryDirectory() as temp_dir:
        config_file = os.path.join(temp_dir, "config.json")
        secrets_file = os.path.join(temp_dir, "secrets.dat")
        catalog_file = os.path.join(temp_dir, "catalog.json")

        cfg_mgr = ConfigManager()
        cfg_mgr.config_path = config_file
        cfg_mgr.secrets_path = secrets_file
        cfg_mgr.config = AppConfig(
            allow_calculator=True,
            allow_open_url=True,
            allow_run_apps=True,
            allow_cmd_commands=False,
            allow_file_write=False,
            allowed_write_dirs=[]
        )

        cat_mgr = CatalogManager(catalog_file_path=catalog_file)
        mcp = FastMCP("TestTools")
        register_mcp_tools(mcp=mcp, config_mgr=cfg_mgr, catalog_mgr=cat_mgr)

        yield {
            "mcp": mcp,
            "cfg_mgr": cfg_mgr,
            "config_mgr": cfg_mgr,
            "cat_mgr": cat_mgr,
            "catalog_mgr": cat_mgr,
            "temp_dir": temp_dir
        }


def test_mcp_calculator(test_env):
    """测试 MCP 计算器工具"""
    mcp = test_env["mcp"]
    calc_func = None
    for tool in mcp._tool_manager.list_tools():
        if tool.name == "计算器":
            calc_func = tool.fn
            break
    assert calc_func is not None

    res_ok = calc_func(python_expression="2 + 3 * 4")
    assert res_ok["是否成功"] is True
    assert res_ok["结果"] == 14

    # 非法代码注入拒绝
    res_err = calc_func(python_expression="__import__('os').system('dir')")
    assert res_err["是否成功"] is False
    assert any(k in res_err["错误"] for k in ["未授权", "不允许", "禁止"])


def test_mcp_launch_app_security(test_env):
    """测试 MCP 软件启动工具的授权白名单保护"""
    mcp = test_env["mcp"]
    cat_mgr = test_env["cat_mgr"]
    temp_dir = test_env["temp_dir"]

    launch_func = None
    for tool in mcp._tool_manager.list_tools():
        if tool.name == "运行电脑端软件文件或程序":
            launch_func = tool.fn
            break
    assert launch_func is not None

    # 1. 尝试直接启动未授权的名称或任意路径
    res_unauth = launch_func(program_name=r"C:\Windows\System32\cmd.exe")
    assert res_unauth["是否成功"] is False
    assert "未找到" in res_unauth["错误请检查路径"]

    # 2. 手工添加并授权一个合法测试程序
    mock_exe = os.path.join(temp_dir, "myapp.exe")
    with open(mock_exe, "w") as f:
        f.write("mock")

    app_entry = cat_mgr.add_manual_app("我的应用", mock_exe, alias="myapp", authorized=True)

    # 模拟启动（对于非真实 exe，在 windows 下创建假 exe 会触发真实 subprocess，为安全我们验证已授权匹配）
    found = cat_mgr.find_authorized_app("myapp")
    assert found is not None
    assert found.display_name == "我的应用"

    # 3. 禁用后调用立即拒绝
    cat_mgr.set_app_enabled(app_entry.app_id, False)
    res_disabled = launch_func(program_name="myapp")
    assert res_disabled["是否成功"] is False
    assert "未找到" in res_disabled["错误请检查路径"] or "未被用户授权" in res_disabled["错误请检查路径"]


def test_mcp_open_url_security(test_env):
    """测试 MCP 打开网页安全限制"""
    mcp = test_env["mcp"]
    url_func = None
    for tool in mcp._tool_manager.list_tools():
        if tool.name == "在电脑上打开URL网址":
            url_func = tool.fn
            break
    assert url_func is not None

    # 拒绝 file 协议
    res_evil = url_func(url="file:///C:/Windows/win.ini")
    assert res_evil["是否成功"] is False
    assert "安全拒绝" in res_evil["错误"]


def test_mcp_file_write_security(test_env):
    """测试 MCP 文件写入受控沙箱"""
    mcp = test_env["mcp"]
    cfg_mgr = test_env["cfg_mgr"]
    temp_dir = test_env["temp_dir"]

    write_func = None
    for tool in mcp._tool_manager.list_tools():
        if tool.name == "在电脑上创建文件与写入内容":
            write_func = tool.fn
            break
    assert write_func is not None

    target_file = os.path.join(temp_dir, "test.txt")

    # 默认停用文件写入
    res_denied = write_func(file_path=target_file, content="hello")
    assert res_denied["是否成功"] is False
    assert "安全拒绝" in res_denied["错误"]

    # 开启文件写入并将 temp_dir 加入白名单
    cfg = cfg_mgr.load_config()
    cfg.allow_file_write = True
    cfg.allowed_write_dirs = [temp_dir]
    cfg_mgr.save_config(cfg)

    # 写入成功
    from unittest.mock import patch
    with patch("src.core.security.PathSandbox.is_sensitive_path", return_value=(False, "")), \
         patch("src.core.security.PathSandbox.is_safe_write_directory", return_value=(True, "")):
        res_ok = write_func(file_path=target_file, content="hello world")
        assert res_ok["是否成功"] is True
        assert os.path.exists(target_file)
        with open(target_file, "r", encoding="utf-8") as f:
            assert f.read() == "hello world"

        # 防止意外覆盖
        res_overwrite = write_func(file_path=target_file, content="overwrite")
        assert res_overwrite["是否成功"] is False
        assert "禁止自动覆盖" in res_overwrite["错误"]


def test_mcp_tools_enumeration(test_env):
    """测试 MCP 工具列表中包含单应用与批量启动/关闭对称工具，且单应用工具签名保持兼容"""
    mcp = test_env["mcp"]
    tools_dict = {t.name: t for t in mcp._tool_manager.list_tools()}
    assert "运行电脑端软件文件或程序" in tools_dict
    assert "关闭电脑端软件文件或程序" in tools_dict
    assert "批量运行电脑端软件文件或程序" in tools_dict
    assert "批量关闭电脑端软件文件或程序" in tools_dict
    assert "关闭全部当前已打开的授权软件" in tools_dict
    assert "强制退出指定已授权软件" in tools_dict

    # 验证原单工具 schema 与参数保持完全不变
    single_launch = tools_dict["运行电脑端软件文件或程序"]
    single_close = tools_dict["关闭电脑端软件文件或程序"]
    assert "program_name" in single_launch.parameters.get("properties", {})
    assert "program_name" in single_close.parameters.get("properties", {})

    # 验证批量工具参数类型为 array of string
    batch_launch = tools_dict["批量运行电脑端软件文件或程序"]
    batch_close = tools_dict["批量关闭电脑端软件文件或程序"]
    assert "program_names" in batch_launch.parameters.get("properties", {})
    assert "program_names" in batch_close.parameters.get("properties", {})

    # 验证新工具 schema 与参数
    close_all = tools_dict["关闭全部当前已打开的授权软件"]
    force_close = tools_dict["强制退出指定已授权软件"]
    assert close_all.parameters.get("properties", {}) == {}
    assert set(force_close.parameters.get("required", [])) == {"force_token"}



def test_mcp_close_app_security(test_env):
    """测试 MCP 软件关闭工具的安全白名单、总开关、授权控制与脱敏响应"""
    mcp = test_env["mcp"]
    cat_mgr = test_env["cat_mgr"]
    cfg_mgr = test_env["cfg_mgr"]
    temp_dir = test_env["temp_dir"]

    close_func = None
    for tool in mcp._tool_manager.list_tools():
        if tool.name == "关闭电脑端软件文件或程序":
            close_func = tool.fn
            break
    assert close_func is not None

    # 1. 尝试直接关闭未授权的软件
    res_unauth = close_func(program_name="未授权软件")
    assert res_unauth["是否成功"] is False
    assert res_unauth["关闭状态"] == "NOT_FOUND"
    assert "未找到" in res_unauth["错误请检查路径"]

    # 2. 手工添加软件并授权
    mock_exe = os.path.join(temp_dir, "myapp.exe")
    with open(mock_exe, "w") as f:
        f.write("mock")
    app_entry = cat_mgr.add_manual_app("我的测试软件", mock_exe, alias="testapp", authorized=True)

    # 注入 FakeWindowApi 到 cat_mgr.window_controller
    from tests.test_window_control import FakeWindowApi
    from src.catalog.window_control import WindowTarget
    fake_api = FakeWindowApi([
        WindowTarget(hwnd=999, pid=8888, process_path=mock_exe),
    ])
    cat_mgr.window_controller.api = fake_api

    # 3. 正常关闭已授权软件
    res_ok = close_func(program_name="testapp")
    assert res_ok["是否成功"] is True
    assert res_ok["关闭状态"] == "ALL_CLOSED"
    assert "已关闭该软件" in res_ok["结果"]
    assert fake_api.post_message_calls == [(999, 0x0010)]

    # 4. 软件处于托盘或后台（没有可见主窗口）
    fake_api.windows.clear()
    fake_api.closed_hwnds.clear()
    fake_api.post_message_calls.clear()
    res_no_win = close_func(program_name="testapp")
    assert res_no_win["是否成功"] is False
    assert res_no_win["关闭状态"] == "NO_WINDOWS"
    assert "当前没有可关闭的主窗口" in res_no_win["结果"]

    # 5. 用户取消授权后，关闭同样被拒绝
    cat_mgr.set_app_enabled(app_entry.app_id, False)
    res_disabled = close_func(program_name="testapp")
    assert res_disabled["是否成功"] is False
    assert res_disabled["关闭状态"] == "NOT_FOUND"
    assert "未找到" in res_disabled["错误请检查路径"] or "未被用户授权" in res_disabled["错误请检查路径"]

    # 6. 总开关关闭时拒绝
    cat_mgr.set_app_enabled(app_entry.app_id, True)
    cfg = cfg_mgr.load_config()
    cfg.allow_run_apps = False
    cfg_mgr.save_config(cfg)
    res_switch_off = close_func(program_name="testapp")
    assert res_switch_off["是否成功"] is False
    assert res_switch_off["关闭状态"] == "FEATURE_DISABLED"
    assert "安全拒绝" in res_switch_off["错误请检查路径"]


def test_mcp_batch_launch_validation(test_env):
    """测试批量运行工具的严格输入校验规则"""
    mcp = test_env["mcp"]
    batch_launch_func = next(t.fn for t in mcp._tool_manager.list_tools() if t.name == "批量运行电脑端软件文件或程序")

    # 1. 空列表拒绝
    res = batch_launch_func(program_names=[])
    assert res["是否成功"] is False
    assert "不能为空" in res["错误"]

    # 2. 超过10项拒绝
    res = batch_launch_func(program_names=[f"app{i}" for i in range(11)])
    assert res["是否成功"] is False
    assert "最多允许包含 10 个" in res["错误"]

    # 3. 非字符串元素拒绝
    res = batch_launch_func(program_names=["app1", 123])
    assert res["是否成功"] is False
    assert "必须为字符串" in res["错误"]

    # 4. 空白字符串拒绝
    res = batch_launch_func(program_names=["app1", "   "])
    assert res["是否成功"] is False
    assert "空名称" in res["错误"]

    # 5. 超长名称拒绝
    res = batch_launch_func(program_names=["a" * 101])
    assert res["是否成功"] is False
    assert "超出安全长度限制" in res["错误"]


def test_mcp_batch_launch_and_close_execution(test_env, monkeypatch):
    """测试批量运行与批量关闭的去重、顺序保持、部分失败与单次目录刷新"""
    mcp = test_env["mcp"]
    cat_mgr = test_env["cat_mgr"]
    temp_dir = test_env["temp_dir"]

    batch_launch_func = next(t.fn for t in mcp._tool_manager.list_tools() if t.name == "批量运行电脑端软件文件或程序")
    batch_close_func = next(t.fn for t in mcp._tool_manager.list_tools() if t.name == "批量关闭电脑端软件文件或程序")

    # 准备三个测试应用
    exe1 = os.path.join(temp_dir, "app1.exe")
    exe2 = os.path.join(temp_dir, "app2.exe")
    with open(exe1, "w") as f:
        f.write("mock1")
    with open(exe2, "w") as f:
        f.write("mock2")

    app1 = cat_mgr.add_manual_app("应用一", exe1, alias="app1", authorized=True)
    app2 = cat_mgr.add_manual_app("应用二", exe2, alias="app2", authorized=True)

    # 模拟 launch_app 与 window close，避免产生真实系统动作
    launched_apps = []
    def fake_launch(entry):
        launched_apps.append(entry.app_id)
        return f"已成功启动: {entry.display_name}"
    monkeypatch.setattr(cat_mgr, "launch_app", fake_launch)

    from src.catalog.window_control import WindowCloseResult, CloseStatus
    def fake_close(entry):
        if entry.app_id == app1.app_id:
            return WindowCloseResult(status=CloseStatus.ALL_CLOSED, closed_count=1, user_message=f"已关闭 {entry.display_name}")
        return WindowCloseResult(status=CloseStatus.NO_WINDOWS, closed_count=0, user_message="未发现窗口")
    monkeypatch.setattr(cat_mgr, "close_app", fake_close)

    # 监控 refresh_catalog_if_changed 被调用的次数
    refresh_calls = 0
    original_refresh = cat_mgr.refresh_catalog_if_changed
    def monitored_refresh():
        nonlocal refresh_calls
        refresh_calls += 1
        return original_refresh()
    monkeypatch.setattr(cat_mgr, "refresh_catalog_if_changed", monitored_refresh)

    # 批量启动测试：包含重复项(app1)、未授权项(unknown)
    # 输入顺序：app1, app2, app1(重复别名), unknown
    refresh_calls = 0
    res_launch = batch_launch_func(program_names=["app1", "app2", "app1", "unknown_app"])

    # 1. 验证整个批量请求只调用一次目录刷新
    assert refresh_calls == 1

    # 2. 验证去重与执行结果
    assert res_launch["是否成功"] is True
    stats = res_launch["统计"]
    assert stats["总请求数"] == 4
    assert stats["成功数"] == 2
    assert stats["跳过数"] == 1  # 第二个 app1 识别为重复跳过
    assert stats["失败数"] == 1  # unknown_app 识别为未找到

    # 3. 验证保持用户第一次提及的顺序
    details = res_launch["明细"]
    assert len(details) == 4
    assert details[0]["请求名称"] == "app1" and details[0]["结果分类"] == "SUCCESS"
    assert details[1]["请求名称"] == "app2" and details[1]["结果分类"] == "SUCCESS"
    assert details[2]["请求名称"] == "app1" and details[2]["结果分类"] == "DUPLICATE"
    assert details[3]["请求名称"] == "unknown_app" and details[3]["结果分类"] == "NOT_FOUND"

    assert launched_apps == [app1.app_id, app2.app_id]

    # 4. 批量关闭测试
    refresh_calls = 0
    res_close = batch_close_func(program_names=["app1", "app2", "app1"])
    assert refresh_calls == 1
    close_stats = res_close["统计"]
    assert close_stats["总请求数"] == 3
    assert close_stats["成功数"] == 1  # app1 成功关闭
    assert close_stats["跳过数"] == 2  # app2 无窗口跳过 + app1 重复跳过
    assert close_stats["失败数"] == 0


def test_mcp_perf_logging(test_env, caplog, monkeypatch):
    """测试分阶段耗时统计只输出一条 [MCP_PERF] 且不泄露绝对路径"""
    mcp = test_env["mcp"]
    cat_mgr = test_env["cat_mgr"]
    temp_dir = test_env["temp_dir"]

    mock_exe = os.path.join(temp_dir, "myapp.exe")
    with open(mock_exe, "w") as f:
        f.write("mock")
    cat_mgr.add_manual_app("性能测试应用", mock_exe, alias="perfapp", authorized=True)
    monkeypatch.setattr(cat_mgr, "launch_app", lambda entry: f"已启动 {entry.display_name}")

    launch_func = next(t.fn for t in mcp._tool_manager.list_tools() if t.name == "运行电脑端软件文件或程序")

    import logging
    caplog.set_level(logging.INFO)
    caplog.clear()

    res = launch_func(program_name="perfapp")
    assert res["是否成功"] is True

    perf_logs = [record.message for record in caplog.records if "[MCP_PERF]" in record.message]
    # 严格要求：每次操作只产生一条汇总日志
    assert len(perf_logs) == 1
    log_text = perf_logs[0]

    # 检查必需字段
    assert "action=launch" in log_text
    assert "target=性能测试应用" in log_text or "target=perfapp" in log_text
    assert "result=SUCCESS" in log_text
    assert "total_ms=" in log_text
    assert "catalog_check_ms=" in log_text
    assert "catalog_status=hit" in log_text or "catalog_status=refreshed" in log_text
    assert "lookup_ms=" in log_text
    assert "validation_ms=" in log_text
    assert "action_ms=" in log_text
    assert "build_result_ms=" in log_text

    # 绝不泄漏完整路径
    assert mock_exe not in log_text
    assert temp_dir not in log_text


def test_batch_close_zero_success_semantics(test_env, caplog, monkeypatch):
    """
    测试批量关闭的完整语义分支：
    1. 零成功且全为跳过（如 NO_WINDOWS）时：是否成功必须为 False，result=NO_ACTION；
    2. 零成功且存在失败（如 NOT_FOUND）时：是否成功必须为 False，result=ALL_FAILED；
    3. 部分成功（有成功有失败）时：是否成功为 True，result=PARTIAL_SUCCESS；
    4. 全部成功时：是否成功为 True，result=SUCCESS。
    """
    import logging
    from src.catalog.window_control import WindowCloseResult, CloseStatus

    mcp = test_env["mcp"]
    cat_mgr = test_env["cat_mgr"]
    temp_dir = test_env["temp_dir"]

    exe_a = os.path.join(temp_dir, "appA.exe")
    exe_b = os.path.join(temp_dir, "appB.exe")
    with open(exe_a, "w") as f:
        f.write("A")
    with open(exe_b, "w") as f:
        f.write("B")

    cat_mgr.add_manual_app("应用A", exe_a, alias="appA", authorized=True)
    cat_mgr.add_manual_app("应用B", exe_b, alias="appB", authorized=True)

    batch_close_func = next(t.fn for t in mcp._tool_manager.list_tools() if t.name == "批量关闭电脑端软件文件或程序")

    # 分支 1：全为 NO_WINDOWS 跳过 -> 零成功，是否成功=False，result=NO_ACTION
    monkeypatch.setattr(
        cat_mgr,
        "close_app",
        lambda *args, **kwargs: WindowCloseResult(status=CloseStatus.NO_WINDOWS, closed_count=0, user_message="未发现窗口")
    )
    caplog.set_level(logging.INFO)
    caplog.clear()

    res_no_action = batch_close_func(program_names=["appA", "appB"])
    assert res_no_action["是否成功"] is False, "全为 NO_WINDOWS 跳过时，是否成功必须为 False"
    assert res_no_action["统计"]["成功数"] == 0
    assert res_no_action["统计"]["跳过数"] == 2
    assert res_no_action["统计"]["失败数"] == 0
    perf_logs = [r.message for r in caplog.records if "[MCP_PERF]" in r.message and "action=batch_close" in r.message]
    assert len(perf_logs) == 1
    assert "result=NO_ACTION" in perf_logs[0]

    # 分支 2：零成功且包含未找到（NOT_FOUND） -> 是否成功=False，result=ALL_FAILED
    caplog.clear()
    res_failed = batch_close_func(program_names=["不存在的软件"])
    assert res_failed["是否成功"] is False
    assert res_failed["统计"]["成功数"] == 0
    assert res_failed["统计"]["失败数"] == 1
    perf_logs = [r.message for r in caplog.records if "[MCP_PERF]" in r.message and "action=batch_close" in r.message]
    assert "result=ALL_FAILED" in perf_logs[0]

    # 分支 3：部分成功（appA 成功关闭，不存在的软件失败） -> 是否成功=True，result=PARTIAL_SUCCESS
    def fake_close(app_entry, **kwargs):
        if app_entry.app_id.startswith("app_appA") or app_entry.alias == "appA":
            return WindowCloseResult(status=CloseStatus.ALL_CLOSED, closed_count=1, user_message="成功关闭")
        return WindowCloseResult(status=CloseStatus.NO_WINDOWS, closed_count=0, user_message="未发现窗口")

    monkeypatch.setattr(cat_mgr, "close_app", fake_close)
    caplog.clear()
    res_partial = batch_close_func(program_names=["appA", "不存在的软件"])
    assert res_partial["是否成功"] is True
    assert res_partial["统计"]["成功数"] == 1
    assert res_partial["统计"]["失败数"] == 1
    perf_logs = [r.message for r in caplog.records if "[MCP_PERF]" in r.message and "action=batch_close" in r.message]
    assert "result=PARTIAL_SUCCESS" in perf_logs[0]

    # 分支 4：全部成功 -> 是否成功=True，result=SUCCESS
    monkeypatch.setattr(
        cat_mgr,
        "close_app",
        lambda *args, **kwargs: WindowCloseResult(status=CloseStatus.ALL_CLOSED, closed_count=1, user_message="成功关闭")
    )
    caplog.clear()
    res_success = batch_close_func(program_names=["appA"])
    assert res_success["是否成功"] is True
    assert res_success["统计"]["成功数"] == 1
    assert res_success["统计"]["失败数"] == 0
    perf_logs = [r.message for r in caplog.records if "[MCP_PERF]" in r.message and "action=batch_close" in r.message]
    assert "result=SUCCESS" in perf_logs[0]


def test_safe_perf_target_path_masking(test_env, caplog):
    """
    测试 _safe_perf_target 对输入目标的脱敏：
    - Windows 盘符路径（如 D:\\Private\\Secret\\app.exe、C:/...）
    - UNC 共享路径（如 \\\\server\\share\\tool.exe）
    - POSIX 绝对路径（如 /home/user/test.sh）
    - file:// 协议路径（如 file:///C:/Users/app.exe）
    - 斜杠或反斜杠路径（如 dir/app.exe）
    在 [MCP_PERF] 日志中均统一输出为 <path-like-input>，绝不泄漏路径层级与文件名。
    """
    import logging
    from src.mcp_server.tools import _safe_perf_target

    # 1. 纯函数测试
    assert _safe_perf_target(r"D:\Private\Secret\app.exe") == "<path-like-input>"
    assert _safe_perf_target(r"C:/Windows/System32/calc.exe") == "<path-like-input>"
    assert _safe_perf_target(r"\\server\share\secret_tool.exe") == "<path-like-input>"
    assert _safe_perf_target(r"/home/admin/secret.sh") == "<path-like-input>"
    assert _safe_perf_target(r"file:///C:/Users/FakeUser/app.exe") == "<path-like-input>"
    assert _safe_perf_target(r"relative\folder\run.bat") == "<path-like-input>"
    # 非路径普通输入应保留
    assert _safe_perf_target("网易云音乐") == "网易云音乐"
    assert _safe_perf_target("notepad") == "notepad"

    # 2. 真实工具调用时的日志脱敏测试
    mcp = test_env["mcp"]
    launch_func = next(t.fn for t in mcp._tool_manager.list_tools() if t.name == "运行电脑端软件文件或程序")

    caplog.set_level(logging.INFO)
    caplog.clear()

    # 传入绝对路径作为软件名请求
    res = launch_func(program_name=r"D:\Private\Secret\app.exe")
    assert res["是否成功"] is False

    perf_logs = [r.message for r in caplog.records if "[MCP_PERF]" in r.message]
    assert len(perf_logs) == 1
    log_text = perf_logs[0]

    assert "target=<path-like-input>" in log_text
    assert "Private" not in log_text
    assert "Secret" not in log_text
    assert "app.exe" not in log_text


def test_close_all_open_authorized_apps_tool_behavior(test_env, caplog, monkeypatch):
    """测试关闭全部已授权应用工具的发现、全成功、部分仍在运行及令牌签发行为"""
    import logging
    mcp = test_env["mcp"]
    catalog_mgr = test_env["catalog_mgr"]
    close_all_func = next(t.fn for t in mcp._tool_manager.list_tools() if t.name == "关闭全部当前已打开的授权软件")

    caplog.set_level(logging.INFO)
    caplog.clear()

    # 1. 桌面无任何打开的授权软件 -> NO_ACTION
    res_no_action = close_all_func()
    assert res_no_action["是否成功"] is False
    assert res_no_action["结果分类"] == "NO_ACTION"
    assert res_no_action["统计"]["发现数"] == 0

    # 2. 模拟发现 3 个已打开应用并全成功关闭
    from src.catalog.window_control import WindowCloseResult, CloseStatus, MultiAppCloseResult, AuthorizedWindowMatch
    calc_exe = os.path.join(test_env["temp_dir"], "calc.exe")
    if not os.path.exists(calc_exe):
        with open(calc_exe, "w") as f:
            f.write("mock")
    catalog_mgr.add_manual_app("计算器", calc_exe, alias="calc", authorized=True)
    calc_exe = os.path.join(test_env["temp_dir"], "calc.exe")
    if not os.path.exists(calc_exe):
        with open(calc_exe, "w") as f:
            f.write("mock")
    catalog_mgr.add_manual_app("计算器", calc_exe, alias="calc", authorized=True)
    app_calc = catalog_mgr.find_authorized_app("计算器").app
    assert app_calc is not None

    mock_res_success = MultiAppCloseResult(
        by_app_id={
            app_calc.app_id: WindowCloseResult(status=CloseStatus.ALL_CLOSED, matched_count=1, closed_count=1, remaining_count=0, user_message="已关闭计算器")
        },
        remaining=(),
    )
    monkeypatch.setattr(catalog_mgr, "close_all_open_authorized_apps", lambda timeout_sec=3.0: mock_res_success)

    res_success = close_all_func()
    assert res_success["是否成功"] is True
    assert res_success["结果分类"] == "SUCCESS"
    assert res_success["统计"]["成功数"] == 1
    assert res_success["明细"][0]["结果分类"] == "SUCCESS"
    assert res_success["明细"][0]["强制退出确认令牌"] is None

    # 3. 模拟部分成功、部分仍在运行 (STILL_RUNNING) 并签发令牌
    mock_rem_match = AuthorizedWindowMatch(app_id=app_calc.app_id, display_name=app_calc.display_name, hwnd=101, pid=4001, process_identity=app_calc.exe_path)
    mock_res_partial = MultiAppCloseResult(
        by_app_id={
            app_calc.app_id: WindowCloseResult(status=CloseStatus.SOME_REMAINING, matched_count=1, closed_count=0, remaining_count=1, user_message="窗口仍存活")
        },
        remaining=(mock_rem_match,),
    )
    monkeypatch.setattr(catalog_mgr, "close_all_open_authorized_apps", lambda timeout_sec=3.0: mock_res_partial)

    caplog.clear()
    res_partial = close_all_func()
    assert res_partial["是否成功"] is False
    assert res_partial["结果分类"] == "PARTIAL_SUCCESS"
    assert res_partial["统计"]["仍在运行数"] == 1
    detail = res_partial["明细"][0]
    assert detail["结果分类"] == "STILL_RUNNING"
    token = detail["强制退出确认令牌"]
    assert token is not None
    assert len(token) > 10

    # 验证 token 绝不泄露在日志中
    for rec in caplog.records:
        assert token not in rec.message

    # 4. 模拟两个应用：一个成功，一个失败/身份不确定，证明单项失败不阻止其他应用成功
    mock_res_mixed = MultiAppCloseResult(
        by_app_id={
            app_calc.app_id: WindowCloseResult(status=CloseStatus.ALL_CLOSED, matched_count=1, closed_count=1, remaining_count=0, user_message="已关闭计算器"),
            "app_other": WindowCloseResult(status=CloseStatus.IDENTITY_UNCERTAIN, matched_count=1, closed_count=0, remaining_count=1, user_message="身份不确定未关闭"),
        },
        remaining=(),
    )
    monkeypatch.setattr(catalog_mgr, "close_all_open_authorized_apps", lambda timeout_sec=3.0: mock_res_mixed)
    res_mixed = close_all_func()
    assert res_mixed["是否成功"] is False
    assert res_mixed["结果分类"] == "PARTIAL_SUCCESS"
    assert res_mixed["统计"]["成功数"] == 1
    assert res_mixed["统计"]["失败数"] == 1
    cat_set = {d["结果分类"] for d in res_mixed["明细"]}
    assert cat_set == {"SUCCESS", "IDENTITY_UNCERTAIN"}


def test_force_terminate_tool_behavior(test_env, caplog, monkeypatch):
    """测试强制退出独立工具的开关守卫、单次消费及安全防护"""
    mcp = test_env["mcp"]
    config_mgr = test_env["config_mgr"]
    catalog_mgr = test_env["catalog_mgr"]
    close_all_func = next(t.fn for t in mcp._tool_manager.list_tools() if t.name == "关闭全部当前已打开的授权软件")
    force_close_func = next(t.fn for t in mcp._tool_manager.list_tools() if t.name == "强制退出指定已授权软件")

    calc_exe = os.path.join(test_env["temp_dir"], "calc.exe")
    if not os.path.exists(calc_exe):
        with open(calc_exe, "w") as f:
            f.write("mock")
    catalog_mgr.add_manual_app("计算器", calc_exe, alias="calc", authorized=True)
    app_calc = catalog_mgr.find_authorized_app("计算器").app
    assert app_calc is not None

    from src.catalog.window_control import WindowCloseResult, CloseStatus, MultiAppCloseResult, AuthorizedWindowMatch
    mock_rem_match = AuthorizedWindowMatch(app_id=app_calc.app_id, display_name=app_calc.display_name, hwnd=101, pid=4001, process_identity=app_calc.exe_path)
    mock_res_partial = MultiAppCloseResult(
        by_app_id={
            app_calc.app_id: WindowCloseResult(status=CloseStatus.SOME_REMAINING, matched_count=1, closed_count=0, remaining_count=1, user_message="窗口仍存活")
        },
        remaining=(mock_rem_match,),
    )
    monkeypatch.setattr(catalog_mgr, "close_all_open_authorized_apps", lambda timeout_sec=3.0: mock_res_partial)

    # 1. 触发正常关闭产生仍存活结果与令牌
    res = close_all_func()
    token = res["明细"][0]["强制退出确认令牌"]
    assert token is not None

    # 2. 默认权限关闭下调用强制退出 -> FEATURE_DISABLED，且令牌不被消费
    res_disabled = force_close_func(force_token=token)
    assert res_disabled["是否成功"] is False
    assert res_disabled["结果分类"] == "FEATURE_DISABLED"

    # 3. 开启权限后调用强制退出 -> SUCCESS 并消费令牌
    cfg = config_mgr.load_config()
    cfg.allow_force_close_apps = True
    config_mgr.save_config(cfg)

    # 模拟 window_controller 终止操作成功
    monkeypatch.setattr(catalog_mgr.window_controller, "force_terminate_app_process", lambda app, pid, identity: (True, "SUCCESS"))

    res_ok = force_close_func(force_token=token)
    assert res_ok["是否成功"] is True
    assert res_ok["结果分类"] == "SUCCESS"
    assert res_ok["被终止PID数"] == 1

    # 4. 重复使用该令牌被拒绝 (单次消费)
    res_reuse = force_close_func(force_token=token)
    assert res_reuse["是否成功"] is False
    assert res_reuse["结果分类"] == "INVALID_TOKEN"

    # 5. 测试目录热缓存命中 (refresh_catalog_if_changed 返回 False) 时令牌依然可用
    res2 = close_all_func()
    token2 = res2["明细"][0]["强制退出确认令牌"]
    assert token2 is not None
    monkeypatch.setattr(catalog_mgr, "refresh_catalog_if_changed", lambda: False)
    res_hot = force_close_func(force_token=token2)
    assert res_hot["是否成功"] is True
    assert res_hot["结果分类"] == "SUCCESS"

    # 6. 测试目录真实变化 (refresh_catalog_if_changed 返回 True) 时使未消费令牌全部失效
    res3 = close_all_func()
    token3 = res3["明细"][0]["强制退出确认令牌"]
    assert token3 is not None
    monkeypatch.setattr(catalog_mgr, "refresh_catalog_if_changed", lambda: True)
    res_inval = force_close_func(force_token=token3)
    assert res_inval["是否成功"] is False
    assert res_inval["结果分类"] == "INVALID_TOKEN"



