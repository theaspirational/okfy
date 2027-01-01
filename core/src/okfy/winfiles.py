"""What `okfy.files` and `okfy.deadlocks` need of Windows itself, through ctypes. Imported on Windows only."""
import ctypes
import errno
import msvcrt
import os
import stat
import time
from ctypes import wintypes as w

_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_security = ctypes.WinDLL("advapi32", use_last_error=True)


def _function(library, name, result, *arguments):
    found = getattr(library, name)
    found.restype, found.argtypes = result, arguments
    return found


_CreateFile = _function(_kernel, "CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
_CloseHandle = _function(_kernel, "CloseHandle", w.BOOL, w.HANDLE)
_LocalFree = _function(_kernel, "LocalFree", w.HLOCAL, w.HLOCAL)
_GetDriveType = _function(_kernel, "GetDriveTypeW", w.UINT, w.LPCWSTR)
_Snapshot = _function(_kernel, "CreateToolhelp32Snapshot", w.HANDLE, w.DWORD, w.DWORD)
_CurrentProcess = _function(_kernel, "GetCurrentProcess", w.HANDLE)
_OpenProcessToken = _function(_security, "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE))
_TokenInformation = _function(_security, "GetTokenInformation", w.BOOL, w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD))
_SidToString = _function(_security, "ConvertSidToStringSidW", w.BOOL, w.LPVOID, ctypes.POINTER(w.LPWSTR))
_FromSddl = _function(_security, "ConvertStringSecurityDescriptorToSecurityDescriptorW", w.BOOL, w.LPCWSTR, w.DWORD,
                      ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.DWORD))
_GetInfo = _function(_security, "GetNamedSecurityInfoW", w.DWORD, w.LPCWSTR, ctypes.c_int, w.DWORD, ctypes.POINTER(w.LPVOID),
                     w.LPVOID, ctypes.POINTER(w.LPVOID), w.LPVOID, ctypes.POINTER(w.LPVOID))
_SetInfo = _function(_security, "SetNamedSecurityInfoW", w.DWORD, w.LPWSTR, ctypes.c_int, w.DWORD, w.LPVOID, w.LPVOID, w.LPVOID, w.LPVOID)
_GetDacl = _function(_security, "GetSecurityDescriptorDacl", w.BOOL, w.LPVOID, ctypes.POINTER(w.BOOL), ctypes.POINTER(w.LPVOID),
                     ctypes.POINTER(w.BOOL))
_GetAce = _function(_security, "GetAce", w.BOOL, w.LPVOID, w.DWORD, ctypes.POINTER(w.LPVOID))

_INVALID = w.HANDLE(-1).value
_READ, _WRITE = 0x80000000, 0x40000000
_SHARE_READ, _SHARE_WRITE, _SHARE_DELETE = 1, 2, 4
_CREATE_NEW, _OPEN_EXISTING, _OPEN_ALWAYS = 1, 3, 4
_THE_LINK_ITSELF = 0x00200000
_SHARING_VIOLATION = 32
_SYSTEM, _ADMINISTRATORS = "S-1-5-18", "S-1-5-32-544"
# They stand for whoever made the thing, never for somebody else.
_OWNERS = {"S-1-3-0", "S-1-3-4"}


# --- files ----------------------------------------------------------------------------------------

def is_link(path):
    return bool(os.lstat(path).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def refuse_link(path):
    try:
        link = is_link(path)
    except FileNotFoundError:
        return
    if link:
        raise OSError(errno.ELOOP, "a link, not a plain file", str(path))


def _open(path, access, share, how):
    handle = _CreateFile(str(path), access, share, None, how, _THE_LINK_ITSELF, None)
    if handle == _INVALID:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def open_unshared(path, mode, *, shared, wait, poll):
    """A descriptor of `path` that nobody else can have beside it, or, `shared`, only others that are shared too. Removing the
    file stays possible."""
    refuse_link(path)
    access = _READ if shared else _READ | _WRITE
    share = _SHARE_DELETE | (_SHARE_READ if shared else 0)
    how = {"a": _OPEN_ALWAYS, "x": _CREATE_NEW, "r": _OPEN_EXISTING}[mode]
    # Not one look only: a program that looks at every new file has it for a moment.
    until = time.monotonic() + (float("inf") if wait else 0.2)
    while True:
        try:
            handle = _open(path, access, share, how)
            break
        except OSError as exc:
            if exc.winerror != _SHARING_VIOLATION:
                raise
            if time.monotonic() > until:
                raise BlockingIOError(errno.EWOULDBLOCK, "another process has it", str(path)) from None
        time.sleep(poll)
    try:
        return msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_NOINHERIT | (os.O_RDONLY if shared else os.O_RDWR))
    except BaseException:
        _CloseHandle(handle)
        raise


