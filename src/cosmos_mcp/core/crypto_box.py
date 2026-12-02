"""Single-source OS-bound root key vault, AES-256-GCM AEAD envelopes, declarative `TypedSecretSlot`,
and multi-pass `shred_file_securely`.

Top-level imports strictly use the Python standard library (plus internal stdlib-only `fs_tx`).
`cryptography` (`AESGCM`) is imported lazily inside functions on demand.
"""
from __future__ import annotations

import base64
import contextlib
import ctypes
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union

from cosmos_mcp.core.fs_tx import (
    apply_current_user_only_acl,
    atomic_write_json,
    atomic_write_text,
)

AEAD_ENVELOPE_VERSION = 2
AEAD_ALG_AES_GCM = "aes-256-gcm"
AEAD_ALG_STDLIB_FALLBACK = "hmac-sha256-etm-v2"

KEY_BACKEND_WIN32_DPAPI = "win32-dpapi"
KEY_BACKEND_MACOS_KEYCHAIN = "macos-keychain"
KEY_BACKEND_LOCAL_KEYFILE = "local-keyfile-0600"
MACOS_KEYCHAIN_SERVICE = "com.cosmos-mcp.vault-root"

_PREFIX_CLEAN_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
_SECRET_NAME_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")
_ENDPOINT_SECRET_SLOT_RE = re.compile(r"^[a-z0-9]{16,64}$")


def _norm_vault_prefix(prefix: str = "pc") -> str:
    cand = str(prefix or "pc").strip().lower()
    if _PREFIX_CLEAN_RE.fullmatch(cand):
        return cand
    cleaned = re.sub(r"[^a-z0-9_]+", "_", cand).strip("_")
    return cleaned[:16] if (cleaned and cleaned[0].isalpha()) else "pc"


def _env_flag_enabled(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


def _atomic_write_secret_bytes(
    path: Union[str, Path],
    data: bytes,
    *,
    mode_override: Optional[int] = 0o600,
) -> None:
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    apply_current_user_only_acl(target.parent)
    tmp_p = target.parent / f".{target.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    try:
        with open(tmp_p, "wb") as fh:
            fh.write(data)
            fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(fh.fileno())
        if mode_override is not None:
            with contextlib.suppress(OSError):
                os.chmod(tmp_p, mode_override)
        for att in range(8):
            try:
                os.replace(tmp_p, target)
                break
            except PermissionError:
                if sys.platform != "win32" or att >= 7:
                    raise
                time.sleep(0.015 * (att + 1))
        if mode_override is not None:
            with contextlib.suppress(OSError):
                os.chmod(target, mode_override)
        apply_current_user_only_acl(target)
    finally:
        if tmp_p.exists():
            with contextlib.suppress(OSError):
                tmp_p.unlink()


def _strip_readonly_attrs(path: Path) -> None:
    if sys.platform == "win32":
        with contextlib.suppress(Exception):
            ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x80)
    with contextlib.suppress(OSError):
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)


def shred_file_securely(
    path: Union[str, Path],
    *,
    passes: int = 2,
    missing_ok: bool = True,
) -> bool:
    """Strip read-only attributes, overwrite file in-place with random + zero passes, `fsync`, `truncate(0)`, & `unlink`."""
    p = Path(path)
    if not p.exists() and not p.is_symlink():
        if not missing_ok:
            raise FileNotFoundError(f"Secret file does not exist: {p}")
        return False
    if p.is_symlink() or not p.is_file():
        _strip_readonly_attrs(p)
        with contextlib.suppress(OSError):
            p.unlink(missing_ok=True)
        return not (p.exists() or p.is_symlink())

    _strip_readonly_attrs(p)
    eff_passes, chunk_cap = max(1, int(passes)), 65536
    try:
        orig_size = max(int(p.stat().st_size), 128)
        zero_chunk = b"\x00" * min(orig_size, chunk_cap)
        with p.open("r+b") as fh:
            for pass_idx in range(eff_passes):
                is_zero = pass_idx == (eff_passes - 1)
                fh.seek(0)
                rem = orig_size
                while rem > 0:
                    step = min(rem, chunk_cap)
                    fh.write(zero_chunk[:step] if is_zero else secrets.token_bytes(step))
                    rem -= step
                fh.flush()
                with contextlib.suppress(OSError):
                    os.fsync(fh.fileno())
            fh.seek(0)
            fh.truncate(0)
            fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(fh.fileno())
        p.unlink(missing_ok=True)
        return True
    except OSError:
        _strip_readonly_attrs(p)
        with contextlib.suppress(OSError):
            p.unlink(missing_ok=True)
        return not (p.exists() or p.is_symlink())


