"""Отдельная копия ключа: DPAPI на Windows, права владельца на Unix."""
import os
import hashlib
from pathlib import Path
import config


def _windows_protect(data, decrypt=False):
    """Windows связывает зашифрованную копию с учётной записью пользователя."""
    import ctypes
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]
    buffer = ctypes.create_string_buffer(data)
    input_blob = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output_blob = Blob()
    library = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if decrypt:
        function = library.CryptUnprotectData
        function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                             ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        function.restype = wintypes.BOOL
        ok = function(ctypes.byref(input_blob), None, None, None, None, 1, ctypes.byref(output_blob))
    else:
        function = library.CryptProtectData
        function.argtypes = [ctypes.POINTER(Blob), wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p,
                             ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        function.restype = wintypes.BOOL
        ok = function(ctypes.byref(input_blob), 'Ключ MMOVote', None, None, None, 1, ctypes.byref(output_blob))
    function.restype = wintypes.BOOL
    if not ok:
        raise RuntimeError('Windows не смог защитить или прочитать копию ключа')
    try:
        return ctypes.string_at(output_blob.data, output_blob.size)
    finally:
        kernel.LocalFree(ctypes.cast(output_blob.data, ctypes.c_void_p))


def backup_key():
    from cryptography.fernet import Fernet
    key = config.DB_ENCRYPTION_KEY.encode('ascii')
    if not key:
        raise RuntimeError('Ключ шифрования не задан; резервирование ключа невозможно')
    Fernet(key)
    folder = Path(config.KEY_BACKUP_DIR).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    if os.name != 'nt':
        folder.chmod(0o700)
    suffix = '.dpapi' if os.name == 'nt' else '.key'
    tag = hashlib.sha256(key).hexdigest()[:16]
    target = folder / ('mmovote_' + tag + suffix)
    if target.exists():
        if os.name != 'nt':
            target.chmod(0o600)
        data = target.read_bytes()
        recovered = _windows_protect(data, decrypt=True) if os.name == 'nt' else data
        if recovered != key:
            raise RuntimeError('Копия ключа не прошла проверку восстановления')
        return str(target)
    data = _windows_protect(key) if os.name == 'nt' else key
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'wb') as output:
        output.write(data)
    recovered = _windows_protect(data, decrypt=True) if os.name == 'nt' else data
    if recovered != key:
        raise RuntimeError('Копия ключа не прошла проверку восстановления')
    return str(target)
