"""Authenticode 代码签名确定性身份验证与二级匹配模块。

提供原生 Win32 WinVerifyTrust 信任链验证、CryptQueryObject 证书指纹提取、
CompanyName 版本信息比对及基于文件修改时间与大小的线程安全缓存。
"""

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
import logging
import os
import secrets
import sys
import threading
from typing import Dict, Optional, Protocol, Tuple

from src.catalog.windows_metadata import query_version_info

logger = logging.getLogger(__name__)

# Win32 常量定义
INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
FILE_ATTRIBUTE_DIRECTORY = 0x00000010
FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400

WTD_UI_NONE = 2
WTD_REVOKE_NONE = 0
WTD_CHOICE_FILE = 1
WTD_STATEACTION_VERIFY = 1
WTD_STATEACTION_CLOSE = 2
WTD_CACHE_ONLY_URL_RETRIEVAL = 0x00001000
WTD_REVOCATION_CHECK_NONE = 0x00000010


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", wintypes.BYTE * 8),
    ]


class _WINTRUST_FILE_INFO(ctypes.Structure):
    _fields_ = [
        ("cbStruct", wintypes.DWORD),
        ("pcwszFilePath", wintypes.LPCWSTR),
        ("hFile", wintypes.HANDLE),
        ("pgKnownSubject", ctypes.c_void_p),
    ]


class _WINTRUST_DATA(ctypes.Structure):
    _fields_ = [
        ("cbStruct", wintypes.DWORD),
        ("pPolicyCallbackData", ctypes.c_void_p),
        ("pSIPClientData", ctypes.c_void_p),
        ("dwUIChoice", wintypes.DWORD),
        ("fdwRevocationChecks", wintypes.DWORD),
        ("dwUnionChoice", wintypes.DWORD),
        ("pFile", ctypes.POINTER(_WINTRUST_FILE_INFO)),
        ("dwStateAction", wintypes.DWORD),
        ("hWVTStateData", wintypes.HANDLE),
        ("pwszURLReference", wintypes.LPCWSTR),
        ("dwProvFlags", wintypes.DWORD),
        ("dwUIContext", wintypes.DWORD),
        ("pSignatureSettings", ctypes.c_void_p),
    ]


_WINTRUST_ACTION_GENERIC_VERIFY_V2 = _GUID(
    0x00AAC56B,
    0xCD44,
    0x11D0,
    (ctypes.c_ubyte * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE),
)

# WinVerifyTrust 函数签名声明
try:
    _WinVerifyTrust = ctypes.windll.wintrust.WinVerifyTrust
    _WinVerifyTrust.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(_GUID),
        ctypes.c_void_p,
    ]
    _WinVerifyTrust.restype = wintypes.LONG
except Exception:
    _WinVerifyTrust = None


@dataclass(frozen=True)
class AuthenticodeIdentity:
    """可执行文件的 Authenticode 签名与版本身份信息。"""

    normalized_path: str
    file_name: str
    signature_valid: bool
    signer_thumbprint: str
    company_name: str
    stat_key: Tuple[int, int]


class AuthenticodeBackend(Protocol):
    """Authenticode 检查后端协议。"""

    def inspect(self, path: str) -> AuthenticodeIdentity:
        """检查指定路径并返回 Authenticode 身份。"""
        ...