def _b64_encode(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64_decode_strict(val: Any) -> bytes:
    if not isinstance(val, str):
        raise ValueError("Expected base64 string field in AEAD envelope.")
    s = val.strip()
    if not s:
        return b""
    padded = s + ("=" * (-len(s) % 4))
    try:
        if "-" in s or "_" in s:
            return base64.urlsafe_b64decode(padded.encode("ascii"))
        return base64.b64decode(padded.encode("ascii"), validate=True)
    except Exception as exc:
        raise ValueError("Malformed base64 data in AEAD envelope.") from exc


def _win32_dpapi_call(
    is_protect: bool,
    payload_bytes: bytes,
    entropy_bytes: bytes = b"",
    description: str = "CosmosMCP-Vault",
) -> bytes:
    if sys.platform != "win32":
        raise OSError("Windows DPAPI is only available on win32")
    from ctypes import wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes, kernel32.LocalFree.restype = [wintypes.HLOCAL], wintypes.HLOCAL

    raw_in = bytes(payload_bytes)
    in_buf = ctypes.create_string_buffer(raw_in, len(raw_in))
    in_blob = _DATA_BLOB(len(raw_in), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    raw_ent = bytes(entropy_bytes) if entropy_bytes else b""
    ent_buf = ctypes.create_string_buffer(raw_ent, len(raw_ent)) if raw_ent else None
    ent_blob = _DATA_BLOB(len(raw_ent), ctypes.cast(ent_buf, ctypes.POINTER(ctypes.c_char))) if ent_buf is not None else None
    out_blob = _DATA_BLOB(0, None)

    p_blob = ctypes.POINTER(_DATA_BLOB)
    fn_label = "CryptProtectData" if is_protect else "CryptUnprotectData"
    fn = getattr(crypt32, fn_label)
    fn.argtypes = [p_blob, wintypes.LPCWSTR if is_protect else ctypes.c_void_p, p_blob, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, p_blob]
    fn.restype = wintypes.BOOL
    ok = fn(
        ctypes.byref(in_blob),
        str(description or "CosmosMCP-Vault") if is_protect else None,
        ctypes.byref(ent_blob) if ent_blob is not None else None,
        None,
        None,
        0x1,
        ctypes.byref(out_blob),
    )
    if not ok:
        err_code = ctypes.get_last_error()
        raise OSError(err_code, f"{fn_label} failed with error {err_code}")
    try:
        return ctypes.string_at(out_blob.pbData, int(out_blob.cbData)) if out_blob.cbData else b""
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, wintypes.HLOCAL))


def dpapi_protect_bytes(plain_bytes: bytes, entropy_bytes: bytes = b"", *, description: str = "CosmosMCP-Vault") -> bytes:
    """Encrypt `plain_bytes` with Windows `CryptProtectData` (`CRYPTPROTECT_UI_FORBIDDEN = 0x1`, 64-bit safe)."""
    return _win32_dpapi_call(True, plain_bytes, entropy_bytes, description=description)


def dpapi_unprotect_bytes(cipher_bytes: bytes, entropy_bytes: bytes = b"") -> bytes:
    """Decrypt `cipher_bytes` with Windows `CryptUnprotectData` (`CRYPTPROTECT_UI_FORBIDDEN = 0x1`, 64-bit safe)."""
    if sys.platform != "win32":
        raise OSError("Windows DPAPI is only available on win32")
    raw_cipher = bytes(cipher_bytes)
    if not raw_cipher:
        raise ValueError("Empty DPAPI ciphertext")
    return _win32_dpapi_call(False, raw_cipher, entropy_bytes)


_dpapi_protect_bytes = dpapi_protect_bytes
_dpapi_unprotect_bytes = dpapi_unprotect_bytes


