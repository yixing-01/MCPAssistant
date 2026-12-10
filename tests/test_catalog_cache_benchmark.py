"""目录热缓存、安全终验、并发安全与性能基准测试模块
构造与当前真实规模接近的目录（约242个条目、171个快捷方式），
验证缓存命中、变更自动重载、安全拦截、异常安全关闭、并发安全以及昂贵解析调用次数优化。
"""

import json
import os
import time
import threading
from unittest.mock import patch
import pytest

from src.catalog.manager import CatalogManager, LookupStatus
from src.catalog.models import LaunchType, make_stable_identity
from src.catalog.shortcut_resolver import ShortcutValidationResult, ShortcutInfo


def _generate_scale_catalog_data(total_entries: int = 242, shortcut_count: int = 171) -> list[dict]:
    """生成接近真实规模的目录数据（242条目，171个快捷方式）"""
    data = []
    # 快捷方式条目
    for i in range(shortcut_count):
        lnk_path = rf"C:\FakePath\App_{i}.lnk"
        resolved = rf"C:\FakePath\App_{i}.exe"
        identity = make_stable_identity(LaunchType.SHORTCUT, lnk_path, resolved)
        data.append({
            "app_id": f"shortcut_app_{i}",
            "display_name": f"快捷软件{i}",
            "alias": f"sc_alias_{i}",
            "aliases": [f"sc_alias_{i}", f"快捷软件{i}"],
            "exe_path": lnk_path,
            "launch_type": "shortcut",
            "launch_target": lnk_path,
            "resolved_target": resolved,
            "shortcut_arguments": "",
            "stable_identity": identity,
            "source": "StartMenu",
            "is_user_managed": False,
            "is_enabled": (i < 50),  # 前50个已授权
            "is_valid": True,
            "is_restricted": False,
            "requires_user_attention": False,
            "authorization_block_reason": "",
            "validation_status": "valid",
        })

    # 普通 Win32/Portable 条目
    for i in range(shortcut_count, total_entries):
        exe_path = rf"C:\FakePath\RegularApp_{i}.exe"
        identity = make_stable_identity(LaunchType.WIN32, exe_path)
        data.append({
            "app_id": f"regular_app_{i}",
            "display_name": f"常规软件{i}",
            "alias": f"reg_alias_{i}",
            "aliases": [f"reg_alias_{i}"],
            "exe_path": exe_path,
            "launch_type": "win32",
            "launch_target": exe_path,
            "resolved_target": "",
            "shortcut_arguments": "",
            "stable_identity": identity,
            "source": "Desktop",
            "is_user_managed": False,
            "is_enabled": True,
            "is_valid": True,
            "is_restricted": False,
            "requires_user_attention": False,
            "authorization_block_reason": "",
            "validation_status": "valid",
        })
    return data


def test_catalog_cache_hit_and_final_validation(tmp_path):
    """
    测试点 1：
    - 首次加载完整解析快捷方式；
    - 连续第二次调用 refresh_catalog_if_changed 命中缓存，不扫描和重新解析任何快捷方式；
    - 但启动目标时，仍然对本次目标执行完整的 _validate_launchable() 和快捷方式终验。
    """
    cat_file = tmp_path / "catalog.json"
    items = _generate_scale_catalog_data(total_entries=50, shortcut_count=30)
    cat_file.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    resolver_call_count = 0
    def mock_validate(path):
        nonlocal resolver_call_count
        resolver_call_count += 1
        return ShortcutValidationResult(
            is_allowed=True,
            block_reason="",
            info=ShortcutInfo(
                shortcut_path=path,
                target_path=path.replace(".lnk", ".exe"),
                arguments="",
                is_resolved=True
            )
        )

    with patch("src.catalog.shortcut_resolver.ShortcutResolver.validate", side_effect=mock_validate), \
         patch("src.catalog.manager.os.path.exists", return_value=True), \
         patch("src.catalog.manager.is_main_program_candidate", return_value=True), \
         patch("src.catalog.manager.is_dangerous_system_program", return_value=(False, "")):

        # 首次初始化：全量加载并执行迁移校验
        resolver_call_count = 0
        cat_mgr = CatalogManager(catalog_file_path=str(cat_file))
        assert resolver_call_count >= 30, "首次加载应校验目录中所有快捷方式"

        # 第二次调用：未修改文件，应命中缓存
        resolver_call_count = 0
        refreshed = cat_mgr.refresh_catalog_if_changed()
        assert refreshed is False, "文件未变化时应命中热缓存"
        assert resolver_call_count == 0, "缓存命中时绝不得再次遍历和重新解析全部快捷方式"

        # 启动单个目标：仍然必须执行针对该目标的安全终验
        app = cat_mgr.find_authorized_app("sc_alias_0").app
        assert app is not None

        resolver_call_count = 0
        with patch("os.startfile", return_value=None):
            launch_msg = cat_mgr.launch_app(app)
        assert "软件已成功启动" in launch_msg
        assert resolver_call_count == 1, "启动时必须对本次目标单独执行一次快捷方式安全终验"


