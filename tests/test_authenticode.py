"""测试 Authenticode 代码签名确定性身份验证与二级匹配逻辑"""

from dataclasses import dataclass
import os
from pathlib import Path
import sys
import pytest

from src.catalog.authenticode import (
    AuthenticodeIdentity,
    AuthenticodeVerifier,
    NativeAuthenticodeBackend,
)


class FakeBackend:
    def __init__(self, identities=None):
        self.identities = identities or {}
        self.calls = []

    def inspect(self, path: str) -> AuthenticodeIdentity:
        self.calls.append(path)
        norm_key = os.path.normcase(os.path.abspath(path))
        if norm_key in self.identities:
            return self.identities[norm_key]
        if path in self.identities:
            return self.identities[path]
        return AuthenticodeIdentity(
            normalized_path=norm_key,
            file_name=os.path.basename(norm_key).casefold(),
            signature_valid=False,
            signer_thumbprint="",
            company_name="",
            stat_key=(-1, -1),
        )


def make_identity(path: Path, *, valid=True, thumb="THUMBPRINT_A", company="Vendor"):
    norm_path = str(path.resolve()).casefold()
    stat = path.stat() if path.exists() else None
    stat_key = (stat.st_mtime_ns, stat.st_size) if stat else (-1, -1)
    return AuthenticodeIdentity(
        normalized_path=norm_path,
        file_name=path.name.casefold(),
        signature_valid=valid,
        signer_thumbprint=thumb,
        company_name=company.casefold(),
        stat_key=stat_key,
    )


def test_secondary_identity_requires_same_valid_signer_company_and_name(tmp_path):
    target = tmp_path / "v1" / "JianyingPro.exe"
    actual = tmp_path / "v2" / "JianyingPro.exe"
    target.parent.mkdir(parents=True, exist_ok=True)
    actual.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"one")
    actual.write_bytes(b"two")

    backend = FakeBackend({
        os.path.normcase(str(target.resolve())): make_identity(target),
        os.path.normcase(str(actual.resolve())): make_identity(actual),
    })
    verifier = AuthenticodeVerifier(backend=backend)
    assert verifier.is_trusted_secondary(str(target), str(actual)) is True


def test_secondary_identity_rejects_invalid_or_different_signer(tmp_path):
    target = tmp_path / "a" / "same.exe"
    actual = tmp_path / "b" / "same.exe"
    target.parent.mkdir(parents=True, exist_ok=True)
    actual.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"one")
    actual.write_bytes(b"two")

    backend = FakeBackend({
        os.path.normcase(str(target.resolve())): make_identity(target, thumb="THUMB_A"),
        os.path.normcase(str(actual.resolve())): make_identity(actual, thumb="THUMB_B"),
    })
    verifier = AuthenticodeVerifier(backend=backend)
    assert verifier.is_trusted_secondary(str(target), str(actual)) is False


def test_secondary_identity_rejects_different_company(tmp_path):
    target = tmp_path / "a" / "same.exe"
    actual = tmp_path / "b" / "same.exe"
    target.parent.mkdir(parents=True, exist_ok=True)
    actual.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"one")
    actual.write_bytes(b"two")

    backend = FakeBackend({
        os.path.normcase(str(target.resolve())): make_identity(target, company="Vendor A"),
        os.path.normcase(str(actual.resolve())): make_identity(actual, company="Vendor B"),
    })
    verifier = AuthenticodeVerifier(backend=backend)
    assert verifier.is_trusted_secondary(str(target), str(actual)) is False


def test_secondary_identity_rejects_different_filename(tmp_path):
    target = tmp_path / "a" / "target.exe"
    actual = tmp_path / "b" / "other.exe"
    target.parent.mkdir(parents=True, exist_ok=True)
    actual.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"one")
    actual.write_bytes(b"two")

    backend = FakeBackend({
        os.path.normcase(str(target.resolve())): make_identity(target),
        os.path.normcase(str(actual.resolve())): make_identity(actual),
    })
    verifier = AuthenticodeVerifier(backend=backend)
    assert verifier.is_trusted_secondary(str(target), str(actual)) is False


def test_secondary_identity_rejects_invalid_signature(tmp_path):
    target = tmp_path / "a" / "same.exe"
    actual = tmp_path / "b" / "same.exe"
    target.parent.mkdir(parents=True, exist_ok=True)
    actual.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"one")
    actual.write_bytes(b"two")

    backend = FakeBackend({
        os.path.normcase(str(target.resolve())): make_identity(target, valid=False),
        os.path.normcase(str(actual.resolve())): make_identity(actual, valid=True),
    })
    verifier = AuthenticodeVerifier(backend=backend)
    assert verifier.is_trusted_secondary(str(target), str(actual)) is False


def test_secondary_identity_rejects_empty_signer_or_company(tmp_path):
    target = tmp_path / "a" / "same.exe"
    actual = tmp_path / "b" / "same.exe"
    target.parent.mkdir(parents=True, exist_ok=True)
    actual.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"one")
    actual.write_bytes(b"two")

    backend = FakeBackend({
        os.path.normcase(str(target.resolve())): make_identity(target, thumb=""),
        os.path.normcase(str(actual.resolve())): make_identity(actual, thumb=""),
    })
    verifier = AuthenticodeVerifier(backend=backend)
    assert verifier.is_trusted_secondary(str(target), str(actual)) is False


def test_cache_invalidates_when_file_stat_changes(tmp_path):
    target = tmp_path / "same.exe"
    target.write_bytes(b"one")
    first = make_identity(target)
    backend = FakeBackend({os.path.normcase(str(target.resolve())): first})
    verifier = AuthenticodeVerifier(backend=backend)

    assert verifier.inspect(str(target)) == first
    assert verifier.inspect(str(target)) == first
    assert len(backend.calls) == 1

    target.write_bytes(b"changed-size-content")
    second = make_identity(target)
    backend.identities[os.path.normcase(str(target.resolve()))] = second

    res = verifier.inspect(str(target))
    assert res == second
    assert len(backend.calls) == 2


@pytest.mark.skipif(sys.platform != "win32", reason="仅在 Windows 原生环境验证")
def test_native_backend_inspects_real_binaries(tmp_path):
    backend = NativeAuthenticodeBackend()

    # 1. 未签名文件
    unsigned_file = tmp_path / "dummy_unsigned.exe"
    unsigned_file.write_bytes(b"MZ dummy binary content")
    res_unsigned = backend.inspect(str(unsigned_file))
    assert res_unsigned.signature_valid is False
    assert res_unsigned.signer_thumbprint == ""

    # 2. 系统真实已签名程序 (sys.executable)
    res_py = backend.inspect(sys.executable)
    assert res_py.signature_valid is True
    assert len(res_py.signer_thumbprint) == 64
    assert res_py.company_name != ""
    assert res_py.file_name == os.path.basename(sys.executable).casefold()

    # 3. 不存在的文件
    res_missing = backend.inspect(str(tmp_path / "not_exist.exe"))
    assert res_missing.signature_valid is False
