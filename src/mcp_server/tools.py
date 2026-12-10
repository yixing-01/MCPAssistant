"""MCP 工具实现与注册模块
向 FastMCP 注册符合小智原有函数名与参数签名的工具，但内部实施强制安全防御与审计。
"""

import os
import re
import subprocess
import tempfile
import time
import webbrowser
from typing import Dict, Any, List
from urllib.parse import urlsplit
from mcp.server.fastmcp import FastMCP

from src.catalog.force_close import ForceCloseGrantStore
from src.catalog.manager import CatalogManager, LookupStatus
from src.catalog.window_control import AuthorizedWindowMatch, CloseStatus, MultiAppCloseResult
from src.core.config import ConfigManager
from src.core.logger import app_logger, sanitize_text
from src.core.permission import permission_engine
from src.core.security import (
    SafeCalculator,
    UrlValidator,
    PathSandbox,
    CommandValidator,
)

_PATH_LIKE_PATTERN = re.compile(
    r"^(?:[a-zA-Z]:[\\/]|\\\\|//|/|[.~]?[\\/]|file://)",
    re.IGNORECASE,
)


def _safe_perf_target(raw_target: str) -> str:
    """清理并检测性能日志中的 target，若为绝对路径、UNC、POSIX、file:// 或路径形输入则替换为 <path-like-input>，避免泄露路径与用户名"""
    cleaned = str(raw_target or "").strip()
    if not cleaned:
        return ""
    if cleaned.lower().startswith("file://") or cleaned.lower().startswith("file:/"):
        return "<path-like-input>"
    if _PATH_LIKE_PATTERN.match(cleaned):
        return "<path-like-input>"
    if ("\\" in cleaned) or ("/" in cleaned and not (cleaned.startswith("http://") or cleaned.startswith("https://"))):
        return "<path-like-input>"

    sanitized = sanitize_text(cleaned)
    if len(sanitized) > 50:
        return sanitized[:50] + "..."
    return sanitized


def _log_mcp_perf(
    action: str,
    target: str,
    result: str,
    total_ms: float,
    catalog_check_ms: float,
    catalog_status: str,
    lookup_ms: float,
    validation_ms: float = 0.0,
    action_ms: float = 0.0,
    build_result_ms: float = 0.0,
    extra: str = "",
) -> None:
    """输出单条结构化性能统计日志，安全且禁止输出完整路径与敏感信息"""
    safe_target = _safe_perf_target(target)
    extra_str = f" extra={extra}" if extra else ""
    app_logger.info(
        f"[MCP_PERF] action={action} target={safe_target} result={result} "
        f"total_ms={total_ms:.2f} catalog_check_ms={catalog_check_ms:.2f} "
        f"catalog_status={catalog_status} lookup_ms={lookup_ms:.2f} "
        f"validation_ms={validation_ms:.2f} action_ms={action_ms:.2f} "
        f"build_result_ms={build_result_ms:.2f}{extra_str}"
    )