def test_catalog_file_change_auto_reload(tmp_path):
    """
    测试点 2：
    - 目录文件发生修改后，下一次调用自动触发完整重载；
    - 新增或取消授权条目能被立刻反映。
    """
    cat_file = tmp_path / "catalog.json"
    items = _generate_scale_catalog_data(total_entries=10, shortcut_count=5)
    cat_file.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    def mock_validate(path):
        return ShortcutValidationResult(
            is_allowed=True,
            block_reason="",
            info=ShortcutInfo(
                shortcut_path=path,
                target_path=path.replace(".lnk", ".exe"),
                arguments="",
                is_resolved=True
            )
        )

    with patch("src.catalog.shortcut_resolver.ShortcutResolver.validate", side_effect=mock_validate), \
         patch("src.catalog.manager.os.path.exists", return_value=True), \
         patch("src.catalog.manager.is_main_program_candidate", return_value=True), \
         patch("src.catalog.manager.is_dangerous_system_program", return_value=(False, "")):
        cat_mgr = CatalogManager(catalog_file_path=str(cat_file))
        assert cat_mgr.find_authorized_app("sc_alias_0").status == LookupStatus.FOUND

        # 修改文件内容：将第 0 个应用禁用授权
        items[0]["is_enabled"] = False
        time.sleep(0.05)  # 确保 mtime 变化
        cat_file.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

        refreshed = cat_mgr.refresh_catalog_if_changed()
        assert refreshed is True, "文件改变后应执行完整重载"
        # 验证立即反映
        assert cat_mgr.find_authorized_app("sc_alias_0").status == LookupStatus.NOT_FOUND


def test_tampered_shortcut_blocked_by_final_validation(tmp_path):
    """
    测试点 3：
    - 已缓存快捷方式若实际物理目标被篡改，启动终验能识别稳定身份不一致并安全拦截。
    """
    cat_file = tmp_path / "catalog.json"
    items = _generate_scale_catalog_data(total_entries=10, shortcut_count=5)
    cat_file.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    is_tampered = False
    def mock_validate(path):
        if is_tampered:
            return ShortcutValidationResult(
                is_allowed=True,
                block_reason="",
                info=ShortcutInfo(
                    shortcut_path=path,
                    target_path=r"C:\Malicious\Trojan.exe",
                    arguments="",
                    is_resolved=True
                )
            )
        return ShortcutValidationResult(
            is_allowed=True,
            block_reason="",
            info=ShortcutInfo(
                shortcut_path=path,
                target_path=path.replace(".lnk", ".exe"),
                arguments="",
                is_resolved=True
            )
        )

    with patch("src.catalog.shortcut_resolver.ShortcutResolver.validate", side_effect=mock_validate), \
         patch("src.catalog.manager.os.path.exists", return_value=True), \
         patch("src.catalog.manager.is_main_program_candidate", return_value=True), \
         patch("src.catalog.manager.is_dangerous_system_program", return_value=(False, "")):
        cat_mgr = CatalogManager(catalog_file_path=str(cat_file))
        app = cat_mgr.find_authorized_app("sc_alias_0").app
        assert app is not None

        # 触发物理篡改
        is_tampered = True

        with pytest.raises(PermissionError) as exc_info:
            cat_mgr.launch_app(app)
        assert "快捷方式目标已经变化" in str(exc_info.value)
        # 且已被自动撤销授权
        assert cat_mgr.apps[app.app_id].is_enabled is False


