"""Detect removable-media exchanges without trusting on-disk volume metadata.

Windows exposes a driver-maintained ULONG media-change count through
IOCTL_STORAGE_CHECK_VERIFY2 on a device opened with FILE_READ_ATTRIBUTES:
https://learn.microsoft.com/en-us/windows-hardware/drivers/ddi/ntddstor/ni-ntddstor-ioctl_storage_check_verify2
https://learn.microsoft.com/en-us/windows-hardware/drivers/ddi/ntddstor/ni-ntddstor-ioctl_storage_check_verify

Keep one handle for the entire save so reconnecting a device cannot silently
establish a fresh baseline. An unavailable or malformed counter must stop the
save; a matching serial number or file listing cannot replace this check.
"""

import hashlib


_FILE_READ_ATTRIBUTES = 0x0080
_FILE_SHARE_ALL = 0x0007
_OPEN_EXISTING = 3
_IOCTL_STORAGE_CHECK_VERIFY2 = 0x002D0800
_GENERIC_READ = 0x80000000
_DELETE = 0x00010000
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_DISPOSITION_INFO = 4


def delete_checked_original(path, windows_api, *, size, sha256, before_delete):
    """Compare and remove the same exclusively held file, or leave it intact.

    Do not delete by pathname after the check. FileDispositionInfo lets us
    request deletion on this handle only after all checks have succeeded.
    https://learn.microsoft.com/windows/win32/api/fileapi/nf-fileapi-setfileinformationbyhandle
    """
    ctypes, _wintypes, kernel32 = windows_api
    dword, pointer = ctypes.c_uint32, ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [ctypes.c_wchar_p, dword, dword, pointer, dword, dword, pointer]
    kernel32.CreateFileW.restype = pointer
    kernel32.GetFileSizeEx.argtypes = [pointer, ctypes.POINTER(ctypes.c_int64)]
    kernel32.GetFileSizeEx.restype = ctypes.c_int
    kernel32.ReadFile.argtypes = [pointer, pointer, dword, ctypes.POINTER(dword), pointer]
    kernel32.ReadFile.restype = ctypes.c_int
    kernel32.SetFileInformationByHandle.argtypes = [pointer, ctypes.c_int, pointer, dword]
    kernel32.SetFileInformationByHandle.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [pointer]
    kernel32.CloseHandle.restype = ctypes.c_int

    # Zero sharing blocks existing and new writers, renames and replacements.
    handle = kernel32.CreateFileW(
        str(path), _GENERIC_READ | _DELETE, 0, None, _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT, None,
    )
    if handle is None or handle == pointer(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        length = ctypes.c_int64()
        if not kernel32.GetFileSizeEx(handle, ctypes.byref(length)):
            raise ctypes.WinError(ctypes.get_last_error())
        if length.value != size:
            return False
        if sha256 is not None:
            digest = hashlib.sha256()
            remaining = size
            buffer = ctypes.create_string_buffer(64 * 1024)
            count = dword()
            while remaining:
                requested = min(remaining, len(buffer))
                if not kernel32.ReadFile(handle, buffer, requested, ctypes.byref(count), None):
                    raise ctypes.WinError(ctypes.get_last_error())
                if not 0 < count.value <= requested:
                    return False
                digest.update(buffer[:count.value])
                remaining -= count.value
            if digest.hexdigest() != sha256:
                return False
        before_delete()
        disposition = ctypes.c_ubyte(1)  # FILE_DISPOSITION_INFO contains a single BOOLEAN.
        if not kernel32.SetFileInformationByHandle(
            handle, _FILE_DISPOSITION_INFO, ctypes.byref(disposition), ctypes.sizeof(disposition),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        if not kernel32.CloseHandle(handle):
            raise ctypes.WinError(ctypes.get_last_error())
    return True


class WindowsMediaGuard:
    """Retain a device handle and reject any media-change uncertainty.

    ``device_path`` is a Windows device path such as ``\\\\.\\A:``.
    ``windows_api`` is the application's ``(ctypes, wintypes, kernel32)``
    tuple. Opening requests metadata access only, never raw read/write access.
    The caller must close the guard after all save and recovery actions.
    """

    def __init__(self, device_path, windows_api):
        self._ctypes, _wintypes, self._kernel32 = windows_api
        self.handle = None
        self._failure = None
        self._configure_api()
        self.handle = self._kernel32.CreateFileW(
            str(device_path), _FILE_READ_ATTRIBUTES, _FILE_SHARE_ALL, None,
            _OPEN_EXISTING, 0, None,
        )
        if self.handle is None or self.handle == self._ctypes.c_void_p(-1).value:
            self.handle = None
            raise self._ctypes.WinError(self._ctypes.get_last_error())
        try:
            self.count = self._query_count()
        except BaseException:
            self.close()
            raise

    def _configure_api(self):
        ctypes = self._ctypes
        dword = ctypes.c_uint32
        handle = ctypes.c_void_p
        self._kernel32.CreateFileW.argtypes = [
            ctypes.c_wchar_p, dword, dword, handle, dword, dword, handle,
        ]
        self._kernel32.CreateFileW.restype = handle
        self._kernel32.DeviceIoControl.argtypes = [
            handle, dword, handle, dword, handle, dword,
            ctypes.POINTER(dword), handle,
        ]
        self._kernel32.DeviceIoControl.restype = ctypes.c_int
        self._kernel32.CloseHandle.argtypes = [handle]
        self._kernel32.CloseHandle.restype = ctypes.c_int

    def _query_count(self):
        ctypes = self._ctypes
        count = ctypes.c_uint32()
        returned = ctypes.c_uint32()
        if not self._kernel32.DeviceIoControl(
            self.handle, _IOCTL_STORAGE_CHECK_VERIFY2, None, 0,
            ctypes.byref(count), ctypes.sizeof(count), ctypes.byref(returned), None,
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if returned.value != ctypes.sizeof(count):
            raise OSError("Windows did not return a reliable floppy media-change counter. Saving stopped.")
        return count.value

    def check(self):
        """Verify the original media; a failure permanently invalidates this guard."""
        if self._failure is not None:
            raise self._failure
        try:
            if self.handle is None:
                raise OSError("The floppy media-change guard is closed. Saving stopped.")
            if self._query_count() != self.count:
                raise OSError("The target floppy changed during saving; further writes were stopped.")
        except OSError as exc:
            self._failure = exc
            raise

    def close(self):
        """Release the retained handle once, including after a failed check."""
        if self.handle is not None:
            handle, self.handle = self.handle, None
            self._kernel32.CloseHandle(handle)