class NativeAuthenticodeBackend:
    """使用原生 Win32 API 检查代码签名的后端。"""

    def inspect(self, path: str) -> AuthenticodeIdentity:
        """原生解析 Authenticode 签名、证书指纹及公司名称。"""
        try:
            abs_path = os.path.abspath(path)
            norm_path = os.path.normcase(os.path.realpath(abs_path))
            file_name = os.path.basename(norm_path).casefold()
        except Exception:
            return AuthenticodeIdentity(
                normalized_path="",
                file_name="",
                signature_valid=False,
                signer_thumbprint="",
                company_name="",
                stat_key=(-1, -1),
            )

        # 检查文件存在及属性
        try:
            st = os.stat(norm_path)
            stat_key = (st.st_mtime_ns, st.st_size)
        except Exception:
            return AuthenticodeIdentity(
                normalized_path=norm_path,
                file_name=file_name,
                signature_valid=False,
                signer_thumbprint="",
                company_name="",
                stat_key=(-1, -1),
            )

        if sys.platform != "win32":
            return AuthenticodeIdentity(
                normalized_path=norm_path,
                file_name=file_name,
                signature_valid=False,
                signer_thumbprint="",
                company_name="",
                stat_key=stat_key,
            )

        # 严格校验：拒绝目录和重解析点（符号链接/连接点）
        try:
            attrs = ctypes.windll.kernel32.GetFileAttributesW(norm_path)
            if attrs == INVALID_FILE_ATTRIBUTES:
                return self._failed_identity(norm_path, file_name, stat_key)
            if attrs & FILE_ATTRIBUTE_DIRECTORY:
                return self._failed_identity(norm_path, file_name, stat_key)
            if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
                return self._failed_identity(norm_path, file_name, stat_key)
            # 同时复核原始输入路径是否为重解析点
            orig_attrs = ctypes.windll.kernel32.GetFileAttributesW(abs_path)
            if orig_attrs != INVALID_FILE_ATTRIBUTES and (orig_attrs & FILE_ATTRIBUTE_REPARSE_POINT):
                return self._failed_identity(norm_path, file_name, stat_key)
        except Exception as e:
            logger.debug("获取文件属性异常: %s", type(e).__name__)
            return self._failed_identity(norm_path, file_name, stat_key)

        # 1. WinVerifyTrust 验证签名链
        signature_valid = self._verify_trust(norm_path)
        if not signature_valid:
            return self._failed_identity(norm_path, file_name, stat_key)

        # 2. CryptQueryObject 提取签名证书指纹
        thumbprint = self._extract_signer_thumbprint(norm_path)
        if not thumbprint:
            return self._failed_identity(norm_path, file_name, stat_key)

        # 3. 读取 CompanyName
        company = query_version_info(norm_path, "CompanyName").strip().casefold()

        return AuthenticodeIdentity(
            normalized_path=norm_path,
            file_name=file_name,
            signature_valid=True,
            signer_thumbprint=thumbprint,
            company_name=company,
            stat_key=stat_key,
        )

    def _failed_identity(
        self, norm_path: str, file_name: str, stat_key: Tuple[int, int]
    ) -> AuthenticodeIdentity:
        return AuthenticodeIdentity(
            normalized_path=norm_path,
            file_name=file_name,
            signature_valid=False,
            signer_thumbprint="",
            company_name="",
            stat_key=stat_key,
        )

    def _verify_trust(self, file_path: str) -> bool:
        """通过 WinVerifyTrust 验证 Authenticode 签名。"""
        if not _WinVerifyTrust:
            return False

        file_info = _WINTRUST_FILE_INFO()
        file_info.cbStruct = ctypes.sizeof(_WINTRUST_FILE_INFO)
        file_info.pcwszFilePath = file_path
        file_info.hFile = None
        file_info.pgKnownSubject = None

        trust_data = _WINTRUST_DATA()
        trust_data.cbStruct = ctypes.sizeof(_WINTRUST_DATA)
        trust_data.dwUIChoice = WTD_UI_NONE
        trust_data.fdwRevocationChecks = WTD_REVOKE_NONE
        trust_data.dwUnionChoice = WTD_CHOICE_FILE
        trust_data.pFile = ctypes.pointer(file_info)
        trust_data.dwStateAction = WTD_STATEACTION_VERIFY
        trust_data.dwProvFlags = WTD_CACHE_ONLY_URL_RETRIEVAL | WTD_REVOCATION_CHECK_NONE

        hwnd_invalid = wintypes.HWND(0xFFFFFFFFFFFFFFFF)
        try:
            status = _WinVerifyTrust(
                hwnd_invalid,
                ctypes.byref(_WINTRUST_ACTION_GENERIC_VERIFY_V2),
                ctypes.byref(trust_data),
            )
            return status == 0
        except Exception as e:
            logger.debug("WinVerifyTrust 调用异常: %s", type(e).__name__)
            return False
        finally:
            if trust_data.hWVTStateData:
                try:
                    trust_data.dwStateAction = WTD_STATEACTION_CLOSE
                    _WinVerifyTrust(
                        hwnd_invalid,
                        ctypes.byref(_WINTRUST_ACTION_GENERIC_VERIFY_V2),
                        ctypes.byref(trust_data),
                    )
                except Exception:
                    pass

    def _extract_signer_thumbprint(self, file_path: str) -> str:
        """从内嵌签名中提取叶子证书并计算 SHA-256 指纹。"""
        try:
            import win32crypt
            import win32cryptcon

            res = win32crypt.CryptQueryObject(
                win32cryptcon.CERT_QUERY_OBJECT_FILE,
                file_path,
                win32cryptcon.CERT_QUERY_CONTENT_FLAG_PKCS7_SIGNED_EMBED,
                win32cryptcon.CERT_QUERY_FORMAT_FLAG_BINARY,
                0,
            )
            store = res.get("CertStore")
            if not store:
                return ""

            certs = list(store.CertEnumCertificatesInStore())
            if not certs:
                return ""

            # 选出叶子证书：其 Subject 不在其他证书的 Issuer 集合中
            issuers = {c.Issuer for c in certs}
            leaves = [c for c in certs if c.Subject not in issuers]
            leaf = leaves[0] if leaves else certs[0]

            encoded = leaf.CertEncoded
            if not encoded:
                return ""
            return hashlib.sha256(encoded).hexdigest().upper()
        except Exception as e:
            logger.debug("提取证书指纹异常: %s", type(e).__name__)
            return ""