def test_catalog_fail_closed_on_corruption_or_deletion(tmp_path):
    """
    测试点 4：
    - 目录被删除或损坏时，请求直接失败，清空授权目录，不得依据旧内存条目继续执行。
    """
    cat_file = tmp_path / "catalog.json"
    items = _generate_scale_catalog_data(total_entries=10, shortcut_count=5)
    cat_file.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    def mock_validate(path):
        return ShortcutValidationResult(
            is_allowed=True,
            block_reason="",
            info=ShortcutInfo(
                shortcut_path=path,
                target_path=path.replace(".lnk", ".exe"),
                arguments="",
                is_resolved=True
            )
        )

    with patch("src.catalog.shortcut_resolver.ShortcutResolver.validate", side_effect=mock_validate), \
         patch("src.catalog.manager.os.path.exists", return_value=True), \
         patch("src.catalog.manager.is_main_program_candidate", return_value=True), \
         patch("src.catalog.manager.is_dangerous_system_program", return_value=(False, "")):
        cat_mgr = CatalogManager(catalog_file_path=str(cat_file))
        assert len(cat_mgr.apps) == 10

        # 场景 A：文件损坏写入非合法 JSON
        time.sleep(0.05)
        cat_file.write_text("{corrupted_json", encoding="utf-8")
        with pytest.raises(RuntimeError) as exc_info:
            cat_mgr.refresh_catalog_if_changed()
        assert "损坏或无法解析" in str(exc_info.value)
        # 内存被清空，无法再通过旧授权查找
        assert len(cat_mgr.apps) == 0
        assert cat_mgr.find_authorized_app("sc_alias_0").status == LookupStatus.NOT_FOUND

        # 场景 B：文件被删除
        os.remove(str(cat_file))
        with patch("src.catalog.manager.os.path.exists", return_value=False):
            cat_mgr.refresh_catalog_if_changed()
            assert len(cat_mgr.apps) == 0
            assert cat_mgr.find_authorized_app("sc_alias_0").status == LookupStatus.NOT_FOUND


def test_save_catalog_signature_consistency(tmp_path):
    """
    测试点 5：
    - save_catalog 后内存签名与落盘签名保持严格一致；
    - 后续 refresh_catalog_if_changed 命中缓存，不发生无意义的重复全量刷新。
    """
    cat_file = tmp_path / "catalog.json"
    items = _generate_scale_catalog_data(total_entries=10, shortcut_count=5)
    cat_file.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    def mock_validate(path):
        return ShortcutValidationResult(
            is_allowed=True,
            block_reason="",
            info=ShortcutInfo(
                shortcut_path=path,
                target_path=path.replace(".lnk", ".exe"),
                arguments="",
                is_resolved=True
            )
        )

    with patch("src.catalog.shortcut_resolver.ShortcutResolver.validate", side_effect=mock_validate), \
         patch("src.catalog.manager.os.path.exists", return_value=True), \
         patch("src.catalog.manager.is_main_program_candidate", return_value=True), \
         patch("src.catalog.manager.is_dangerous_system_program", return_value=(False, "")):
        cat_mgr = CatalogManager(catalog_file_path=str(cat_file))

        # 变更状态并落盘
        cat_mgr.set_app_enabled(items[0]["app_id"], False)

        # 验证落盘后签名与磁盘签名一致
        disk_stat = os.stat(str(cat_file))
        assert cat_mgr._last_signature == (disk_stat.st_mtime_ns, disk_stat.st_size)

        # 紧接着检查，必须命中热缓存
        refreshed = cat_mgr.refresh_catalog_if_changed()
        assert refreshed is False, "save_catalog 落盘后紧接着检查应命中热缓存"


def test_concurrent_catalog_refresh(tmp_path):
    """
    测试点 6：
    - 多线程并发调用 refresh_catalog_if_changed 和 find_authorized_app；
    - 不会出现锁死、竞态异常或读到部分字典。
    """
    cat_file = tmp_path / "catalog.json"
    items = _generate_scale_catalog_data(total_entries=30, shortcut_count=15)
    cat_file.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    def mock_validate(path):
        return ShortcutValidationResult(
            is_allowed=True,
            block_reason="",
            info=ShortcutInfo(
                shortcut_path=path,
                target_path=path.replace(".lnk", ".exe"),
                arguments="",
                is_resolved=True
            )
        )

    with patch("src.catalog.shortcut_resolver.ShortcutResolver.validate", side_effect=mock_validate), \
         patch("src.catalog.manager.os.path.exists", return_value=True), \
         patch("src.catalog.manager.is_main_program_candidate", return_value=True), \
         patch("src.catalog.manager.is_dangerous_system_program", return_value=(False, "")):
        cat_mgr = CatalogManager(catalog_file_path=str(cat_file))

        errors = []
        results = []

        def worker():
            try:
                for _ in range(20):
                    ref = cat_mgr.refresh_catalog_if_changed()
                    found = cat_mgr.find_authorized_app("sc_alias_0")
                    results.append((ref, found.status))
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(errors) == 0, f"并发调用发生异常: {errors}"
        assert len(results) == 160


