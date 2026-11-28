"""rd_vault.py - keep secrets (AI keys) encrypted at rest, using what the operating system already provides.

Nothing is stored as plain text. Each system's own secret store encrypts with symmetric, AES-256-class
ciphers, which is the kind considered safe against quantum computers (the best known quantum attack only
halves a symmetric key's strength); no RSA or elliptic-curve encryption protects these secrets.

  Windows   DPAPI (CryptProtectData), tied to the Windows sign-in; AES-256 on Windows 10 and 11.
  macOS     the login Keychain (security add-/find-generic-password).
  Linux     the Secret Service keyring (secret-tool, from libsecret), which the desktop unlocks at sign-in.

seal(name, text) -> a short string safe to keep in a settings file ("dpapi:v1:...", "keychain:v1", "secret-service:v1").
unseal(name, sealed) -> the text. Raises VaultError with a plain-words message when it can't.
"""
import base64
import os
import shutil
import subprocess
import sys

SERVICE = "Radio Elmer"


class VaultError(Exception):
    pass


# ------------------------------------------------------------------ Windows: DPAPI
def _dpapi(data, entropy, protect):
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(b):
        buf = ctypes.create_string_buffer(b, len(b))
        return BLOB(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    inp, _k1 = blob(data)
    ent, _k2 = blob(entropy)
    out = BLOB()
    UI_FORBIDDEN = 0x1
    if protect:
        ok = crypt32.CryptProtectData(ctypes.byref(inp), None, ctypes.byref(ent), None, None, UI_FORBIDDEN, ctypes.byref(out))
    else:
        ok = crypt32.CryptUnprotectData(ctypes.byref(inp), None, ctypes.byref(ent), None, None, UI_FORBIDDEN, ctypes.byref(out))
    if not ok:
        raise VaultError("Windows couldn't " + ("encrypt" if protect else "decrypt") + " the key"
                         + ("" if protect else " (it was saved by another Windows user or computer: paste it again)") + ".")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


# ------------------------------------------------------------------ the three stores
def seal(name, text):
    """Encrypt `text` under `name` (e.g. "ai-keys"); returns what to keep in the settings file."""
    raw = text.encode("utf-8")
    if sys.platform == "win32":
        return "dpapi:v1:" + base64.b64encode(_dpapi(raw, (SERVICE + "/" + name).encode(), True)).decode()
    if sys.platform == "darwin":
        # -U replaces an existing item. The Keychain stores it encrypted; only this macOS account can read it.
        r = subprocess.run(["security", "add-generic-password", "-U", "-a", name, "-s", SERVICE, "-w", text],
                           capture_output=True, text=True)
        if r.returncode:
            raise VaultError("The macOS Keychain wouldn't save the key: " + (r.stderr.strip() or "unknown error"))
        return "keychain:v1"
    tool = shutil.which("secret-tool")
    if not tool:
        raise VaultError("To keep the key encrypted on Linux, Radio Elmer needs the system keyring: install "
                         "'secret-tool' (package libsecret-tools on Ubuntu and Debian), then save the key again.")
    r = subprocess.run([tool, "store", "--label", f"{SERVICE} ({name})", "service", SERVICE, "name", name],
                       input=text, capture_output=True, text=True)       # the secret goes in on stdin, not the command line
    if r.returncode:
        raise VaultError("The keyring wouldn't save the key: " + (r.stderr.strip() or "is it unlocked?"))
    return "secret-service:v1"


def unseal(name, sealed):
    s = str(sealed or "")
    if s.startswith("dpapi:v1:"):
        if sys.platform != "win32":
            raise VaultError("This key was saved on Windows; paste it again here.")
        return _dpapi(base64.b64decode(s[9:]), (SERVICE + "/" + name).encode(), False).decode("utf-8")
    if s == "keychain:v1":
        r = subprocess.run(["security", "find-generic-password", "-a", name, "-s", SERVICE, "-w"], capture_output=True, text=True)
        if r.returncode:
            raise VaultError("The macOS Keychain didn't give the key back; paste it again.")
        return r.stdout.rstrip("\n")
    if s == "secret-service:v1":
        tool = shutil.which("secret-tool")
        r = subprocess.run([tool or "secret-tool", "lookup", "service", SERVICE, "name", name], capture_output=True, text=True) if tool else None
        if not r or r.returncode:
            raise VaultError("The keyring didn't give the key back (is it unlocked?); paste it again.")
        return r.stdout
    raise VaultError("Unknown way of storing the key.")


def forget(name, sealed):
    """Remove a secret kept outside the settings file (Keychain or keyring). DPAPI keeps nothing outside it."""
    s = str(sealed or "")
    try:
        if s == "keychain:v1":
            subprocess.run(["security", "delete-generic-password", "-a", name, "-s", SERVICE], capture_output=True)
        elif s == "secret-service:v1" and shutil.which("secret-tool"):
            subprocess.run([shutil.which("secret-tool"), "clear", "service", SERVICE, "name", name], capture_output=True)
    except OSError:
        pass