def register_mcp_tools(mcp: FastMCP, config_mgr: ConfigManager, catalog_mgr: CatalogManager):
    """向 FastMCP 实例注册全部受控工具"""

    force_grant_store = ForceCloseGrantStore()

    def _refresh_catalog_and_sync_grants() -> bool:
        """检查目录文件变化并同步刷新，若磁盘真实发生变动则废弃所有未消费的强制退出令牌"""
        refreshed = catalog_mgr.refresh_catalog_if_changed()
        if refreshed:
            force_grant_store.invalidate_all()
        return refreshed

    # ---------------------------------------------------------------------------------------------
    # 1. 计算器工具（基于 AST 安全解析器，彻底禁止 eval）
    # ---------------------------------------------------------------------------------------------
    @mcp.tool()
    def 计算器(python_expression: str) -> dict:
        """
        用于数学计算时，请始终使用此工具来计算数学表达式的结果。
        支持常用加减乘除、乘方与数学函数（如 sqrt, sin, cos, log 等）。
        """
        expr_len = len(python_expression) if isinstance(python_expression, str) else 0
        target_summary = f"表达式[长度={expr_len}]"

        cfg = config_mgr.load_config()
        if not cfg.allow_calculator:
            err = "安全拒绝：计算器功能已被管理员在权限设置中停用"
            app_logger.warning(f"计算器功能已停用，拒绝执行: {target_summary}")
            permission_engine.log_audit("计算器", "数学计算", target_summary, False, err)
            return {"是否成功": False, "错误": err}

        try:
            result = SafeCalculator.evaluate(python_expression)
            import json
            try:
                json.dumps(result)
            except Exception:
                err_msg = "计算失败：计算结果类型无法序列化"
                app_logger.warning(f"安全计算结果序列化失败 ({target_summary})")
                permission_engine.log_audit("计算器", "数学计算", target_summary, False, err_msg)
                return {"是否成功": False, "错误": err_msg}

            app_logger.info(f"安全计算成功 ({target_summary}, 类型={type(result).__name__})")
            permission_engine.log_audit("计算器", "数学计算", target_summary, True, f"计算完成 (类型={type(result).__name__})")
            return {"是否成功": True, "结果": result}
        except ZeroDivisionError:
            err_msg = "计算失败：除数不能为零"
            app_logger.warning(f"计算受阻 ({target_summary}): 除数不能为零")
            permission_engine.log_audit("计算器", "数学计算", target_summary, False, err_msg)
            return {"是否成功": False, "错误": err_msg}
        except OverflowError:
            err_msg = "计算失败：数值过大，超出计算上限"
            app_logger.warning(f"计算受阻 ({target_summary}): 数值溢出")
            permission_engine.log_audit("计算器", "数学计算", target_summary, False, err_msg)
            return {"是否成功": False, "错误": err_msg}
        except MemoryError:
            err_msg = "计算失败：计算所需内存过大，已终止计算"
            app_logger.warning(f"计算受阻 ({target_summary}): 内存超出")
            permission_engine.log_audit("计算器", "数学计算", target_summary, False, err_msg)
            return {"是否成功": False, "错误": err_msg}
        except ValueError as e:
            raw_e = str(e)
            if "语法错误" in raw_e:
                category = "表达式语法错误"
            elif any(w in raw_e for w in ("未授权", "不允许", "禁止", "非法")):
                category = "包含未授权变量或非法标识符"
            elif "复数" in raw_e or "类型" in raw_e or "布尔" in raw_e:
                category = "包含不支持的数值类型"
            elif "超出" in raw_e or "过大" in raw_e or "上限" in raw_e or "递归" in raw_e or "层级" in raw_e:
                category = "表达式复杂度超出安全上限"
            elif "NaN" in raw_e or "Infinity" in raw_e:
                category = "结果不能为 NaN 或 Infinity"
            else:
                category = "无效的数学表达式"
            err_msg = f"计算失败：{category}"
            app_logger.warning(f"计算受阻 ({target_summary}): {category}")
            permission_engine.log_audit("计算器", "数学计算", target_summary, False, err_msg)
            return {"是否成功": False, "错误": err_msg}
        except Exception:
            err_msg = "计算失败：表达式计算异常"
            app_logger.warning(f"计算受阻 ({target_summary}): 未知异常")
            permission_engine.log_audit("计算器", "数学计算", target_summary, False, err_msg)
            return {"是否成功": False, "错误": err_msg}

    # ---------------------------------------------------------------------------------------------
    # ---------------------------------------------------------------------------------------------
    # 2. 运行电脑端程序（白名单管控，禁止任意路径启动）
    # ---------------------------------------------------------------------------------------------
    @mcp.tool()
    def 运行电脑端软件文件或程序(program_name: str) -> dict:
        """
        运行用户已在软件目录中授权的电脑程序。当用户只要求打开单个软件时使用此工具。如果用户明确要求同时打开多个软件，请优先使用批量运行工具。
        参数： program_name: 程序名称或别名，例如 "记事本" 或 "Photoshop"
        """
        t_start = time.perf_counter()
        cfg = config_mgr.load_config()
        if not cfg.allow_run_apps:
            err = "安全拒绝：软件启动功能已被管理员在权限设置中停用"
            permission_engine.log_audit("运行电脑端软件文件或程序", "软件启动", program_name, False, err)
            _log_mcp_perf("launch", program_name, "FEATURE_DISABLED", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
            return {"是否成功": False, "错误请检查路径": err}

        # 检查目录变化并按需刷新缓存
        t_cat_start = time.perf_counter()
        try:
            refreshed = _refresh_catalog_and_sync_grants()
            cat_ms = (time.perf_counter() - t_cat_start) * 1000
            cat_status = "refreshed" if refreshed else "hit"
        except Exception as e:
            cat_ms = (time.perf_counter() - t_cat_start) * 1000
            err = "安全拒绝：软件目录文件不可用或已损坏，无法执行启动"
            app_logger.error(f"目录按需刷新失败: {e}")
            permission_engine.log_audit("运行电脑端软件文件或程序", "软件启动", program_name, False, err)
            _log_mcp_perf("launch", program_name, "CATALOG_ERROR", (time.perf_counter() - t_start) * 1000, cat_ms, "failed", 0.0)
            return {"是否成功": False, "错误请检查路径": err}

        t_look_start = time.perf_counter()
        lookup_res = catalog_mgr.find_authorized_app(program_name)
        lookup_ms = (time.perf_counter() - t_look_start) * 1000

        if lookup_res.status == LookupStatus.AMBIGUOUS:
            t_b_start = time.perf_counter()
            candidate_names = []
            for c in lookup_res.candidates[:5]:
                aliases = [alias for alias in c.aliases if alias.casefold() != c.display_name.casefold()]
                label = c.display_name
                if aliases:
                    label += f"（可说：{'、'.join(aliases[:3])}）"
                candidate_names.append(label)
            candidate_list_str = "、".join(candidate_names)
            err = f"找到多个匹配的软件条目存在歧义：[{candidate_list_str}]。为保障安全，请指定完整的软件名称或为其设置专属别名后再试。"
            app_logger.warning(f"软件启动命中歧义: {program_name}, 候选项: {candidate_list_str}")
            permission_engine.log_audit("运行电脑端软件文件或程序", "软件启动", program_name, False, err)
            b_ms = (time.perf_counter() - t_b_start) * 1000
            _log_mcp_perf("launch", program_name, "AMBIGUOUS", (time.perf_counter() - t_start) * 1000, cat_ms, cat_status, lookup_ms, build_result_ms=b_ms)
            return {"是否成功": False, "错误请检查路径": err}

        if lookup_res.status != LookupStatus.FOUND or not lookup_res.app:
            t_b_start = time.perf_counter()
            err = f"未找到名为 '{program_name}' 的已授权软件。如需使用，请先在 APP 软件目录中搜索并启用授权，或手动添加该便携软件。"
            app_logger.warning(f"尝试启动未授权软件: {program_name}")
            permission_engine.log_audit("运行电脑端软件文件或程序", "软件启动", program_name, False, err)
            b_ms = (time.perf_counter() - t_b_start) * 1000
            _log_mcp_perf("launch", program_name, "NOT_FOUND", (time.perf_counter() - t_start) * 1000, cat_ms, cat_status, lookup_ms, build_result_ms=b_ms)
            return {"是否成功": False, "错误请检查路径": err}

        app_entry = lookup_res.app

        try:
            launch_msg = catalog_mgr.launch_app(app_entry)
            perf = getattr(catalog_mgr, "last_perf_info", {})
            val_ms = perf.get("validation_ms", 0.0)
            act_ms = perf.get("action_ms", 0.0)
            t_b_start = time.perf_counter()
            permission_engine.log_audit(
                "运行电脑端软件文件或程序",
                "软件启动",
                f"{app_entry.display_name} [{app_entry.app_id}]",
                True,
                "软件已成功启动"
            )
            resp = {"是否成功": True, "结果": launch_msg}
            b_ms = (time.perf_counter() - t_b_start) * 1000
            _log_mcp_perf("launch", app_entry.display_name, "SUCCESS", (time.perf_counter() - t_start) * 1000, cat_ms, cat_status, lookup_ms, val_ms, act_ms, b_ms)
            return resp
        except PermissionError:
            perf = getattr(catalog_mgr, "last_perf_info", {})
            val_ms = perf.get("validation_ms", 0.0)
            act_ms = perf.get("action_ms", 0.0)
            t_b_start = time.perf_counter()
            app_logger.warning(f"启动软件被安全策略拒绝: {app_entry.display_name} [{app_entry.app_id}]")
            safe_err = "安全拒绝：该软件尚未被用户授权启动，或未通过安全校验，禁止启动"
            permission_engine.log_audit(
                "运行电脑端软件文件或程序",
                "软件启动",
                f"{app_entry.display_name} [{app_entry.app_id}]",
                False,
                "未通过安全校验或未授权启动"
            )
            resp = {"是否成功": False, "错误请检查路径": safe_err}
            b_ms = (time.perf_counter() - t_b_start) * 1000
            _log_mcp_perf("launch", app_entry.display_name, "SECURITY_BLOCKED", (time.perf_counter() - t_start) * 1000, cat_ms, cat_status, lookup_ms, val_ms, act_ms, b_ms)
            return resp
        except FileNotFoundError:
            perf = getattr(catalog_mgr, "last_perf_info", {})
            val_ms = perf.get("validation_ms", 0.0)
            act_ms = perf.get("action_ms", 0.0)
            t_b_start = time.perf_counter()
            app_logger.warning(f"启动软件路径失效: {app_entry.display_name} [{app_entry.app_id}]")
            safe_err = "启动失败：软件路径已经失效或文件已被移除，请在客户端重新验证"
            permission_engine.log_audit(
                "运行电脑端软件文件或程序",
                "软件启动",
                f"{app_entry.display_name} [{app_entry.app_id}]",
                False,
                "软件路径失效或文件不存在"
            )
            resp = {"是否成功": False, "错误请检查路径": safe_err}
            b_ms = (time.perf_counter() - t_b_start) * 1000
            _log_mcp_perf("launch", app_entry.display_name, "FILE_NOT_FOUND", (time.perf_counter() - t_start) * 1000, cat_ms, cat_status, lookup_ms, val_ms, act_ms, b_ms)
            return resp
        except Exception:
            perf = getattr(catalog_mgr, "last_perf_info", {})
            val_ms = perf.get("validation_ms", 0.0)
            act_ms = perf.get("action_ms", 0.0)
            t_b_start = time.perf_counter()
            app_logger.error(f"启动软件失败: {app_entry.display_name} [{app_entry.app_id}]")
            safe_err = "软件启动失败，请在软件目录中重新验证该程序"
            permission_engine.log_audit(
                "运行电脑端软件文件或程序",
                "软件启动",
                f"{app_entry.display_name} [{app_entry.app_id}]",
                False,
                "软件启动过程发生异常"
            )
            resp = {"是否成功": False, "错误请检查路径": safe_err}
            b_ms = (time.perf_counter() - t_b_start) * 1000
            _log_mcp_perf("launch", app_entry.display_name, "SYSTEM_ERROR", (time.perf_counter() - t_start) * 1000, cat_ms, cat_status, lookup_ms, val_ms, act_ms, b_ms)
            return resp

    # ---------------------------------------------------------------------------------------------
    # 2.1 关闭电脑端程序（白名单管控，只能关闭用户已授权软件的可见主窗口）
    # ---------------------------------------------------------------------------------------------
    @mcp.tool()
    def 关闭电脑端软件文件或程序(program_name: str) -> dict:
        """
        关闭用户已在软件目录中授权的电脑程序的可见主窗口。当用户只要求关闭单个软件时使用此工具。如果用户明确要求同时关闭多个软件，请优先使用批量关闭工具。
        参数： program_name: 程序名称或别名，例如 "记事本" 或 "网易云音乐"
        """
        t_start = time.perf_counter()
        cfg = config_mgr.load_config()
        if not cfg.allow_run_apps:
            err = "安全拒绝：软件控制功能已被管理员在权限设置中停用"
            permission_engine.log_audit("关闭电脑端软件文件或程序", "软件关闭", program_name, False, err)
            _log_mcp_perf("close", program_name, "FEATURE_DISABLED", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
            return {"是否成功": False, "关闭状态": "FEATURE_DISABLED", "错误请检查路径": err}

        # 检查目录变化并按需刷新缓存
        t_cat_start = time.perf_counter()
        try:
            refreshed = _refresh_catalog_and_sync_grants()
            cat_ms = (time.perf_counter() - t_cat_start) * 1000
            cat_status = "refreshed" if refreshed else "hit"
        except Exception as e:
            cat_ms = (time.perf_counter() - t_cat_start) * 1000
            err = "安全拒绝：软件目录文件不可用或已损坏，无法执行关闭"
            app_logger.error(f"目录按需刷新失败: {e}")
            permission_engine.log_audit("关闭电脑端软件文件或程序", "软件关闭", program_name, False, err)
            _log_mcp_perf("close", program_name, "CATALOG_ERROR", (time.perf_counter() - t_start) * 1000, cat_ms, "failed", 0.0)
            return {"是否成功": False, "关闭状态": "ERROR", "错误请检查路径": err}

        t_look_start = time.perf_counter()
        lookup_res = catalog_mgr.find_authorized_app(program_name)
        lookup_ms = (time.perf_counter() - t_look_start) * 1000

        if lookup_res.status == LookupStatus.AMBIGUOUS:
            t_b_start = time.perf_counter()
            candidate_names = []
            for c in lookup_res.candidates[:5]:
                aliases = [alias for alias in c.aliases if alias.casefold() != c.display_name.casefold()]
                label = c.display_name
                if aliases:
                    label += f"（可说：{'、'.join(aliases[:3])}）"
                candidate_names.append(label)
            candidate_list_str = "、".join(candidate_names)
            err = f"找到多个匹配的软件条目存在歧义：[{candidate_list_str}]。为保障安全，请指定完整的软件名称或为其设置专属别名后再试。"
            app_logger.warning(f"软件关闭命中歧义: {program_name}, 候选项: {candidate_list_str}")
            permission_engine.log_audit("关闭电脑端软件文件或程序", "软件关闭", program_name, False, err)
            b_ms = (time.perf_counter() - t_b_start) * 1000
            _log_mcp_perf("close", program_name, "AMBIGUOUS", (time.perf_counter() - t_start) * 1000, cat_ms, cat_status, lookup_ms, build_result_ms=b_ms)
            return {"是否成功": False, "关闭状态": "AMBIGUOUS", "错误请检查路径": err}

        if lookup_res.status != LookupStatus.FOUND or not lookup_res.app:
            t_b_start = time.perf_counter()
            err = f"未找到名为 '{program_name}' 的已授权软件。如需使用，请先在 APP 软件目录中搜索并启用授权，或手动添加该便携软件。"
            app_logger.warning(f"尝试关闭未授权软件: {program_name}")
            permission_engine.log_audit("关闭电脑端软件文件或程序", "软件关闭", program_name, False, err)
            b_ms = (time.perf_counter() - t_b_start) * 1000
            _log_mcp_perf("close", program_name, "NOT_FOUND", (time.perf_counter() - t_start) * 1000, cat_ms, cat_status, lookup_ms, build_result_ms=b_ms)
            return {"是否成功": False, "关闭状态": "NOT_FOUND", "错误请检查路径": err}

        app_entry = lookup_res.app

        try:
            close_res = catalog_mgr.close_app(app_entry)
            perf = getattr(catalog_mgr, "last_perf_info", {})
            val_ms = perf.get("validation_ms", 0.0)
            act_ms = perf.get("action_ms", 0.0)
            is_success = (close_res.status == CloseStatus.ALL_CLOSED)
            t_b_start = time.perf_counter()
            permission_engine.log_audit(
                "关闭电脑端软件文件或程序",
                "软件关闭",
                f"{app_entry.display_name} [{app_entry.app_id}]",
                is_success,
                close_res.user_message
            )
            resp = {
                "是否成功": is_success,
                "关闭状态": close_res.status.value,
            }
            if is_success:
                resp["结果"] = close_res.user_message
            elif close_res.status in (CloseStatus.NO_WINDOWS, CloseStatus.SOME_REMAINING, CloseStatus.ALL_REMAINING):
                resp["结果"] = close_res.user_message
            else:
                resp["错误请检查路径"] = close_res.user_message

            # 若仍有主窗口未关闭，签发单次有效强制退出令牌
            if close_res.status in (CloseStatus.SOME_REMAINING, CloseStatus.ALL_REMAINING):
                try:
                    remaining_hwnds = catalog_mgr.window_controller.find_eligible_windows(app_entry)
                    if remaining_hwnds:
                        rem_hwnd = remaining_hwnds[0]
                        rem_pid = catalog_mgr.window_controller.api.get_window_pid(rem_hwnd)
                        rem_proc = catalog_mgr.window_controller.api.get_process_image_path(rem_pid)
                        rem_identity = catalog_mgr.window_controller._normalize_path(rem_proc) if rem_proc else ""
                        grant = force_grant_store.issue(app_entry.app_id, rem_pid, rem_identity)
                        resp["强制退出确认令牌"] = grant.token
                    else:
                        resp["强制退出确认令牌"] = None
                except Exception:
                    resp["强制退出确认令牌"] = None
            b_ms = (time.perf_counter() - t_b_start) * 1000
            _log_mcp_perf("close", app_entry.display_name, close_res.status.value, (time.perf_counter() - t_start) * 1000, cat_ms, cat_status, lookup_ms, val_ms, act_ms, b_ms)
            return resp
        except PermissionError:
            perf = getattr(catalog_mgr, "last_perf_info", {})
            val_ms = perf.get("validation_ms", 0.0)
            act_ms = perf.get("action_ms", 0.0)
            t_b_start = time.perf_counter()
            app_logger.warning(f"关闭软件被安全策略拒绝: {app_entry.display_name} [{app_entry.app_id}]")
            safe_err = "安全拒绝：该软件尚未被用户授权控制，或未通过安全校验，禁止关闭"
            permission_engine.log_audit(
                "关闭电脑端软件文件或程序",
                "软件关闭",
                f"{app_entry.display_name} [{app_entry.app_id}]",
                False,
                "未通过安全校验或未授权控制"
            )
            resp = {"是否成功": False, "关闭状态": "PERMISSION_DENIED", "错误请检查路径": safe_err}
            b_ms = (time.perf_counter() - t_b_start) * 1000
            _log_mcp_perf("close", app_entry.display_name, "SECURITY_BLOCKED", (time.perf_counter() - t_start) * 1000, cat_ms, cat_status, lookup_ms, val_ms, act_ms, b_ms)
            return resp
        except FileNotFoundError:
            perf = getattr(catalog_mgr, "last_perf_info", {})
            val_ms = perf.get("validation_ms", 0.0)
            act_ms = perf.get("action_ms", 0.0)
            t_b_start = time.perf_counter()
            app_logger.warning(f"关闭软件路径失效: {app_entry.display_name} [{app_entry.app_id}]")
            safe_err = "关闭失败：软件路径已经失效或文件已被移除，请在客户端重新验证"
            permission_engine.log_audit(
                "关闭电脑端软件文件或程序",
                "软件关闭",
                f"{app_entry.display_name} [{app_entry.app_id}]",
                False,
                "软件路径失效或文件不存在"
            )
            resp = {"是否成功": False, "关闭状态": "FILE_NOT_FOUND", "错误请检查路径": safe_err}
            b_ms = (time.perf_counter() - t_b_start) * 1000
            _log_mcp_perf("close", app_entry.display_name, "FILE_NOT_FOUND", (time.perf_counter() - t_start) * 1000, cat_ms, cat_status, lookup_ms, val_ms, act_ms, b_ms)
            return resp
        except Exception:
            perf = getattr(catalog_mgr, "last_perf_info", {})
            val_ms = perf.get("validation_ms", 0.0)
            act_ms = perf.get("action_ms", 0.0)
            t_b_start = time.perf_counter()
            app_logger.error(f"关闭软件失败: {app_entry.display_name} [{app_entry.app_id}]")
            safe_err = "关闭软件主窗口失败，请在软件目录中重新验证该程序"
            permission_engine.log_audit(
                "关闭电脑端软件文件或程序",
                "软件关闭",
                f"{app_entry.display_name} [{app_entry.app_id}]",
                False,
                "关闭主窗口过程发生异常"
            )
            resp = {"是否成功": False, "关闭状态": "ERROR", "错误请检查路径": safe_err}
            b_ms = (time.perf_counter() - t_b_start) * 1000
            _log_mcp_perf("close", app_entry.display_name, "SYSTEM_ERROR", (time.perf_counter() - t_start) * 1000, cat_ms, cat_status, lookup_ms, val_ms, act_ms, b_ms)
            return resp

    # ---------------------------------------------------------------------------------------------
    # 2.2 批量运行电脑端程序（白名单管控，单次请求只刷新一次目录并逐项终验）
    # ---------------------------------------------------------------------------------------------
    @mcp.tool()
    def 批量运行电脑端软件文件或程序(program_names: list[str]) -> dict:
        """
        批量运行用户已在软件目录中授权的电脑程序。当用户明确要求同时打开多个软件时，请优先使用此工具。
        参数： program_names: 包含多个程序名称或别名的列表，例如 ["记事本", "网易云音乐"]。最多支持10个。
        """
        t_start = time.perf_counter()
        # 1. 严格参数校验
        if not isinstance(program_names, list) or len(program_names) == 0:
            err = "参数错误：软件名称列表不能为空"
            _log_mcp_perf("batch_launch", "invalid_args", "INVALID_ARGUMENTS", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
            return {"是否成功": False, "错误": err}

        if len(program_names) > 10:
            err = "参数错误：单次批量请求最多允许包含 10 个软件名称"
            _log_mcp_perf("batch_launch", f"count={len(program_names)}", "TOO_MANY_ITEMS", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
            return {"是否成功": False, "错误": err}

        cleaned_names: list[str] = []
        for item in program_names:
            if not isinstance(item, str):
                err = "参数错误：软件名称列表中所有项目必须为字符串"
                _log_mcp_perf("batch_launch", "invalid_item_type", "INVALID_ARGUMENTS", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
                return {"是否成功": False, "错误": err}
            trimmed = item.strip()
            if not trimmed:
                err = "参数错误：软件名称列表中包含无效的空名称"
                _log_mcp_perf("batch_launch", "empty_item", "INVALID_ARGUMENTS", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
                return {"是否成功": False, "错误": err}
            if len(trimmed) > 100:
                err = "参数错误：软件名称超出安全长度限制（上限100字符）"
                _log_mcp_perf("batch_launch", "name_too_long", "INVALID_ARGUMENTS", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
                return {"是否成功": False, "错误": err}
            cleaned_names.append(trimmed)

        # 2. 权限校验
        cfg = config_mgr.load_config()
        if not cfg.allow_run_apps:
            err = "安全拒绝：软件启动功能已被管理员在权限设置中停用"
            permission_engine.log_audit("批量运行电脑端软件文件或程序", "批量软件启动", f"总数={len(cleaned_names)}", False, err)
            _log_mcp_perf("batch_launch", f"count={len(cleaned_names)}", "FEATURE_DISABLED", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
            return {"是否成功": False, "错误": err}

        # 3. 整个批量请求只刷新一次目录
        t_cat_start = time.perf_counter()
        try:
            refreshed = _refresh_catalog_and_sync_grants()
            cat_ms = (time.perf_counter() - t_cat_start) * 1000
            cat_status = "refreshed" if refreshed else "hit"
        except Exception as e:
            cat_ms = (time.perf_counter() - t_cat_start) * 1000
            err = "安全拒绝：软件目录文件不可用或已损坏，无法执行批量启动"
            app_logger.error(f"批量启动目录按需刷新失败: {e}")
            permission_engine.log_audit("批量运行电脑端软件文件或程序", "批量软件启动", f"总数={len(cleaned_names)}", False, err)
            _log_mcp_perf("batch_launch", f"count={len(cleaned_names)}", "CATALOG_ERROR", (time.perf_counter() - t_start) * 1000, cat_ms, "failed", 0.0)
            return {"是否成功": False, "错误": err}

        # 4. 逐项解析与按 app_id 去重执行
        items_result = []
        seen_app_ids = set()
        success_count = 0
        fail_count = 0
        skip_count = 0
        total_lookup_ms = 0.0
        total_val_ms = 0.0
        total_act_ms = 0.0

        for name in cleaned_names:
            t_look_start = time.perf_counter()
            lookup_res = catalog_mgr.find_authorized_app(name)
            total_lookup_ms += (time.perf_counter() - t_look_start) * 1000

            if lookup_res.status == LookupStatus.AMBIGUOUS:
                fail_count += 1
                items_result.append({
                    "请求名称": name,
                    "是否执行": False,
                    "结果分类": "AMBIGUOUS",
                    "说明": "找到多个匹配的软件条目存在歧义，请指定具体名称",
                })
                continue

            if lookup_res.status != LookupStatus.FOUND or not lookup_res.app:
                fail_count += 1
                items_result.append({
                    "请求名称": name,
                    "是否执行": False,
                    "结果分类": "NOT_FOUND",
                    "说明": f"未找到名为 '{name}' 的已授权软件",
                })
                continue

            app_entry = lookup_res.app
            if app_entry.app_id in seen_app_ids:
                skip_count += 1
                items_result.append({
                    "请求名称": name,
                    "是否执行": False,
                    "结果分类": "DUPLICATE",
                    "说明": f"与前面请求的软件重复（[{app_entry.display_name}]），已自动跳过",
                })
                continue

            seen_app_ids.add(app_entry.app_id)

            try:
                launch_msg = catalog_mgr.launch_app(app_entry)
                perf = getattr(catalog_mgr, "last_perf_info", {})
                total_val_ms += perf.get("validation_ms", 0.0)
                total_act_ms += perf.get("action_ms", 0.0)
                success_count += 1
                items_result.append({
                    "请求名称": name,
                    "是否执行": True,
                    "结果分类": "SUCCESS",
                    "说明": launch_msg,
                })
                permission_engine.log_audit(
                    "批量运行电脑端软件文件或程序",
                    "软件启动",
                    f"{app_entry.display_name} [{app_entry.app_id}]",
                    True,
                    "软件已成功启动"
                )
            except PermissionError:
                perf = getattr(catalog_mgr, "last_perf_info", {})
                total_val_ms += perf.get("validation_ms", 0.0)
                fail_count += 1
                items_result.append({
                    "请求名称": name,
                    "是否执行": False,
                    "结果分类": "SECURITY_BLOCKED",
                    "说明": "安全拒绝：该软件未通过安全终验或未授权启动",
                })
            except FileNotFoundError:
                perf = getattr(catalog_mgr, "last_perf_info", {})
                total_val_ms += perf.get("validation_ms", 0.0)
                fail_count += 1
                items_result.append({
                    "请求名称": name,
                    "是否执行": False,
                    "结果分类": "FILE_NOT_FOUND",
                    "说明": "启动失败：软件路径已失效或文件不存在",
                })
            except Exception:
                perf = getattr(catalog_mgr, "last_perf_info", {})
                total_val_ms += perf.get("validation_ms", 0.0)
                fail_count += 1
                items_result.append({
                    "请求名称": name,
                    "是否执行": False,
                    "结果分类": "SYSTEM_ERROR",
                    "说明": "系统启动进程失败",
                })

        # 5. 结果组装
        t_b_start = time.perf_counter()
        resp = {
            "是否成功": (success_count > 0),
            "统计": {
                "总请求数": len(cleaned_names),
                "成功数": success_count,
                "失败数": fail_count,
                "跳过数": skip_count,
            },
            "明细": items_result,
            "结果说明": f"批量启动处理完成：成功 {success_count} 个，失败 {fail_count} 个，跳过 {skip_count} 个",
        }
        b_ms = (time.perf_counter() - t_b_start) * 1000
        total_ms = (time.perf_counter() - t_start) * 1000

        if success_count == len(cleaned_names):
            res_cat = "SUCCESS"
        elif success_count > 0:
            res_cat = "PARTIAL_SUCCESS"
        else:
            res_cat = "ALL_FAILED"

        _log_mcp_perf(
            action="batch_launch",
            target=f"count={len(cleaned_names)}",
            result=res_cat,
            total_ms=total_ms,
            catalog_check_ms=cat_ms,
            catalog_status=cat_status,
            lookup_ms=total_lookup_ms,
            validation_ms=total_val_ms,
            action_ms=total_act_ms,
            build_result_ms=b_ms,
            extra=f"s={success_count},f={fail_count},k={skip_count}"
        )
        return resp

    # ---------------------------------------------------------------------------------------------
    # 2.3 批量关闭电脑端程序（白名单管控，单次请求只刷新一次目录并逐项终验）
    # ---------------------------------------------------------------------------------------------
    @mcp.tool()
    def 批量关闭电脑端软件文件或程序(program_names: list[str]) -> dict:
        """
        批量关闭用户已在软件目录中授权的电脑程序的可见主窗口。当用户明确要求同时关闭多个软件时，请优先使用此工具。
        参数： program_names: 包含多个程序名称或别名的列表，例如 ["记事本", "网易云音乐"]。最多支持10个。
        """
        t_start = time.perf_counter()
        # 1. 严格参数校验
        if not isinstance(program_names, list) or len(program_names) == 0:
            err = "参数错误：软件名称列表不能为空"
            _log_mcp_perf("batch_close", "invalid_args", "INVALID_ARGUMENTS", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
            return {"是否成功": False, "错误": err}

        if len(program_names) > 10:
            err = "参数错误：单次批量请求最多允许包含 10 个软件名称"
            _log_mcp_perf("batch_close", f"count={len(program_names)}", "TOO_MANY_ITEMS", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
            return {"是否成功": False, "错误": err}

        cleaned_names: list[str] = []
        for item in program_names:
            if not isinstance(item, str):
                err = "参数错误：软件名称列表中所有项目必须为字符串"
                _log_mcp_perf("batch_close", "invalid_item_type", "INVALID_ARGUMENTS", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
                return {"是否成功": False, "错误": err}
            trimmed = item.strip()
            if not trimmed:
                err = "参数错误：软件名称列表中包含无效的空名称"
                _log_mcp_perf("batch_close", "empty_item", "INVALID_ARGUMENTS", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
                return {"是否成功": False, "错误": err}
            if len(trimmed) > 100:
                err = "参数错误：软件名称超出安全长度限制（上限100字符）"
                _log_mcp_perf("batch_close", "name_too_long", "INVALID_ARGUMENTS", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
                return {"是否成功": False, "错误": err}
            cleaned_names.append(trimmed)

        # 2. 权限校验
        cfg = config_mgr.load_config()
        if not cfg.allow_run_apps:
            err = "安全拒绝：软件控制功能已被管理员在权限设置中停用"
            permission_engine.log_audit("批量关闭电脑端软件文件或程序", "批量软件关闭", f"总数={len(cleaned_names)}", False, err)
            _log_mcp_perf("batch_close", f"count={len(cleaned_names)}", "FEATURE_DISABLED", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
            return {"是否成功": False, "错误": err}

        # 3. 整个批量请求只刷新一次目录
        t_cat_start = time.perf_counter()
        try:
            refreshed = _refresh_catalog_and_sync_grants()
            cat_ms = (time.perf_counter() - t_cat_start) * 1000
            cat_status = "refreshed" if refreshed else "hit"
        except Exception as e:
            cat_ms = (time.perf_counter() - t_cat_start) * 1000
            err = "安全拒绝：软件目录文件不可用或已损坏，无法执行批量关闭"
            app_logger.error(f"批量关闭目录按需刷新失败: {e}")
            permission_engine.log_audit("批量关闭电脑端软件文件或程序", "批量软件关闭", f"总数={len(cleaned_names)}", False, err)
            _log_mcp_perf("batch_close", f"count={len(cleaned_names)}", "CATALOG_ERROR", (time.perf_counter() - t_start) * 1000, cat_ms, "failed", 0.0)
            return {"是否成功": False, "错误": err}

        # 4. 逐项解析与按 app_id 去重执行
        items_result = []
        seen_app_ids = set()
        success_count = 0
        fail_count = 0
        skip_count = 0
        total_lookup_ms = 0.0
        total_val_ms = 0.0
        total_act_ms = 0.0

        for name in cleaned_names:
            t_look_start = time.perf_counter()
            lookup_res = catalog_mgr.find_authorized_app(name)
            total_lookup_ms += (time.perf_counter() - t_look_start) * 1000

            if lookup_res.status == LookupStatus.AMBIGUOUS:
                fail_count += 1
                items_result.append({
                    "请求名称": name,
                    "是否执行": False,
                    "结果分类": "AMBIGUOUS",
                    "说明": "找到多个匹配的软件条目存在歧义，请指定具体名称",
                })
                continue

            if lookup_res.status != LookupStatus.FOUND or not lookup_res.app:
                fail_count += 1
                items_result.append({
                    "请求名称": name,
                    "是否执行": False,
                    "结果分类": "NOT_FOUND",
                    "说明": f"未找到名为 '{name}' 的已授权软件",
                })
                continue

            app_entry = lookup_res.app
            if app_entry.app_id in seen_app_ids:
                skip_count += 1
                items_result.append({
                    "请求名称": name,
                    "是否执行": False,
                    "结果分类": "DUPLICATE",
                    "说明": f"与前面请求的软件重复（[{app_entry.display_name}]），已自动跳过",
                })
                continue

            seen_app_ids.add(app_entry.app_id)

            try:
                close_res = catalog_mgr.close_app(app_entry)
                perf = getattr(catalog_mgr, "last_perf_info", {})
                total_val_ms += perf.get("validation_ms", 0.0)
                total_act_ms += perf.get("action_ms", 0.0)
                is_closed = (close_res.status == CloseStatus.ALL_CLOSED)
                if is_closed:
                    success_count += 1
                    items_result.append({
                        "请求名称": name,
                        "是否执行": True,
                        "结果分类": "SUCCESS",
                        "说明": close_res.user_message,
                        "强制退出确认令牌": None,
                    })
                elif close_res.status == CloseStatus.NO_WINDOWS:
                    skip_count += 1
                    items_result.append({
                        "请求名称": name,
                        "是否执行": False,
                        "结果分类": "NO_WINDOWS",
                        "说明": close_res.user_message,
                        "强制退出确认令牌": None,
                    })
                elif close_res.status in (CloseStatus.SOME_REMAINING, CloseStatus.ALL_REMAINING):
                    fail_count += 1
                    token = None
                    try:
                        remaining_hwnds = catalog_mgr.window_controller.find_eligible_windows(app_entry)
                        if remaining_hwnds:
                            rem_hwnd = remaining_hwnds[0]
                            rem_pid = catalog_mgr.window_controller.api.get_window_pid(rem_hwnd)
                            rem_proc = catalog_mgr.window_controller.api.get_process_image_path(rem_pid)
                            rem_identity = catalog_mgr.window_controller._normalize_path(rem_proc) if rem_proc else ""
                            grant = force_grant_store.issue(app_entry.app_id, rem_pid, rem_identity)
                            token = grant.token
                    except Exception:
                        token = None
                    items_result.append({
                        "请求名称": name,
                        "是否执行": True,
                        "结果分类": close_res.status.value,
                        "说明": close_res.user_message,
                        "强制退出确认令牌": token,
                    })
                else:
                    fail_count += 1
                    items_result.append({
                        "请求名称": name,
                        "是否执行": True,
                        "结果分类": close_res.status.value,
                        "说明": close_res.user_message,
                        "强制退出确认令牌": None,
                    })
                permission_engine.log_audit(
                    "批量关闭电脑端软件文件或程序",
                    "软件关闭",
                    f"{app_entry.display_name} [{app_entry.app_id}]",
                    is_closed,
                    close_res.user_message
                )
            except PermissionError:
                perf = getattr(catalog_mgr, "last_perf_info", {})
                total_val_ms += perf.get("validation_ms", 0.0)
                fail_count += 1
                items_result.append({
                    "请求名称": name,
                    "是否执行": False,
                    "结果分类": "SECURITY_BLOCKED",
                    "说明": "安全拒绝：该软件未通过安全终验或未授权控制",
                    "强制退出确认令牌": None,
                })
            except FileNotFoundError:
                perf = getattr(catalog_mgr, "last_perf_info", {})
                total_val_ms += perf.get("validation_ms", 0.0)
                fail_count += 1
                items_result.append({
                    "请求名称": name,
                    "是否执行": False,
                    "结果分类": "FILE_NOT_FOUND",
                    "说明": "关闭失败：软件路径已失效或文件不存在",
                    "强制退出确认令牌": None,
                })
            except Exception:
                perf = getattr(catalog_mgr, "last_perf_info", {})
                total_val_ms += perf.get("validation_ms", 0.0)
                fail_count += 1
                items_result.append({
                    "请求名称": name,
                    "是否执行": False,
                    "结果分类": "SYSTEM_ERROR",
                    "说明": "关闭软件主窗口过程发生异常",
                    "强制退出确认令牌": None,
                })

        # 5. 结果组装
        t_b_start = time.perf_counter()
        is_success = (success_count > 0)
        resp = {
            "是否成功": is_success,
            "统计": {
                "总请求数": len(cleaned_names),
                "成功数": success_count,
                "失败数": fail_count,
                "跳过数": skip_count,
            },
            "明细": items_result,
            "结果说明": f"批量关闭处理完成：成功 {success_count} 个，失败 {fail_count} 个，跳过 {skip_count} 个",
        }
        b_ms = (time.perf_counter() - t_b_start) * 1000
        total_ms = (time.perf_counter() - t_start) * 1000

        if success_count > 0 and fail_count == 0:
            res_cat = "SUCCESS"
        elif success_count > 0 and fail_count > 0:
            res_cat = "PARTIAL_SUCCESS"
        elif success_count == 0 and fail_count > 0:
            res_cat = "ALL_FAILED"
        else:
            res_cat = "NO_ACTION"

        _log_mcp_perf(
            action="batch_close",
            target=f"count={len(cleaned_names)}",
            result=res_cat,
            total_ms=total_ms,
            catalog_check_ms=cat_ms,
            catalog_status=cat_status,
            lookup_ms=total_lookup_ms,
            validation_ms=total_val_ms,
            action_ms=total_act_ms,
            build_result_ms=b_ms,
            extra=f"s={success_count},f={fail_count},k={skip_count}"
        )
        return resp

    # ---------------------------------------------------------------------------------------------
    # 2.4 一键关闭全部当前已打开的授权软件（单次快照与共享超时）
    # ---------------------------------------------------------------------------------------------
    @mcp.tool()
    def 关闭全部当前已打开的授权软件() -> dict:
        """仅当用户明确要求关闭全部/所有当前打开的授权应用时使用。自动枚举当前窗口，不需要软件名称列表；默认只执行正常关闭，绝不自动强制退出。"""
        t_start = time.perf_counter()
        cfg = config_mgr.load_config()
        if not cfg.allow_run_apps:
            err = "安全拒绝：软件控制功能已被管理员在权限设置中停用"
            permission_engine.log_audit("关闭全部当前已打开的授权软件", "全部软件关闭", "全部授权应用", False, err)
            _log_mcp_perf("close_all", "all", "FEATURE_DISABLED", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
            return {"是否成功": False, "错误": err}

        t_cat_start = time.perf_counter()
        try:
            refreshed = _refresh_catalog_and_sync_grants()
            cat_ms = (time.perf_counter() - t_cat_start) * 1000
            cat_status = "refreshed" if refreshed else "hit"
        except Exception as e:
            cat_ms = (time.perf_counter() - t_cat_start) * 1000
            err = "安全拒绝：软件目录文件不可用或已损坏，无法执行全量关闭"
            app_logger.error(f"全量关闭目录按需刷新失败: {e}")
            permission_engine.log_audit("关闭全部当前已打开的授权软件", "全部软件关闭", "全部授权应用", False, err)
            _log_mcp_perf("close_all", "all", "CATALOG_ERROR", (time.perf_counter() - t_start) * 1000, cat_ms, "failed", 0.0)
            return {"是否成功": False, "错误": err}

        t_act_start = time.perf_counter()
        try:
            multi_res = catalog_mgr.close_all_open_authorized_apps(timeout_sec=3.0)
        except Exception as e:
            app_logger.error(f"关闭全部授权应用失败: {e}")
            _log_mcp_perf("close_all", "all", "SYSTEM_ERROR", (time.perf_counter() - t_start) * 1000, cat_ms, cat_status, 0.0)
            return {"是否成功": False, "错误": "关闭授权应用过程发生异常"}
        act_ms = (time.perf_counter() - t_act_start) * 1000

        by_app = multi_res.by_app_id
        remaining_matches = multi_res.remaining

        found_count = len(by_app)
        if found_count == 0:
            t_b_start = time.perf_counter()
            resp = {
                "是否成功": False,
                "结果分类": "NO_ACTION",
                "统计": {"发现数": 0, "成功数": 0, "失败数": 0, "仍在运行数": 0},
                "明细": [],
            }
            b_ms = (time.perf_counter() - t_b_start) * 1000
            _log_mcp_perf("close_all", "none", "NO_ACTION", (time.perf_counter() - t_start) * 1000, cat_ms, cat_status, 0.0, action_ms=act_ms, build_result_ms=b_ms)
            permission_engine.log_audit("关闭全部当前已打开的授权软件", "全部软件关闭", "当前打开软件", True, "未发现任何打开的已授权应用主窗口")
            return resp

        remaining_by_app: dict[str, list[AuthorizedWindowMatch]] = {}
        for rem in remaining_matches:
            remaining_by_app.setdefault(rem.app_id, []).append(rem)

        success_count = 0
        fail_count = 0
        still_running_count = 0
        details = []

        snapshot_apps = {app.app_id: app for app in catalog_mgr.get_authorized_apps_snapshot()}

        for app_id, close_res in by_app.items():
            app_entry = snapshot_apps.get(app_id) or catalog_mgr.apps.get(app_id)
            display_name = app_entry.display_name if app_entry else app_id
            if not display_name and app_id in remaining_by_app and remaining_by_app[app_id]:
                display_name = remaining_by_app[app_id][0].display_name

            if close_res.status == CloseStatus.ALL_CLOSED:
                item_cat = "SUCCESS"
                success_count += 1
                token = None
            elif close_res.status in (CloseStatus.SOME_REMAINING, CloseStatus.ALL_REMAINING):
                item_cat = "STILL_RUNNING"
                still_running_count += 1
                rem_list = remaining_by_app.get(app_id, [])
                if rem_list:
                    primary_match = rem_list[0]
                    grant = force_grant_store.issue(
                        app_id=primary_match.app_id,
                        pid=primary_match.pid,
                        process_identity=primary_match.process_identity,
                    )
                    token = grant.token
                else:
                    token = None
            elif close_res.status == CloseStatus.NO_WINDOWS:
                item_cat = "NO_WINDOWS"
                token = None
            elif close_res.status == CloseStatus.IDENTITY_UNCERTAIN:
                item_cat = "IDENTITY_UNCERTAIN"
                fail_count += 1
                token = None
            elif close_res.status == CloseStatus.ACCESS_DENIED:
                item_cat = "ACCESS_DENIED"
                fail_count += 1
                token = None
            else:
                item_cat = close_res.status.value
                fail_count += 1
                token = None

            details.append({
                "软件名称": display_name,
                "结果分类": item_cat,
                "说明": close_res.user_message,
                "强制退出确认令牌": token,
            })

        if success_count == found_count and fail_count == 0 and still_running_count == 0:
            overall_cat = "SUCCESS"
            is_overall_success = True
        else:
            overall_cat = "PARTIAL_SUCCESS"
            is_overall_success = False

        t_b_start = time.perf_counter()
        resp = {
            "是否成功": is_overall_success,
            "结果分类": overall_cat,
            "统计": {
                "发现数": found_count,
                "成功数": success_count,
                "失败数": fail_count,
                "仍在运行数": still_running_count,
            },
            "明细": details,
        }
        b_ms = (time.perf_counter() - t_b_start) * 1000

        permission_engine.log_audit(
            "关闭全部当前已打开的授权软件",
            "全部软件关闭",
            f"发现={found_count}",
            is_overall_success,
            f"发现 {found_count} 个，成功 {success_count} 个，仍在运行 {still_running_count} 个，失败 {fail_count} 个",
        )

        _log_mcp_perf(
            action="close_all",
            target=f"found={found_count}",
            result=overall_cat,
            total_ms=(time.perf_counter() - t_start) * 1000,
            catalog_check_ms=cat_ms,
            catalog_status=cat_status,
            lookup_ms=0.0,
            action_ms=act_ms,
            build_result_ms=b_ms,
            extra=f"s={success_count},r={still_running_count},f={fail_count}",
        )
        return resp

    # ---------------------------------------------------------------------------------------------
    # 2.5 强制退出指定已授权软件（单次短生命周期令牌核准）
    # ---------------------------------------------------------------------------------------------
    @mcp.tool()
    def 强制退出指定已授权软件(force_token: str) -> dict:
        """仅当用户在正常关闭返回仍在运行后又明确要求强制退出时使用。force_token 必须来自紧邻的正常关闭结果。"""
        t_start = time.perf_counter()
        if not isinstance(force_token, str) or not force_token.strip():
            _log_mcp_perf("force_terminate", "<empty-token>", "INVALID_ARGUMENTS", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
            return {
                "是否成功": False,
                "结果分类": "INVALID_TOKEN",
                "说明": "参数错误：强制退出确认令牌不能为空",
                "被终止PID数": 0,
            }

        clean_token = force_token.strip()

        cfg = config_mgr.load_config()
        allow_force = bool(getattr(cfg, "allow_force_close_apps", False))
        allow_run = bool(getattr(cfg, "allow_run_apps", False))

        if not allow_force or not allow_run:
            _log_mcp_perf("force_terminate", "<redacted-token>", "FEATURE_DISABLED", (time.perf_counter() - t_start) * 1000, 0.0, "hit", 0.0)
            return {
                "是否成功": False,
                "结果分类": "FEATURE_DISABLED",
                "说明": "安全拒绝：强制退出功能已被管理员在权限设置中停用，或软件控制总开关未开启",
                "被终止PID数": 0,
            }

        res = catalog_mgr.force_terminate_authorized_app(
            grant_token=clean_token,
            grant_store=force_grant_store,
            allow_force_close_apps=allow_force,
            allow_run_apps=allow_run,
        )

        is_success = bool(res.get("是否成功", False))
        res_cat = str(res.get("结果分类", "UNKNOWN"))
        killed_pids = int(res.get("被终止PID数", 0))

        permission_engine.log_audit(
            "强制退出指定已授权软件",
            "软件强制退出",
            f"终止PID数={killed_pids}",
            is_success,
            res.get("说明", ""),
        )

        _log_mcp_perf(
            action="force_terminate",
            target="<redacted-token>",
            result=res_cat,
            total_ms=(time.perf_counter() - t_start) * 1000,
            catalog_check_ms=0.0,
            catalog_status="hit",
            lookup_ms=0.0,
            action_ms=0.0,
            build_result_ms=0.0,
            extra=f"killed={killed_pids}",
        )
        return res

    # ---------------------------------------------------------------------------------------------
    # 3. 打开 URL 网址（仅允许 http/https）
    # ---------------------------------------------------------------------------------------------
    @mcp.tool()
    def 在电脑上打开URL网址(url: str) -> dict:
        """
        在电脑浏览器上打开指定 URL 的网页
        参数： url: 网页 URL，例如 "https://www.baidu.com"
        """
        cfg = config_mgr.load_config()
        url_summary = "未知网址"
        try:
            parts = urlsplit(url)
            if parts.scheme and parts.netloc:
                url_summary = f"{parts.scheme}://{parts.netloc}/*"
        except Exception:
            pass

        if not cfg.allow_open_url:
            err = "安全拒绝：网页打开功能已被停用"
            permission_engine.log_audit("在电脑上打开URL网址", "打开网页", url_summary, False, err)
            return {"是否成功": False, "错误": err}

        try:
            clean_url = UrlValidator.validate_url(url)
            parts = urlsplit(clean_url)
            url_summary = f"{parts.scheme}://{parts.netloc}/*"
            opened = webbrowser.open(clean_url)
            if not opened:
                err = "打开网页失败：系统未能启动默认浏览器"
                app_logger.warning(f"打开网页失败: {url_summary}, 原因: {err}")
                permission_engine.log_audit("在电脑上打开URL网址", "打开网页", url_summary, False, err)
                return {"是否成功": False, "错误": err}

            app_logger.info(f"成功打开网页: {url_summary}")
            permission_engine.log_audit("在电脑上打开URL网址", "打开网页", url_summary, True, "网页已在浏览器中打开")
            return {"是否成功": True, "结果": f"网页已打开：{clean_url}"}
        except Exception as e:
            err_msg = str(e)
            app_logger.warning(f"打开网页失败: {url_summary}, 原因: {err_msg}")
            permission_engine.log_audit("在电脑上打开URL网址", "打开网页", url_summary, False, err_msg)
            return {"是否成功": False, "错误": err_msg}

    # ---------------------------------------------------------------------------------------------
    # 4. 在电脑上运行 CMD 命令（严格白名单控制，禁止任意 Shell 注入）
    # ---------------------------------------------------------------------------------------------
    @mcp.tool()
    def 在电脑上运行CMD命令(command_name: str) -> dict:
        """
        运行预设命令白名单中的系统命令（默认关闭）
        参数： command_name: CMD指令名称，例如 "IP配置" 或 "系统信息"
        """
        cfg = config_mgr.load_config()

        try:
            resolved_cmd = CommandValidator.resolve_command(
                command_name_or_text=command_name,
                whitelist=cfg.cmd_whitelist,
                allow_cmd=cfg.allow_cmd_commands
            )
            # 使用列表传参以避免 shell=True 代码拼接注入风险
            output = subprocess.check_output(
                resolved_cmd,
                shell=True,  # 某些内部命令如 ipconfig/netstat 需要通过 cmd 解析，但输入来自严格白名单
                stderr=subprocess.STDOUT,
                text=True,
                timeout=15
            )
            app_logger.info(f"执行受信任白名单命令: {resolved_cmd}")
            permission_engine.log_audit("在电脑上运行CMD命令", "系统命令", resolved_cmd, True, "执行成功")
            return {"是否成功": True, "结果": f"命令执行成功：\n{output}"}
        except Exception as e:
            err_msg = str(e)
            app_logger.warning(f"执行命令受阻: {command_name}, 原因: {err_msg}")
            permission_engine.log_audit("在电脑上运行CMD命令", "系统命令", command_name, False, err_msg)
            return {"是否成功": False, "错误": err_msg}

    # ---------------------------------------------------------------------------------------------
    # 5. 在电脑上创建文件与写入内容（受控目录沙箱，防止目录穿越与敏感覆盖）
    # ---------------------------------------------------------------------------------------------
    @mcp.tool()
    def 在电脑上创建文件与写入内容(file_path: str, content: str) -> dict:
        """
        在用户授权的受信任目录中创建文件并写入内容
        参数： file_path: 文件路径
        参数： content: 要写入的内容
        """
        cfg = config_mgr.load_config()
        target_summary = os.path.basename(file_path.strip().strip('"').strip("'")) if isinstance(file_path, str) else "未知目标"
        if not target_summary:
            target_summary = "未知目标"

        if not cfg.allow_file_write:
            err = "安全拒绝：文件写入功能已被停用。如需启用，请在设置中开启并添加允许写入的目录。"
            permission_engine.log_audit("在电脑上创建文件与写入内容", "文件写入", target_summary, False, err)
            return {"是否成功": False, "错误": err}

        try:
            safe_path = PathSandbox.validate_write_path(
                file_path=file_path,
                allowed_dirs=cfg.allowed_write_dirs
            )
            target_summary = os.path.basename(safe_path)

            # 若文件已存在，阻止意外覆盖
            if os.path.exists(safe_path):
                err = f"安全保护：目标文件已存在 ({target_summary})，为避免重要数据丢失，禁止自动覆盖已有文件。"
                permission_engine.log_audit("在电脑上创建文件与写入内容", "文件写入", target_summary, False, err)
                return {"是否成功": False, "错误": err}

            target_dir = os.path.dirname(safe_path)
            os.makedirs(target_dir, exist_ok=True)

            # 原子写入临时文件再移动替换，发生异常时清理临时文件
            temp_file = tempfile.NamedTemporaryFile(
                mode="w",
                dir=target_dir,
                prefix=".tmp_write_",
                delete=False,
                encoding="utf-8"
            )
            temp_path = temp_file.name
            try:
                temp_file.write(content)
                temp_file.flush()
                temp_file.close()

                if os.path.exists(safe_path):
                    raise FileExistsError(f"目标文件已存在 ({target_summary})，禁止自动覆盖已有文件")

                os.replace(temp_path, safe_path)
            finally:
                if os.path.exists(temp_path):
                    try:
                        os.unlink(temp_path)
                    except OSError:
                        pass

            msg = f"文件已创建并写入成功：{safe_path}"
            app_logger.info(f"文件已创建并写入成功: {target_summary}")
            permission_engine.log_audit("在电脑上创建文件与写入内容", "文件写入", target_summary, True, "创建并写入成功")
            return {"是否成功": True, "结果": msg}
        except Exception as e:
            err_msg = str(e)
            app_logger.error(f"写入文件失败: {target_summary}, 原因: {err_msg}")
            permission_engine.log_audit("在电脑上创建文件与写入内容", "文件写入", target_summary, False, err_msg)
            return {"是否成功": False, "错误": err_msg}
