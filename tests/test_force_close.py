"""测试强制退出授权令牌存储库 (ForceCloseGrantStore) 生命周期与安全约束"""

from src.catalog.force_close import ForceCloseGrant, ForceCloseGrantStore


def test_force_grant_is_bound_single_use_and_expires():
    now = [100.0]
    store = ForceCloseGrantStore(clock=lambda: now[0], token_factory=lambda: "token")
    grant = store.issue(app_id="app-1", pid=42, process_identity="identity")
    assert grant.token == "token"
    assert grant.app_id == "app-1"
    assert grant.pid == 42
    assert grant.process_identity == "identity"
    assert grant.expires_at == 160.0

    assert store.peek("token") == grant
    assert store.consume("token") == grant
    assert store.consume("token") is None

    # 重新生成并验证过期
    expired = store.issue(app_id="app-1", pid=42, process_identity="identity")
    now[0] += 61.0
    assert store.peek(expired.token) is None
    assert store.consume(expired.token) is None


def test_catalog_change_invalidates_all_force_grants():
    store = ForceCloseGrantStore(token_factory=lambda: "token")
    store.issue(app_id="app-1", pid=42, process_identity="identity")
    cleared = store.invalidate_all()
    assert cleared == 1
    assert store.consume("token") is None


def test_force_grant_revoke_specific_token():
    tokens = ["token1", "token2"]
    store = ForceCloseGrantStore(token_factory=lambda: tokens.pop(0))
    g1 = store.issue(app_id="app-1", pid=41, process_identity="id1")
    g2 = store.issue(app_id="app-2", pid=42, process_identity="id2")
    assert store.revoke(g1.token) is True
    assert store.revoke(g1.token) is False
    assert store.consume(g1.token) is None
    assert store.consume(g2.token) == g2


from unittest.mock import MagicMock
from src.catalog.models import AppEntry, LaunchType, make_stable_identity
from src.catalog.manager import CatalogManager


def make_manager_app(app_id="app-1", is_enabled=True, exe_path=r"C:\Apps\Player\player.exe"):
    return AppEntry(
        app_id=app_id,
        display_name="Player",
        exe_path=exe_path,
        launch_type=LaunchType.WIN32,
        launch_target=exe_path,
        stable_identity=make_stable_identity(LaunchType.WIN32, exe_path),
        source="StartMenu",
        is_enabled=is_enabled,
        is_valid=True,
    )


def test_force_terminate_permission_disabled_rejects_without_consuming_token(tmp_path):
    mgr = CatalogManager(catalog_file_path=str(tmp_path / "catalog.json"))
    store = ForceCloseGrantStore(token_factory=lambda: "token-1")
    grant = store.issue("app-1", 3001, r"C:\Apps\Player\player.exe")

    # 1. allow_force_close_apps 为 False
    res = mgr.force_terminate_authorized_app(grant.token, store, allow_force_close_apps=False, allow_run_apps=True)
    assert res["是否成功"] is False
    assert res["结果分类"] == "FEATURE_DISABLED"
    assert store.peek(grant.token) is not None  # 令牌未被消费

    # 2. allow_run_apps 为 False
    res2 = mgr.force_terminate_authorized_app(grant.token, store, allow_force_close_apps=True, allow_run_apps=False)
    assert res2["是否成功"] is False
    assert res2["结果分类"] == "FEATURE_DISABLED"
    assert store.peek(grant.token) is not None  # 令牌仍未被消费


def test_force_terminate_invalid_or_expired_token(tmp_path):
    mgr = CatalogManager(catalog_file_path=str(tmp_path / "catalog.json"))
    store = ForceCloseGrantStore()
    res = mgr.force_terminate_authorized_app("nonexistent-token", store, allow_force_close_apps=True, allow_run_apps=True)
    assert res["是否成功"] is False
    assert res["结果分类"] == "INVALID_TOKEN"


def test_force_terminate_authorized_app_success(tmp_path):
    mgr = CatalogManager(catalog_file_path=str(tmp_path / "catalog.json"))
    app = make_manager_app()
    mgr.apps[app.app_id] = app
    mgr.save_catalog()
    mgr.window_controller = MagicMock()
    mgr.window_controller.force_terminate_app_process.return_value = (True, "SUCCESS")
    mgr._validate_launchable = MagicMock(return_value=(True, ""))

    store = ForceCloseGrantStore(token_factory=lambda: "token-abc")
    grant = store.issue(app.app_id, 3001, app.exe_path)

    res = mgr.force_terminate_authorized_app(grant.token, store, allow_force_close_apps=True, allow_run_apps=True)
    assert res["是否成功"] is True
    assert res["结果分类"] == "SUCCESS"
    assert res["被终止PID数"] == 1
    # 令牌已原子消费
    assert store.peek(grant.token) is None
    assert res["结果分类"] == "SUCCESS"
    assert res["被终止PID数"] == 1
    # 令牌已原子消费
    assert store.peek(grant.token) is None