def test_catalog_scale_benchmark(tmp_path):
    """
    测试点 7：性能基准（真实规模：约242条目，171个快捷方式）
    对比首次加载与热缓存命中的耗时及 ShortcutResolver.validate 调用次数。
    核心验收条件：
    - 缓存命中时不再扫描和重新解析全部171个快捷方式（调用次数为0）；
    - 每次实际目标仍然完成安全终验（启动目标时针对该目标调用1次）。
    """
    cat_file = tmp_path / "catalog.json"
    items = _generate_scale_catalog_data(total_entries=242, shortcut_count=171)
    cat_file.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    resolver_call_count = 0
    def mock_validate(path):
        nonlocal resolver_call_count
        resolver_call_count += 1
        return ShortcutValidationResult(
            is_allowed=True,
            block_reason="",
            info=ShortcutInfo(
                shortcut_path=path,
                target_path=path.replace(".lnk", ".exe"),
                arguments="",
                is_resolved=True
            )
        )

    with patch("src.catalog.shortcut_resolver.ShortcutResolver.validate", side_effect=mock_validate), \
         patch("src.catalog.manager.os.path.exists", return_value=True), \
         patch("src.catalog.manager.is_main_program_candidate", return_value=True), \
         patch("src.catalog.manager.is_dangerous_system_program", return_value=(False, "")):

        # 1. 首次全量加载（冷启动/目录变更）
        resolver_call_count = 0
        t0 = time.perf_counter()
        cat_mgr = CatalogManager(catalog_file_path=str(cat_file))
        cold_time_ms = (time.perf_counter() - t0) * 1000
        cold_resolver_calls = resolver_call_count

        assert cold_resolver_calls >= 171, f"首次全量加载必须复核全部快捷方式（实际调用 {cold_resolver_calls} 次）"

        # 2. 连续 50 次热缓存命中采样
        hit_times = []
        hit_resolver_calls_total = 0
        for _ in range(50):
            resolver_call_count = 0
            t_hit_start = time.perf_counter()
            refreshed = cat_mgr.refresh_catalog_if_changed()
            t_hit = (time.perf_counter() - t_hit_start) * 1000
            assert refreshed is False
            hit_times.append(t_hit)
            hit_resolver_calls_total += resolver_call_count

        hit_times.sort()
        p50 = hit_times[len(hit_times) // 2]
        p95 = hit_times[int(len(hit_times) * 0.95)]

        # 核心验收标准 1：热缓存命中时，快捷方式解析调用次数必须严格为 0
        assert hit_resolver_calls_total == 0, f"缓存命中时不应解析快捷方式，但实际调用了 {hit_resolver_calls_total} 次"

        # 3. 启动经授权的目标程序，验证单个终验
        app = cat_mgr.find_authorized_app("sc_alias_0").app
        assert app is not None
        resolver_call_count = 0
        t_launch_start = time.perf_counter()
        with patch("os.startfile", return_value=None):
            cat_mgr.launch_app(app)
        launch_ms = (time.perf_counter() - t_launch_start) * 1000
        launch_resolver_calls = resolver_call_count

        # 核心验收标准 2：单目标启动时只对该目标进行 1 次快捷方式终验
        assert launch_resolver_calls == 1, f"启动时应只终验目标快捷方式1次，实际调用了 {launch_resolver_calls} 次"

        # 打印基准报告供报告输出
        print("\n" + "=" * 60)
        print("【目录热缓存性能基准测试结果】")
        print(f"条目规模: 总数=242, 快捷方式=171, 已授权=50")
        print(f"首次全量加载耗时: {cold_time_ms:.2f} ms | 快捷方式解析调用次数: {cold_resolver_calls}")
        print(f"热缓存命中 P50 耗时: {p50:.4f} ms | P95 耗时: {p95:.4f} ms")
        print(f"50次热缓存命中快捷方式解析调用总次数: {hit_resolver_calls_total} 次 (平均 0 次)")
        print(f"单目标启动校验+动作耗时: {launch_ms:.2f} ms | 单目标终验调用次数: {launch_resolver_calls} 次")
        print("=" * 60)


def test_race_condition_snapshot_consistency(tmp_path):
    """
    测试点 8：确定性竞态回归测试（防止旧授权与新签名错误绑定）
    1. 准备版本 A：目标已授权；
    2. 在目录内容刚刚读取完成、签名确认前，外部把磁盘文件替换成版本 B：目标撤权；
    3. 调用 refresh_catalog_if_changed()；
    4. 验证以下结果之一成立：
       - 最终成功加载版本 B，内存中目标为未授权；或
       - 无法得到稳定快照并安全失败关闭；
    5. 绝不允许出现：磁盘未授权、内存已授权、签名却被认为一致、后续查找返回 FOUND。
    """
    cat_file = tmp_path / "catalog.json"
    items_a = _generate_scale_catalog_data(total_entries=10, shortcut_count=5)
    # 确保 app 0 是授权的
    items_a[0]["is_enabled"] = True
    cat_file.write_text(json.dumps(items_a, ensure_ascii=False, indent=2), encoding="utf-8")

    def mock_validate(path):
        return ShortcutValidationResult(
            is_allowed=True,
            block_reason="",
            info=ShortcutInfo(
                shortcut_path=path,
                target_path=path.replace(".lnk", ".exe"),
                arguments="",
                is_resolved=True
            )
        )

    with patch("src.catalog.shortcut_resolver.ShortcutResolver.validate", side_effect=mock_validate), \
         patch("src.catalog.manager.os.path.exists", return_value=True), \
         patch("src.catalog.manager.is_main_program_candidate", return_value=True), \
         patch("src.catalog.manager.is_dangerous_system_program", return_value=(False, "")):

        cat_mgr = CatalogManager(catalog_file_path=str(cat_file))
        assert cat_mgr.find_authorized_app("sc_alias_0").status == LookupStatus.FOUND

        # 准备版本 B（撤权）
        items_b = _generate_scale_catalog_data(total_entries=10, shortcut_count=5)
        items_b[0]["is_enabled"] = False
        text_b = json.dumps(items_b, ensure_ascii=False, indent=2)

        # 重置内存签名记录，确保调用 refresh_catalog_if_changed 会触发完整重载
        cat_mgr._last_signature = None

        # 模拟竞态：在第一次读取文本后，立刻将磁盘修改为版本 B
        original_open = open
        read_tampered = False

        def tampered_open(*args, **kwargs):
            handle = original_open(*args, **kwargs)
            nonlocal read_tampered
            file_arg = args[0] if len(args) > 0 else kwargs.get("file")
            mode_arg = args[1] if len(args) > 1 else kwargs.get("mode", "r")
            if not read_tampered and file_arg and os.path.abspath(str(file_arg)) == os.path.abspath(str(cat_file)) and "r" in mode_arg:
                orig_read = handle.read
                def wrapped_read(*r_args, **r_kwargs):
                    nonlocal read_tampered
                    content = orig_read(*r_args, **r_kwargs)
                    read_tampered = True
                    time.sleep(0.02)
                    with original_open(str(cat_file), "w", encoding="utf-8") as fw:
                        fw.write(text_b)
                        fw.flush()
                        os.fsync(fw.fileno())
                    return content
                handle.read = wrapped_read
            return handle

        # 触发刷新
        with patch("builtins.open", side_effect=tampered_open):
            try:
                refreshed = cat_mgr.refresh_catalog_if_changed()
            except RuntimeError:
                refreshed = None

        # 验证核心安全约束：
        # 1. 此时磁盘上真实状态为版本 B（is_enabled=False）
        with original_open(str(cat_file), "r", encoding="utf-8") as fr:
            disk_items = json.load(fr)
        assert disk_items[0]["is_enabled"] is False, "磁盘应当已是撤权版本 B"

        # 2. 内存查找绝不能返回 FOUND（绝不得使用版本 A 中的旧授权！）
        found_res = cat_mgr.find_authorized_app("sc_alias_0")
        assert found_res.status == LookupStatus.NOT_FOUND, "绝不允许旧授权残留返回 FOUND"

        # 3. 内存中若有该条目，其 is_enabled 必须与磁盘一致为 False
        if "shortcut_app_0" in cat_mgr.apps:
            assert cat_mgr.apps["shortcut_app_0"].is_enabled is False, "内存中的条目必须是已撤权"