def _stdlib_separated_ctr_xor(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    offset = 0
    counter = 0
    while offset < len(data):
        block = hmac.new(enc_key, b"cosmos-ctr:v2:" + nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        take = min(32, len(data) - offset)
        for idx in range(take):
            out[offset + idx] = data[offset + idx] ^ block[idx]
        offset += take
        counter += 1
    return bytes(out)


def _stdlib_separated_etm_mac(mac_key: bytes, aad: bytes, nonce: bytes, ct_body: bytes) -> bytes:
    mac = hmac.new(mac_key, b"cosmos-etm-mac:v2:", hashlib.sha256)
    mac.update(len(aad).to_bytes(8, "big") + aad + len(nonce).to_bytes(4, "big") + nonce + ct_body)
    return mac.digest()


def aead_encrypt_envelope(
    key_32b: bytes,
    plaintext: bytes,
    *,
    aad: bytes = b"",
    allow_stdlib_fallback: bool = False,
) -> Dict[str, Any]:
    """Encrypt `plaintext` into a v2 AEAD envelope using `AES-256-GCM` (12B random nonce)."""
    if not isinstance(key_32b, (bytes, bytearray, memoryview)):
        raise TypeError("key_32b must be bytes-like.")
    key_b, pt_b, aad_b = bytes(key_32b), bytes(plaintext), bytes(aad)
    if len(key_b) != 32:
        raise ValueError(f"AEAD key must be exactly 32 bytes (got {len(key_b)}).")

    aesgcm_cls = None
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM as _AESGCM

        aesgcm_cls = _AESGCM
    except Exception as exc:
        if not allow_stdlib_fallback:
            raise RuntimeError("Standard AES-256-GCM encryption requires the `cryptography` package.") from exc

    if aesgcm_cls is not None:
        nonce = secrets.token_bytes(12)
        raw_ct = aesgcm_cls(key_b).encrypt(nonce, pt_b, aad_b)
        return {"v": AEAD_ENVELOPE_VERSION, "alg": AEAD_ALG_AES_GCM, "nonce": _b64_encode(nonce), "ct": _b64_encode(raw_ct), "tag": raw_ct[-16:].hex()}

    enc_key = hmac.new(key_b, b"cosmos-box-enc:v2", hashlib.sha256).digest()
    mac_key = hmac.new(key_b, b"cosmos-box-mac:v2", hashlib.sha256).digest()
    nonce = secrets.token_bytes(16)
    ct_body = _stdlib_separated_ctr_xor(enc_key, nonce, pt_b)
    tag_bytes = _stdlib_separated_etm_mac(mac_key, aad_b, nonce, ct_body)
    return {"v": AEAD_ENVELOPE_VERSION, "alg": AEAD_ALG_STDLIB_FALLBACK, "nonce": _b64_encode(nonce), "ct": _b64_encode(ct_body), "tag": tag_bytes.hex()}


def aead_decrypt_envelope(
    key_32b: bytes,
    envelope: Mapping[str, Any],
    *,
    aad: bytes = b"",
    allow_stdlib_fallback: bool = True,
) -> bytes:
    """Verify authenticity and decrypt a v2 AEAD envelope; raises `ValueError` on any tampering."""
    if not isinstance(key_32b, (bytes, bytearray, memoryview)):
        raise TypeError("key_32b must be bytes-like.")
    key_b, aad_b = bytes(key_32b), bytes(aad)
    if len(key_b) != 32:
        raise ValueError(f"AEAD key must be exactly 32 bytes (got {len(key_b)}).")
    if not isinstance(envelope, Mapping):
        raise ValueError("AEAD envelope must be a mapping.")
    try:
        ver = int(envelope.get("v") or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid AEAD envelope version.") from exc
    if ver != AEAD_ENVELOPE_VERSION:
        raise ValueError(f"Unsupported AEAD envelope version: {ver}")

    alg = str(envelope.get("alg") or "").strip()
    if alg == AEAD_ALG_AES_GCM:
        nonce, raw_ct = _b64_decode_strict(envelope.get("nonce")), _b64_decode_strict(envelope.get("ct"))
        if len(nonce) != 12 or len(raw_ct) < 16:
            raise ValueError("Invalid AES-256-GCM nonce or ciphertext length.")
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except Exception as exc:
            raise RuntimeError("Decrypting `aes-256-gcm` envelope requires the `cryptography` package.") from exc
        try:
            plain = AESGCM(key_b).decrypt(nonce, raw_ct, aad_b)
        except Exception as exc:
            raise ValueError("AEAD authentication failed: ciphertext or AAD tampered.") from exc
        if envelope.get("tag") is not None and not hmac.compare_digest(str(envelope.get("tag") or "").strip().lower(), raw_ct[-16:].hex()):
            raise ValueError("AEAD authentication tag mismatch.")
        return plain

    if alg == AEAD_ALG_STDLIB_FALLBACK:
        if not allow_stdlib_fallback:
            raise ValueError("Stdlib fallback AEAD decryption is disabled.")
        nonce, ct_body = _b64_decode_strict(envelope.get("nonce")), _b64_decode_strict(envelope.get("ct"))
        tag_hex = str(envelope.get("tag") or "").strip().lower()
        if len(nonce) != 16 or len(tag_hex) != 64:
            raise ValueError("Invalid stdlib AEAD fallback nonce or 32-byte tag.")
        try:
            got_tag = bytes.fromhex(tag_hex)
        except ValueError as exc:
            raise ValueError("Malformed hex authentication tag in AEAD envelope.") from exc
        mac_key = hmac.new(key_b, b"cosmos-box-mac:v2", hashlib.sha256).digest()
        if not hmac.compare_digest(got_tag, _stdlib_separated_etm_mac(mac_key, aad_b, nonce, ct_body)):
            raise ValueError("AEAD authentication tag mismatch.")
        enc_key = hmac.new(key_b, b"cosmos-box-enc:v2", hashlib.sha256).digest()
        return _stdlib_separated_ctr_xor(enc_key, nonce, ct_body)

    raise ValueError(f"Unsupported AEAD envelope algorithm: {alg!r}")


def vault_salt_path(state_root: Union[str, Path]) -> Path:
    return Path(state_root).expanduser().resolve() / "secrets" / "vault_salt.bin"


def vault_root_dpapi_path(state_root: Union[str, Path], prefix: str = "pc") -> Path:
    eff_p = _norm_vault_prefix(prefix)
    return Path(state_root).expanduser().resolve() / "secrets" / (f"vault_root_{eff_p}.dpapi" if eff_p != "pc" else "vault_root.dpapi")


def local_vault_key_path(state_root: Union[str, Path], prefix: str = "pc") -> Path:
    eff_p = _norm_vault_prefix(prefix)
    return Path(state_root).expanduser().resolve() / "secrets" / (f"local_vault_{eff_p}.key" if eff_p != "pc" else "local_vault.key")


def _load_or_create_vault_salt(state_root: Path) -> bytes:
    salt_p = vault_salt_path(state_root)
    if salt_p.is_file():
        with contextlib.suppress(OSError):
            raw = salt_p.read_bytes()
            if len(raw) == 16:
                return raw
    salt = secrets.token_bytes(16)
    _atomic_write_secret_bytes(salt_p, salt)
    return salt


def _try_load_or_create_macos_keychain_root_key(state_root: Path, eff_prefix: str) -> Optional[bytes]:
    norm_root = os.path.normcase(str(state_root.resolve()))
    acct = f"{eff_prefix}-{hashlib.sha256(norm_root.encode('utf-8')).hexdigest()[:16]}"

    def _run_sec(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/usr/bin/security", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
        )

    try:
        proc_find = _run_sec("find-generic-password", "-a", acct, "-s", MACOS_KEYCHAIN_SERVICE, "-w")
        if proc_find.returncode == 0:
            raw_hex = (proc_find.stdout or "").strip()
            if len(raw_hex) == 64:
                return bytes.fromhex(raw_hex)
    except Exception:
        return None

    fresh_key = secrets.token_bytes(32)
    try:
        proc_add = _run_sec("add-generic-password", "-U", "-a", acct, "-s", MACOS_KEYCHAIN_SERVICE, "-w", fresh_key.hex())
        return fresh_key if proc_add.returncode == 0 else None
    except Exception:
        return None


def _read_existing_keyfile_32b(key_p: Path) -> Optional[bytes]:
    if not key_p.is_file():
        return None
    with contextlib.suppress(Exception):
        kb = key_p.read_bytes()
        if len(kb) == 32:
            return kb
        txt = kb.decode("ascii", errors="ignore").strip()
        if len(txt) >= 64:
            return bytes.fromhex(txt[:64])
    return None


def load_or_create_vault_root_key(
    state_root: Union[str, Path],
    prefix: str = "pc",
    *,
    force_stdlib_only: bool = False,
) -> Tuple[bytes, str]:
    """Load or create an independent 32-byte `vault_root_key` bound to OS credential storage when available."""
    st_root = Path(state_root).expanduser().resolve()
    eff_p = _norm_vault_prefix(prefix)
    sec_dir = st_root / "secrets"
    sec_dir.mkdir(parents=True, exist_ok=True)
    apply_current_user_only_acl(sec_dir)

    if sys.platform == "win32" and not force_stdlib_only:
        with contextlib.suppress(Exception):
            salt_b = _load_or_create_vault_salt(st_root)
            dpapi_ent = b"cosmos-mcp:vault-root:v2:" + eff_p.encode("utf-8") + b":" + salt_b
            dpapi_p = vault_root_dpapi_path(st_root, eff_p)
            if dpapi_p.is_file():
                raw_b = dpapi_p.read_bytes()
                ct_b = raw_b
                if raw_b.lstrip().startswith(b"{"):
                    parsed = json.loads(raw_b.decode("utf-8"))
                    if isinstance(parsed, Mapping) and parsed.get("ct"):
                        ct_b = _b64_decode_strict(str(parsed["ct"]))
                unprotected = dpapi_unprotect_bytes(ct_b, dpapi_ent)
                if len(unprotected) == 32:
                    return unprotected, KEY_BACKEND_WIN32_DPAPI

            fresh_root = secrets.token_bytes(32)
            ct_fresh = dpapi_protect_bytes(fresh_root, dpapi_ent, description="CosmosMCP-VaultRoot")
            atomic_write_json(dpapi_p, {"v": 2, "alg": KEY_BACKEND_WIN32_DPAPI, "prefix": eff_p, "ct": _b64_encode(ct_fresh)}, mode_override=0o600)
            apply_current_user_only_acl(dpapi_p)
            return fresh_root, KEY_BACKEND_WIN32_DPAPI

    if (
        sys.platform == "darwin"
        and not force_stdlib_only
        and not os.environ.get("PYTEST_CURRENT_TEST")
        and not _env_flag_enabled("COSMOS_DISABLE_KEYCHAIN")
    ):
        kc_key = _try_load_or_create_macos_keychain_root_key(st_root, eff_p)
        if kc_key is not None and len(kc_key) == 32:
            return kc_key, KEY_BACKEND_MACOS_KEYCHAIN

    key_p = local_vault_key_path(st_root, eff_p)
    existing_k = _read_existing_keyfile_32b(key_p)
    if existing_k is not None:
        with contextlib.suppress(OSError):
            os.chmod(key_p, 0o600)
        apply_current_user_only_acl(key_p)
        return existing_k, KEY_BACKEND_LOCAL_KEYFILE

    fresh_local = secrets.token_bytes(32)
    atomic_write_text(key_p, fresh_local.hex() + "\n", mode_override=0o600)
    apply_current_user_only_acl(key_p)
    return fresh_local, KEY_BACKEND_LOCAL_KEYFILE


def _parse_secret_stem_and_ext(name: str) -> Tuple[str, str, bool]:
    clean_raw = str(name or "").strip()
    if not clean_raw or "/" in clean_raw or "\\" in clean_raw or ".." in clean_raw:
        raise ValueError(f"Invalid secret name: {name!r}")
    if clean_raw.endswith(".vault.json"):
        clean_raw = clean_raw[: -len(".vault.json")]
    if not _SECRET_NAME_SAFE_RE.fullmatch(clean_raw):
        raise ValueError(f"Invalid secret name characters: {name!r}")
    p_obj = Path(clean_raw)
    has_ext = p_obj.suffix.lower() in (".txt", ".key", ".json", ".bin", ".enc", ".dpapi")
    return (p_obj.stem if has_ext else clean_raw), (p_obj.suffix if has_ext else ".txt"), has_ext


def _file_stat_sig(path: Optional[Path]) -> Tuple[int, int]:
    if path is None:
        return (0, -1)
    try:
        st = path.stat()
        return (int(getattr(st, "st_mtime_ns", 0)), int(st.st_size))
    except OSError:
        return (0, -1)


class TypedSecretSlot:
    """Declarative named secret slot unifying prefix-scoped paths, v2 AES-256-GCM sealing,
    seamless legacy plaintext upgrade, 0600/ACL atomic writes, stat-verified caching, and secure shredding.
    """

    def __init__(
        self,
        name: str,
        *,
        seal_at_rest: bool = True,
        legacy_filenames: Tuple[str, ...] = (),
        normalizer: Callable[[str], str] = str.strip,
        validator: Optional[Callable[[str], bool]] = None,
        vault_ext: str = ".vault.json",
        dpapi_vault_ext: str = "",
        upgrade_plaintext: Optional[bool] = None,
    ) -> None:
        self.name = name
        self._base_stem, self._ext_sfx, self._has_ext = _parse_secret_stem_and_ext(name)
        self.seal_at_rest = bool(seal_at_rest)
        self.legacy_filenames = tuple(legacy_filenames)
        self.normalizer = normalizer
        self.validator = validator
        self.vault_ext = vault_ext
        self.dpapi_vault_ext = dpapi_vault_ext
        self._upgrade_plaintext = self.seal_at_rest if upgrade_plaintext is None else bool(upgrade_plaintext)
        self._lock = threading.Lock()
        self._cache: Dict[str, Tuple[Tuple[Tuple[int, int], ...], str]] = {}

    def _ctx(self, state_root: Union[str, Path], prefix: str = "pc") -> Tuple[Path, str, str]:
        st_root = Path(state_root).expanduser().resolve()
        eff_p = _norm_vault_prefix(prefix)
        stem = f"{self._base_stem}_{eff_p}" if (eff_p != "pc" and not self._base_stem.endswith(f"_{eff_p}")) else self._base_stem
        return st_root, eff_p, stem

    def scoped_stem(self, prefix: str = "pc") -> str:
        eff_p = _norm_vault_prefix(prefix)
        return f"{self._base_stem}_{eff_p}" if (eff_p != "pc" and not self._base_stem.endswith(f"_{eff_p}")) else self._base_stem

    def vault_path(self, state_root: Union[str, Path], prefix: str = "pc") -> Path:
        st_root, _, stem = self._ctx(state_root, prefix)
        return st_root / "secrets" / f"{stem}{self.vault_ext}"

    def dpapi_path(self, state_root: Union[str, Path], prefix: str = "pc") -> Optional[Path]:
        if not self.dpapi_vault_ext:
            return None
        st_root, _, stem = self._ctx(state_root, prefix)
        return st_root / "secrets" / f"{stem}{self.dpapi_vault_ext}"

    def plaintext_path(self, state_root: Union[str, Path], prefix: str = "pc") -> Path:
        st_root, _, stem = self._ctx(state_root, prefix)
        return st_root / "secrets" / f"{stem}{self._ext_sfx}"

    def legacy_paths(self, state_root: Union[str, Path], prefix: str = "pc") -> Tuple[Path, ...]:
        st_root, eff_p, stem = self._ctx(state_root, prefix)
        sec_dir = st_root / "secrets"
        cands: List[Path] = []
        if not self.seal_at_rest or self._upgrade_plaintext:
            cands.append(sec_dir / f"{stem}{self._ext_sfx}")
            if not self._has_ext:
                cands.append(sec_dir / stem)
        for raw_fn in self.legacy_filenames:
            p = sec_dir / (raw_fn.format(prefix=eff_p, stem=stem) if "{" in raw_fn else raw_fn)
            if p not in cands:
                cands.append(p)
        return tuple(cands)

    def path(self, state_root: Union[str, Path], prefix: str = "pc") -> Path:
        if not self.seal_at_rest:
            return self.plaintext_path(state_root, prefix)
        dp = self.dpapi_path(state_root, prefix)
        if dp is not None and sys.platform == "win32" and dp.is_file():
            return dp
        vp = self.vault_path(state_root, prefix)
        return vp if vp.is_file() else self.plaintext_path(state_root, prefix)

    def exists(self, state_root: Union[str, Path], prefix: str = "pc") -> bool:
        dp = self.dpapi_path(state_root, prefix)
        return bool((dp is not None and dp.is_file()) or self.vault_path(state_root, prefix).is_file() or any(lp.is_file() for lp in self.legacy_paths(state_root, prefix)))

    def _cache_key_and_sig(self, st_root: Path, eff_p: str) -> Tuple[str, Tuple[Tuple[int, int], ...]]:
        ck = f"{os.path.normcase(str(st_root))}|{eff_p}"
        watched = (self.dpapi_path(st_root, eff_p), self.vault_path(st_root, eff_p), *self.legacy_paths(st_root, eff_p))
        return ck, tuple(_file_stat_sig(p) for p in watched)

    def _store_cache(self, st_root: Path, eff_p: str, val: str) -> None:
        ck, sig = self._cache_key_and_sig(st_root, eff_p)
        with self._lock:
            self._cache[ck] = (sig, val)

    def _unseal_envelope_file(self, st_root: Path, eff_p: str, file_p: Path) -> Optional[str]:
        raw_b = file_p.read_bytes()
        if not raw_b.lstrip().startswith(b"{"):
            if file_p.suffix.lower() == ".dpapi":
                return None
            raise ValueError(f"Malformed vault JSON in {file_p.name}.")
        try:
            raw_doc = json.loads(raw_b.decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"Malformed vault JSON in {file_p.name}.") from exc
        if not isinstance(raw_doc, Mapping):
            raise ValueError(f"Invalid vault envelope object in {file_p.name}.")
        try:
            ver = int(raw_doc.get("v") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid AEAD envelope version.") from exc
        if self.dpapi_vault_ext and (ver < AEAD_ENVELOPE_VERSION or str(raw_doc.get("alg") or "") == KEY_BACKEND_WIN32_DPAPI):
            return None
        use_stdlib_key = raw_doc.get("key_backend") == KEY_BACKEND_LOCAL_KEYFILE
        root_key, _ = load_or_create_vault_root_key(st_root, prefix=eff_p, force_stdlib_only=use_stdlib_key)
        aad_str = f"cosmos-secret-vault:v2:{eff_p}:{file_p.name}" if ("secret_name" in raw_doc or file_p.name.endswith(".vault.json")) else f"cosmos-vault-v2:{eff_p}"
        return self.normalizer(aead_decrypt_envelope(root_key, raw_doc, aad=aad_str.encode("utf-8")).decode("utf-8"))

    def load_v2_or_none(self, state_root: Union[str, Path], prefix: str = "pc") -> Optional[str]:
        st_root, eff_p, _ = self._ctx(state_root, prefix)
        ck, sig = self._cache_key_and_sig(st_root, eff_p)
        if all(sz == -1 for _, sz in sig):
            with self._lock:
                self._cache.pop(ck, None)
            return "" if not self.dpapi_vault_ext else None
        with self._lock:
            hit = self._cache.get(ck)
            if hit is not None and hit[0] == sig:
                return hit[1]

        dp = self.dpapi_path(st_root, eff_p)
        vault_cands = ([dp] if (dp is not None and sys.platform == "win32") else []) + [self.vault_path(st_root, eff_p)]
        for cand_p in vault_cands:
            if not cand_p.is_file():
                continue
            unsealed = self._unseal_envelope_file(st_root, eff_p, cand_p)
            if unsealed is None:
                continue
            clean = unsealed if (self.validator is None or self.validator(unsealed)) else ""
            self._store_cache(st_root, eff_p, clean)
            return clean
        return None

    def load(self, state_root: Union[str, Path], prefix: str = "pc") -> str:
        st_root, eff_p, _ = self._ctx(state_root, prefix)
        v2_val = self.load_v2_or_none(st_root, eff_p)
        if v2_val is not None:
            return v2_val

        for cand_p in self.legacy_paths(st_root, eff_p):
            if not cand_p.is_file():
                continue
            with contextlib.suppress(OSError):
                clean = self.normalizer(cand_p.read_text(encoding="utf-8", errors="replace"))
                if clean and (self.validator is None or self.validator(clean)):
                    if self.seal_at_rest and self._upgrade_plaintext:
                        with contextlib.suppress(Exception):
                            self.save_envelope(st_root, clean, prefix=eff_p)
                            return clean
                    self._store_cache(st_root, eff_p, clean)
                    return clean

        self._store_cache(st_root, eff_p, "")
        return ""

    def save_envelope(
        self,
        state_root: Union[str, Path],
        value: str,
        prefix: str = "pc",
        *,
        force_stdlib_only: bool = False,
        target_path: Optional[Path] = None,
        allow_empty: bool = False,
    ) -> Path:
        clean = self.normalizer(str(value if value is not None else ""))
        if (not allow_empty and not clean) or (self.validator is not None and not self.validator(clean)):
            raise ValueError(f"Invalid or empty secret value for slot {self.name!r}")
        st_root, eff_p, stem = self._ctx(state_root, prefix)

        if not self.seal_at_rest:
            out_plain = Path(target_path) if target_path is not None else self.plaintext_path(st_root, eff_p)
            out_plain.parent.mkdir(parents=True, exist_ok=True)
            apply_current_user_only_acl(out_plain.parent)
            atomic_write_text(out_plain, clean + "\n", mode_override=0o600)
            apply_current_user_only_acl(out_plain)
            self._store_cache(st_root, eff_p, clean)
            return out_plain

        sec_dir = st_root / "secrets"
        sec_dir.mkdir(parents=True, exist_ok=True)
        apply_current_user_only_acl(sec_dir)

        root_key, backend = load_or_create_vault_root_key(st_root, prefix=eff_p, force_stdlib_only=force_stdlib_only)
        dp, vp = self.dpapi_path(st_root, eff_p), self.vault_path(st_root, eff_p)
        if target_path is not None:
            out_p = Path(target_path)
        elif dp is not None and backend == KEY_BACKEND_WIN32_DPAPI and not force_stdlib_only:
            out_p = dp
        else:
            out_p = vp

        aad_b = f"cosmos-secret-vault:v2:{eff_p}:{out_p.name}".encode("utf-8")
        env_doc = aead_encrypt_envelope(root_key, clean.encode("utf-8"), aad=aad_b, allow_stdlib_fallback=force_stdlib_only)
        env_doc["key_backend"] = backend
        env_doc["secret_name"] = stem
        atomic_write_json(out_p, env_doc, mode_override=0o600)
        apply_current_user_only_acl(out_p)

        if target_path is None and dp is not None:
            if out_p == dp and vp.exists():
                shred_file_securely(vp, missing_ok=True)
            elif out_p == vp and force_stdlib_only and dp.exists():
                shred_file_securely(dp, missing_ok=True)

        for lp in self.legacy_paths(st_root, eff_p):
            if lp != out_p and (lp.exists() or lp.is_symlink()):
                shred_file_securely(lp, missing_ok=True)

        self._store_cache(st_root, eff_p, clean)
        return out_p

    def save(self, state_root: Union[str, Path], value: str, prefix: str = "pc", *, force_stdlib_only: bool = False) -> str:
        self.save_envelope(state_root, value, prefix=prefix, force_stdlib_only=force_stdlib_only)
        return self.normalizer(str(value or ""))

    def get_or_create(
        self,
        state_root: Union[str, Path],
        prefix: str = "pc",
        *,
        generator: Optional[Callable[[], str]] = None,
        min_length: int = 1,
    ) -> str:
        with contextlib.suppress(OSError, ValueError):
            existing = self.load(state_root, prefix=prefix)
            if existing and len(existing) >= min_length:
                return existing
        return self.save(state_root, (generator or (lambda: secrets.token_hex(32)))(), prefix=prefix)

    def shred(self, state_root: Union[str, Path], prefix: str = "pc", *, purge_trash_pattern: str = "") -> bool:
        st_root, eff_p, _ = self._ctx(state_root, prefix)
        ck = f"{os.path.normcase(str(st_root))}|{eff_p}"
        with self._lock:
            self._cache.pop(ck, None)

        targets: List[Path] = []
        dp = self.dpapi_path(st_root, eff_p)
        if dp is not None:
            targets.append(dp)
        targets.append(self.vault_path(st_root, eff_p))
        p_plain = self.plaintext_path(st_root, eff_p)
        if p_plain not in targets and (not self.seal_at_rest or self._upgrade_plaintext):
            targets.append(p_plain)
        for lp in self.legacy_paths(st_root, eff_p):
            if lp not in targets:
                targets.append(lp)

        shredded = any([shred_file_securely(tp, missing_ok=True) for tp in targets])
        if purge_trash_pattern:
            for sub in (".undo_history", "trash", ".trash"):
                v_dir = st_root / sub
                if v_dir.is_dir():
                    for cand in list(v_dir.rglob(purge_trash_pattern)):
                        if cand.is_file() or cand.is_symlink():
                            shred_file_securely(cand, missing_ok=True)
        return shredded


def secret_vault_json_path(state_root: Union[str, Path], name: str, prefix: str = "pc") -> Path:
    return TypedSecretSlot(name, upgrade_plaintext=False).vault_path(state_root, prefix)


def seal_secret_value(
    state_root: Union[str, Path],
    name: str,
    plaintext_str: str,
    prefix: str = "pc",
    *,
    force_stdlib_only: bool = False,
) -> Path:
    """Seal `plaintext_str` into `secrets/<name>.vault.json` using `vault_root_key` + `AES-256-GCM` + filename AAD."""
    return TypedSecretSlot(name, normalizer=str, upgrade_plaintext=False).save_envelope(
        state_root, str(plaintext_str), prefix=prefix, force_stdlib_only=force_stdlib_only, allow_empty=True
    )


def unseal_secret_value(state_root: Union[str, Path], name: str, prefix: str = "pc") -> str:
    """Read and decrypt `secrets/<name>.vault.json` first; fall back to legacy plaintext file if `.vault.json` is absent."""
    slot = TypedSecretSlot(name, normalizer=str, upgrade_plaintext=True)
    if slot.vault_path(state_root, prefix).is_file():
        val = slot.load_v2_or_none(state_root, prefix)
        return val if val is not None else ""
    for cand_p in slot.legacy_paths(state_root, prefix):
        if cand_p.is_file():
            with contextlib.suppress(OSError):
                return cand_p.read_text(encoding="utf-8", errors="replace").strip()
    return ""


def _normalize_bearer_token(raw: str) -> str:
    s = (raw or "").strip().strip("\"'")
    return s[7:].strip() if s.lower().startswith("bearer ") else s


CONNECTION_PASSWORD_SLOT = TypedSecretSlot(
    "connection",
    seal_at_rest=True,
    vault_ext=".enc",
    dpapi_vault_ext=".dpapi",
    upgrade_plaintext=False,
    validator=lambda s: bool(s and not s.startswith("(")),
)
ENDPOINT_SECRET_SLOT = TypedSecretSlot(
    "endpoint_secret",
    seal_at_rest=True,
    normalizer=lambda s: s.strip().lower(),
    validator=lambda s: bool(_ENDPOINT_SECRET_SLOT_RE.fullmatch(s)),
)
CLOUDFLARE_API_TOKEN_SLOT = TypedSecretSlot(
    "cloudflare_api_token",
    seal_at_rest=True,
    normalizer=_normalize_bearer_token,
)
WORKERS_TUNNEL_SECRET_SLOT = TypedSecretSlot("workers_tunnel_secret", seal_at_rest=True)
VPS_NODE_SECRET_SLOT = TypedSecretSlot("vps_node_secret", seal_at_rest=False)


__all__ = [
    "AEAD_ALG_AES_GCM",
    "AEAD_ALG_STDLIB_FALLBACK",
    "AEAD_ENVELOPE_VERSION",
    "CLOUDFLARE_API_TOKEN_SLOT",
    "CONNECTION_PASSWORD_SLOT",
    "ENDPOINT_SECRET_SLOT",
    "KEY_BACKEND_LOCAL_KEYFILE",
    "KEY_BACKEND_MACOS_KEYCHAIN",
    "KEY_BACKEND_WIN32_DPAPI",
    "MACOS_KEYCHAIN_SERVICE",
    "TypedSecretSlot",
    "VPS_NODE_SECRET_SLOT",
    "WORKERS_TUNNEL_SECRET_SLOT",
    "_atomic_write_secret_bytes",
    "_dpapi_protect_bytes",
    "_dpapi_unprotect_bytes",
    "aead_decrypt_envelope",
    "aead_encrypt_envelope",
    "dpapi_protect_bytes",
    "dpapi_unprotect_bytes",
    "load_or_create_vault_root_key",
    "local_vault_key_path",
    "seal_secret_value",
    "secret_vault_json_path",
    "shred_file_securely",
    "unseal_secret_value",
    "vault_root_dpapi_path",
    "vault_salt_path",
]