def handle_of(fh):
    return msvcrt.get_osfhandle(fh.fileno())


def in_use(path):
    """Whether any program has `path` open."""
    try:
        _CloseHandle(_open(path, _READ, 0, _OPEN_EXISTING))
    except OSError as exc:
        if exc.winerror != _SHARING_VIOLATION:
            raise
        return True
    return False


def is_local(path):
    """Whether `path` is on a disk of this computer."""
    return path.drive.endswith(":") and _GetDriveType(path.anchor) == 3


# --- who may enter --------------------------------------------------------------------------------

def _text(sid):
    text = w.LPWSTR()
    if not _SidToString(sid, ctypes.byref(text)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return text.value
    finally:
        _LocalFree(ctypes.cast(text, w.HLOCAL))


def _me():
    token, size = w.HANDLE(), w.DWORD()
    if not _OpenProcessToken(_CurrentProcess(), 8, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        _TokenInformation(token, 1, None, 0, ctypes.byref(size))
        user = ctypes.create_string_buffer(size.value)
        if not _TokenInformation(token, 1, user, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return _text(ctypes.cast(user, ctypes.POINTER(w.LPVOID))[0])
    finally:
        _CloseHandle(token)


def _security_of(path):
    """(the owner, everybody whom an entry of the access list names; None: there is no list, so everybody enters)"""
    owner, acl, descriptor = w.LPVOID(), w.LPVOID(), w.LPVOID()
    failed = _GetInfo(str(path), 1, 1 | 4, ctypes.byref(owner), None, ctypes.byref(acl), None, ctypes.byref(descriptor))
    if failed:
        raise ctypes.WinError(failed)
    try:
        if not acl:
            return _text(owner), None
        named, entry = set(), w.LPVOID()
        for at in range(ctypes.cast(acl, ctypes.POINTER(w.WORD))[2]):
            if not _GetAce(acl, at, ctypes.byref(entry)):
                raise ctypes.WinError(ctypes.get_last_error())
            kind = ctypes.cast(entry, ctypes.POINTER(ctypes.c_ubyte))[0]
            if kind == 1:       # it refuses somebody
                continue
            named.add(_text(entry.value + 8) if kind == 0 else f"an entry of kind {kind}")
        return _text(owner), named
    finally:
        _LocalFree(descriptor)


def is_private(path):
    """Whether only this user, the system and the administrators, who can enter anything, can enter `path`."""
    me = _me()
    owner, named = _security_of(path)
    # What an administrator makes belongs to the group.
    return owner in (me, _ADMINISTRATORS) and named is not None and named <= {me, _SYSTEM, _ADMINISTRATORS, *_OWNERS}


def make_private(path):
    """Close a directory of this user to everybody else; whether that is so now."""
    me, descriptor, acl = _me(), w.LPVOID(), w.LPVOID()
    if _security_of(path)[0] not in (me, _ADMINISTRATORS):
        return False
    given = "".join(f"(A;OICI;FA;;;{who})" for who in (me, _SYSTEM, _ADMINISTRATORS))
    if not _FromSddl("D:P" + given, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        there, by_default = w.BOOL(), w.BOOL()
        if not _GetDacl(descriptor, ctypes.byref(there), ctypes.byref(acl), ctypes.byref(by_default)):
            raise ctypes.WinError(ctypes.get_last_error())
        # 0x80000000: nothing comes down from the directory above.
        if _SetInfo(str(path), 1, 4 | 0x80000000, None, None, acl, None):
            return False
    finally:
        _LocalFree(descriptor)
    return is_private(path)


# --- processes ------------------------------------------------------------------------------------

class _Process(ctypes.Structure):
    _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD), ("heap", ctypes.c_size_t), ("module", w.DWORD),
                ("threads", w.DWORD), ("parent", w.DWORD), ("priority", w.LONG), ("flags", w.DWORD), ("name", w.WCHAR * 260)]


_First = _function(_kernel, "Process32FirstW", w.BOOL, w.HANDLE, ctypes.POINTER(_Process))
_Next = _function(_kernel, "Process32NextW", w.BOOL, w.HANDLE, ctypes.POINTER(_Process))


def programs():
    """The file name of every running program, in small letters, of all users."""
    handle = _Snapshot(2, 0)
    if handle == _INVALID:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        found, one = set(), _Process(size=ctypes.sizeof(_Process))
        more = _First(handle, ctypes.byref(one))
        while more:
            found.add(one.name.lower())
            more = _Next(handle, ctypes.byref(one))
        return found
    finally:
        _CloseHandle(handle)
