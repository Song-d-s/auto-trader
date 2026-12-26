"""macOS Keychain storage for trading keys (service com.autotrader.keys).

Secrets are never printed, placed in process argv, or returned by CLI status
commands. Reads, writes, updates and deletes call native Security.framework
(`SecItem*`) APIs in-process instead of shelling out to `/usr/bin/security`.
New items get macOS's default creator-only ACL (never `-T /usr/bin/security` or
`-A`), so the generic `security` CLI is not silently trusted to dump secrets.
Items use `WhenUnlockedThisDeviceOnly` (unlocked session required, no iCloud
sync), reads are non-interactive (`kSecUseAuthenticationUIFail`) so background
loops never hang on modal prompts, and overwrites delete + re-create items to
strip any legacy ACL. Only legacy-item cleanup falls back to `security
delete-generic-password` (deletion only, never secret retrieval, never in argv).
"""
import ctypes
import functools
import json
import os
import re
import subprocess
import sys

SERVICE = "com.autotrader.keys"
SECURITY_BIN = "/usr/bin/security"
_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,60}$")

_ERR_SEC_DUPLICATE_ITEM = -25299
_ERR_SEC_ITEM_NOT_FOUND = -25300
_CF_UTF8 = 0x08000100

_NATIVE = None

KEY_SPECS = {
    "PM_SESSION_PRIVATE_KEY": {
        "group": "Polymarket",
        "label": "CLOB Session Private Key",
        "secret": True,
        "kind": "evm_key",
        "tip": "CLOB-scoped session key (no withdrawals). Master EOA key is NEVER accepted or stored.",
    },
    "PM_DEPOSIT_WALLET_ADDRESS": {
        "group": "Polymarket",
        "label": "Deposit Wallet Address",
        "secret": False,
        "kind": "address",
        "tip": "Public Deposit Wallet (or Safe) address paired with the session key.",
    },
    "HL_AGENT_PRIVATE_KEY": {
        "group": "Hyperliquid",
        "label": "API / Agent Private Key",
        "secret": True,
        "kind": "evm_key",
        "tip": "Used for testnet orders only when data/hl_testnet_agent.json is absent. Loop hard-refuses mainnet URLs.",
    },
    "HL_MASTER_ADDRESS": {
        "group": "Hyperliquid",
        "label": "Master Public Address",
        "secret": False,
        "kind": "address",
        "tip": "Public wallet address for balance/account reads.",
    },
    "DYDX_PRIVATE_KEY": {
        "group": "dYdX Chain",
        "label": "Wallet Private Key (hex)",
        "secret": True,
        "kind": "evm_key",
        "tip": "Reserved for future live opt-in. Paper sleeves need no key.",
    },
    "ASTER_API_KEY": {
        "group": "Aster",
        "label": "API Key",
        "secret": True,
        "kind": "masked",
        "tip": "Reserved for future live opt-in. Paper sleeves need no key.",
    },
    "ASTER_API_SECRET": {
        "group": "Aster",
        "label": "API Secret",
        "secret": True,
        "kind": "masked",
        "tip": "Reserved for future live opt-in. Paper sleeves need no key.",
    },
    "LIGHTER_API_PRIVATE_KEY": {
        "group": "Lighter",
        "label": "API Private Key",
        "secret": True,
        "kind": "evm_key",
        "tip": "Reserved for future live opt-in. Paper sleeves need no key.",
    },
}


def is_available():
    return sys.platform == "darwin" and os.path.exists(SECURITY_BIN) and _native() is not None