class AuthenticodeVerifier:
    """Authenticode 验证器，支持基于文件签名的内存热缓存与二级身份匹配。"""

    def __init__(self, backend: Optional[AuthenticodeBackend] = None):
        self.backend = backend or NativeAuthenticodeBackend()
        self._cache: Dict[str, Tuple[Tuple[int, int], AuthenticodeIdentity]] = {}
        self._lock = threading.RLock()

    def inspect(self, path: str) -> AuthenticodeIdentity:
        """获取指定路径的 AuthenticodeIdentity，命中缓存且 stat 一致时直接复用。"""
        try:
            abs_path = os.path.abspath(path)
            norm_path = os.path.normcase(os.path.realpath(abs_path))
            st = os.stat(norm_path)
            stat_key = (st.st_mtime_ns, st.st_size)
        except Exception:
            return self.backend.inspect(path)

        with self._lock:
            cached = self._cache.get(norm_path)
            if cached and cached[0] == stat_key:
                return cached[1]

        identity = self.backend.inspect(path)
        with self._lock:
            self._cache[norm_path] = (stat_key, identity)
        return identity

    def is_trusted_secondary(self, target_path: str, candidate_path: str) -> bool:
        """严格比对两份文件是否构成受信任的二级身份匹配。

        必须同时满足：
        1. 两者签名均有效；
        2. 两者可执行文件名完全相同；
        3. 两者签名证书指纹非空且完全相等；
        4. 两者 CompanyName 非空且完全相等。
        """
        try:
            target = self.inspect(target_path)
            candidate = self.inspect(candidate_path)

            return bool(
                target.signature_valid
                and candidate.signature_valid
                and target.file_name == candidate.file_name
                and target.signer_thumbprint
                and secrets.compare_digest(
                    target.signer_thumbprint, candidate.signer_thumbprint
                )
                and target.company_name
                and target.company_name == candidate.company_name
            )
        except Exception as e:
            logger.debug("二级身份比对异常: %s", type(e).__name__)
            return False
