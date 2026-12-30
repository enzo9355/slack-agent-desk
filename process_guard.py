"""A Windows Job Object that ends a whole process tree. No system policies or process lookups."""
import ctypes as c
from ctypes import wintypes as w


class _Basic(c.Structure):
    _fields_ = [("ProcessTime",c.c_longlong),("JobTime",c.c_longlong),("Flags",w.DWORD),
                ("MinWorking",c.c_size_t),("MaxWorking",c.c_size_t),("Limit",w.DWORD),
                ("Affinity",c.c_size_t),("Priority",w.DWORD),("Scheduling",w.DWORD)]


class _Extended(c.Structure):
    _fields_ = [("basic",_Basic),("io",c.c_ulonglong*6),("memory",c.c_size_t*4)]


def new_job():
    k=c.WinDLL("kernel32",use_last_error=True)
    k.CreateJobObjectW.argtypes=(c.c_void_p,w.LPCWSTR)
    k.CreateJobObjectW.restype=w.HANDLE
    k.SetInformationJobObject.argtypes=(w.HANDLE,c.c_int,c.c_void_p,w.DWORD)
    k.AssignProcessToJobObject.argtypes=(w.HANDLE,w.HANDLE)
    k.CloseHandle.argtypes=(w.HANDLE,)
    h=k.CreateJobObjectW(None,None)
    if not h:
        raise c.WinError(c.get_last_error())
    limits=_Extended()
    limits.basic.Flags=0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k.SetInformationJobObject(h,9,c.byref(limits),c.sizeof(limits)):
        err=c.get_last_error()
        k.CloseHandle(h)
        raise c.WinError(err)
    return k,h