def _native():
    global _NATIVE
    if _NATIVE is not None:
        return _NATIVE or None
    if sys.platform != "darwin":
        _NATIVE = False
        return None
    try:
        sec = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        vp = ctypes.c_void_p

        def sym(lib, name):
            return vp.in_dll(lib, name).value

        cf.CFStringCreateWithCString.argtypes = [vp, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = vp
        cf.CFDataCreate.argtypes = [vp, vp, ctypes.c_long]
        cf.CFDataCreate.restype = vp
        cf.CFDataGetBytePtr.argtypes = [vp]
        cf.CFDataGetBytePtr.restype = vp
        cf.CFDataGetLength.argtypes = [vp]
        cf.CFDataGetLength.restype = ctypes.c_long
        cf.CFDictionaryCreate.argtypes = [vp, vp, vp, ctypes.c_long, vp, vp]
        cf.CFDictionaryCreate.restype = vp
        cf.CFRelease.argtypes = [vp]
        cf.CFRelease.restype = None

        for fn, args in [
            ("SecItemAdd", [vp, vp]),
            ("SecItemCopyMatching", [vp, vp]),
            ("SecItemDelete", [vp]),
        ]:
            getattr(sec, fn).argtypes = args
            getattr(sec, fn).restype = ctypes.c_int32

        keys_cb = vp.in_dll(cf, "kCFTypeDictionaryKeyCallBacks").value
        vals_cb = vp.in_dll(cf, "kCFTypeDictionaryValueCallBacks").value
        consts = {
            name: sym(sec, name)
            for name in (
                "kSecClass", "kSecClassGenericPassword", "kSecAttrService",
                "kSecAttrAccount", "kSecValueData", "kSecReturnData",
                "kSecMatchLimit", "kSecMatchLimitOne", "kSecAttrAccessible",
                "kSecAttrAccessibleWhenUnlockedThisDeviceOnly",
                "kSecUseAuthenticationUI", "kSecUseAuthenticationUIFail",
                "kSecAttrLabel", "kSecAttrSynchronizable",
            )
        }
        _NATIVE = (sec, cf, consts, sym(cf, "kCFBooleanTrue"), sym(cf, "kCFBooleanFalse"), keys_cb, vals_cb)
    except Exception:
        _NATIVE = False
        return None
    return _NATIVE


def _cf_string(cf, s):
    return cf.CFStringCreateWithCString(None, s.encode("utf-8"), _CF_UTF8)


def _cf_dict(cf, d, keys_cb, vals_cb):
    n = len(d)
    keys = (ctypes.c_void_p * n)()
    vals = (ctypes.c_void_p * n)()
    for i, (k, v) in enumerate(d.items()):
        keys[i], vals[i] = k, v
    return cf.CFDictionaryCreate(None, keys, vals, n, keys_cb, vals_cb)


def _base_query(k, service, key):
    return {
        k["kSecClass"]: k["kSecClassGenericPassword"],
        k["kSecAttrService"]: _cf_string_cached(service),
        k["kSecAttrAccount"]: _cf_string_cached(key),
    }


@functools.lru_cache(maxsize=256)
def _cf_string_cached(s):
    return _cf_string(_native()[1], s)


def _native_add(service, key, value):
    sec, cf, k, _, kfalse, keys_cb, vals_cb = _native()
    q = _base_query(k, service, key)
    q[k["kSecAttrLabel"]] = _cf_string_cached(f"AutoTrader ({key})")
    data = value.encode("utf-8")
    buf = ctypes.create_string_buffer(data, len(data))
    cdata = cf.CFDataCreate(None, buf, len(data))
    q[k["kSecValueData"]] = cdata
    q[k["kSecAttrAccessible"]] = k["kSecAttrAccessibleWhenUnlockedThisDeviceOnly"]
    q[k["kSecAttrSynchronizable"]] = kfalse
    cd = _cf_dict(cf, q, keys_cb, vals_cb)
    try:
        return sec.SecItemAdd(cd, None)
    finally:
        cf.CFRelease(cd)
        cf.CFRelease(cdata)


def _native_get(service, key):
    sec, cf, k, ktrue, _, keys_cb, vals_cb = _native()
    q = _base_query(k, service, key)
    q[k["kSecReturnData"]] = ktrue
    q[k["kSecMatchLimit"]] = k["kSecMatchLimitOne"]
    q[k["kSecUseAuthenticationUI"]] = k["kSecUseAuthenticationUIFail"]
    cd = _cf_dict(cf, q, keys_cb, vals_cb)
    out = ctypes.c_void_p()
    try:
        st = sec.SecItemCopyMatching(cd, ctypes.byref(out))
    finally:
        cf.CFRelease(cd)
    if st != 0 or not out.value:
        return st, None
    try:
        n = cf.CFDataGetLength(out)
        raw = ctypes.string_at(cf.CFDataGetBytePtr(out), n)
    finally:
        cf.CFRelease(out)
    try:
        return 0, raw.decode("utf-8")
    except UnicodeDecodeError:
        return st, None


def _native_delete(service, key):
    sec, cf, k, _, _, keys_cb, vals_cb = _native()
    cd = _cf_dict(cf, _base_query(k, service, key), keys_cb, vals_cb)
    try:
        return sec.SecItemDelete(cd)
    finally:
        cf.CFRelease(cd)


def _legacy_cli_delete(key):
    # Deletion-only fallback for pre-existing items owned by `security`; never
    # passes -w, never reads secrets, never places secret values in argv.
    try:
        p = subprocess.run(
            [SECURITY_BIN, "delete-generic-password", "-s", SERVICE, "-a", key],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return False
    return p.returncode == 0


def _validate_key(key):
    if not _KEY_RE.match(key or "") or key not in KEY_SPECS:
        raise ValueError(f"Unsupported keychain key name: {key!r}")


@functools.lru_cache(maxsize=64)
def get_secret(key):
    _validate_key(key)
    if not is_available():
        return None
    try:
        st, val = _native_get(SERVICE, key)
    except Exception:
        return None
    if st != 0:
        return None
    return val or None


def set_secret(key, value):
    _validate_key(key)
    value = (value or "").strip()
    if not value or "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError("Value must be non-empty single-line text")
    if not is_available():
        raise RuntimeError("macOS Keychain is only available on macOS")
    # Delete + re-create strips any legacy `-T /usr/bin/security` or `-A` ACL.
    get_secret.cache_clear()
    st_del = _native_delete(SERVICE, key)
    if st_del not in (0, _ERR_SEC_ITEM_NOT_FOUND):
        _legacy_cli_delete(key)
    st = _native_add(SERVICE, key, value)
    if st == _ERR_SEC_DUPLICATE_ITEM:
        _native_delete(SERVICE, key)
        _legacy_cli_delete(key)
        st = _native_add(SERVICE, key, value)
    if st != 0:
        get_secret.cache_clear()
        raise RuntimeError(f"Keychain write failed (OSStatus {st})")
    get_secret.cache_clear()
    if get_secret(key) != value:
        raise RuntimeError("Keychain write verification failed")


def delete_secret(key):
    _validate_key(key)
    get_secret.cache_clear()
    if not is_available():
        return False
    st = _native_delete(SERVICE, key)
    if st == 0:
        return True
    if st != _ERR_SEC_ITEM_NOT_FOUND:
        return _legacy_cli_delete(key)
    return False


def key_status_json():
    from .config import DATA_DIR
    from .envfile import load_env

    load_env()
    agent_file = DATA_DIR / "hl_testnet_agent.json"
    agent_json = None
    if agent_file.exists():
        try:
            agent_json = json.loads(agent_file.read_text(encoding="utf-8"))
        except Exception:
            agent_json = None
    out = {}
    for key, spec in KEY_SPECS.items():
        kc_val = get_secret(key)
        src = None
        val = None
        info_override = None
        if kc_val:
            src, val = "keychain", kc_val
        elif os.environ.get(key):
            src, val = "env", os.environ[key].strip()
        elif agent_json and key in ("HL_AGENT_PRIVATE_KEY", "HL_MASTER_ADDRESS"):
            src = "file"
            info_override = agent_json.get("agent_address") if key == "HL_AGENT_PRIVATE_KEY" else agent_json.get("master")
        present = bool(val or info_override)
        info = None
        if info_override:
            info = info_override
        elif val:
            if spec["kind"] == "evm_key":
                try:
                    from eth_account import Account
                    pk = val if val.startswith("0x") else "0x" + val
                    info = Account.from_key(pk).address
                except Exception:
                    info = "invalid key format"
            elif spec["kind"] == "address":
                info = val
            else:
                info = (val[:4] + "…" + val[-4:]) if len(val) >= 10 else "set"
        out[key] = {
            "present": present,
            "source": src,
            "public_info": info,
            "label": spec["label"],
            "group": spec["group"],
        }
    return json.dumps({"available": is_available(), "service": SERVICE, "keys": out})
