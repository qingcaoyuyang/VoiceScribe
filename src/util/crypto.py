"""对称加密与主密钥管理（T-121，S3；S6 复用于声纹向量）。

主密钥来源优先级：
  1. macOS 钥匙串（平台原生，密钥不落在数据目录里 —— 备份 data/ 不会带走解密能力）；
  2. data/.keyfile（权限 600）—— 容器 / 非 macOS 的回退。

算法 AES-256-GCM，密文布局 = 12B nonce ‖ ciphertext（GCM 自带认证标签，
被篡改时 decrypt 直接抛错，不需要额外 HMAC）。

硬约定：主密钥只存在于钥匙串或 .keyfile，**绝不入库、绝不进日志**
（DB 里只有密文，TC-131「明文不进库」靠这一点成立）。
"""

from __future__ import annotations

import base64
import os
import platform
import secrets
import subprocess
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from src.logging_setup import get_logger

log = get_logger(__name__)

KEYCHAIN_SERVICE = "VoiceScribe"
KEYCHAIN_ACCOUNT = "master-key"
KEYFILE_NAME = ".keyfile"
KEY_LEN = 32
NONCE_LEN = 12
_TIMEOUT_SEC = 5


class CryptoError(RuntimeError):
    """密钥不可用或密文损坏。"""


# ---------------- 钥匙串（macOS 平台原生，零依赖）----------------


def _keychain_available() -> bool:
    return platform.system() == "Darwin"


def _keychain_get() -> bytes | None:
    if not _keychain_available():
        return None
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", KEYCHAIN_ACCOUNT, "-w"],
            capture_output=True, text=True, timeout=_TIMEOUT_SEC, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    try:
        key = base64.b64decode(r.stdout.strip())
    except (ValueError, TypeError):
        return None
    return key if len(key) == KEY_LEN else None


def _keychain_put(key: bytes) -> bool:
    if not _keychain_available():
        return False
    # ponytail: -w 把密钥放进 argv，进程列表里可见。本机单用户桌面工具的取舍：
    # 换来「密钥不进数据目录」。要彻底消除，改为写入时提示交互输入（非交互场景做不到）。
    try:
        r = subprocess.run(
            ["security", "add-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", KEYCHAIN_ACCOUNT, "-w", base64.b64encode(key).decode("ascii"), "-U"],
            capture_output=True, text=True, timeout=_TIMEOUT_SEC, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


# ---------------- 密钥文件回退 ----------------


def _file_get(path: Path) -> bytes | None:
    try:
        raw = path.read_bytes().strip()
    except OSError:
        return None
    try:
        key = base64.b64decode(raw)
    except (ValueError, TypeError):
        log.warning("密钥文件格式异常，将重新生成：%s", path.name)
        return None
    return key if len(key) == KEY_LEN else None


def _file_put(path: Path, key: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # O_CREAT|0o600：文件一诞生就是私有权限，不存在「先写后 chmod」的窗口
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(base64.b64encode(key))
    os.chmod(path, 0o600)


# ---------------- 对外入口 ----------------


def key_status(data_dir: Path | str) -> str:
    """主密钥来源（**不生成、不读取内容**）：'keychain' | 'file' | 'missing'。

    给诊断包用：只回答「钥匙在哪」，绝不回答「钥匙是什么」。与 SecretBox.key() 的区别是
    没有任何副作用 —— 诊断不该顺手把密钥造出来（那会让「密钥是否还在」这个判断失真）。
    """

    if _keychain_get() is not None:
        return "keychain"
    if _file_get(Path(data_dir) / KEYFILE_NAME) is not None:
        return "file"
    return "missing"


class SecretBox:
    """一个数据目录对应一把主密钥；密钥在实例内缓存（避免每次调用都 spawn security）。"""

    def __init__(self, data_dir: Path, *, use_keychain: bool = True) -> None:
        self.data_dir = Path(data_dir)
        self.use_keychain = use_keychain
        self._key: bytes | None = None
        self._backend = ""

    # -- 密钥
    def key(self) -> bytes:
        if self._key is None:
            self._key = self._load()
        return self._key

    @property
    def backend(self) -> str:
        """主密钥来源（'keychain' | 'file'），供健康检查/诊断展示，不含密钥本身。"""

        if not self._backend:
            self.key()
        return self._backend

    def _load(self) -> bytes:
        if self.use_keychain:
            k = _keychain_get()
            if k is not None:
                self._backend = "keychain"
                return k
        path = self.data_dir / KEYFILE_NAME
        k = _file_get(path)
        if k is not None:
            self._backend = "file"
            return k
        k = secrets.token_bytes(KEY_LEN)
        if self.use_keychain and _keychain_put(k):
            self._backend = "keychain"
            log.info("已生成主密钥并写入 macOS 钥匙串（service=%s）", KEYCHAIN_SERVICE)
        else:
            _file_put(path, k)
            self._backend = "file"
            log.info("已生成主密钥并写入 %s（权限 600）", path.name)
        return k

    # -- 加解密
    def encrypt(self, plaintext: str) -> bytes:
        nonce = secrets.token_bytes(NONCE_LEN)
        ct = AESGCM(self.key()).encrypt(nonce, plaintext.encode("utf-8"), None)
        return nonce + ct

    def decrypt(self, blob: bytes | None) -> str:
        if not blob:
            return ""
        if len(blob) <= NONCE_LEN:
            raise CryptoError("密文过短，无法解密")
        try:
            return AESGCM(self.key()).decrypt(
                blob[:NONCE_LEN], blob[NONCE_LEN:], None
            ).decode("utf-8")
        except Exception as exc:
            raise CryptoError("密文解密失败（主密钥已更换或数据被改动）") from exc

    def decrypt_or_empty(self, blob: bytes | None) -> str:
        """解密失败不抛（用于历史遗留/损坏数据），只记一条警告。"""

        try:
            return self.decrypt(blob)
        except CryptoError as exc:
            log.warning("密文解密失败，按未配置处理：%s", exc)
            return ""

    # -- 二进制加解密（S6：声纹向量是 bytes，不是文本，走另一对避免 utf-8 编解码）
    def encrypt_bytes(self, payload: bytes) -> bytes:
        nonce = secrets.token_bytes(NONCE_LEN)
        return nonce + AESGCM(self.key()).encrypt(nonce, payload, None)

    def decrypt_bytes(self, blob: bytes) -> bytes:
        if len(blob) <= NONCE_LEN:
            raise CryptoError("密文过短，无法解密")
        try:
            return AESGCM(self.key()).decrypt(blob[:NONCE_LEN], blob[NONCE_LEN:], None)
        except Exception as exc:
            raise CryptoError("密文解密失败（主密钥已更换或数据被改动）") from exc


_boxes: dict[str, SecretBox] = {}


def get_box(
    data_dir: Path | str, *, use_keychain: bool = True, prefer_file: bool = False
) -> SecretBox:
    """进程级缓存（同目录同一把密钥、同一次钥匙串查询）。"""

    key = str(Path(data_dir).resolve())
    box = _boxes.get(key)
    if box is None:
        if prefer_file:
            # 恢复备份时「包内 .keyfile」才是事实源；当前机器的钥匙串可能属于另一套数据。
            box = SecretBox(Path(data_dir), use_keychain=False)
        else:
            box = SecretBox(Path(data_dir), use_keychain=use_keychain)
        _boxes[key] = box
    return box


def reset_cache() -> None:
    """测试用：清空进程级缓存（换临时目录时避免串用旧密钥）。"""

    _boxes.clear()
