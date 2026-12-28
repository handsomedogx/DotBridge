"""Opt-in interactive Task Scheduler startup, scoped to the current account."""

import ctypes
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

_DESCRIPTION = "DotBridge Portable · Interactive logon"
_LOGON = 9
_INTERACTIVE = 3
_CREATE = 2
_UPDATE = 4


def _user_sid() -> str:
    # Windows 10+ current-process token pseudo-handle. Do not close it.
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    adv.GetTokenInformation.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )
    adv.ConvertSidToStringSidW.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    )
    kernel.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel.LocalFree.restype = ctypes.c_void_p
    token_user = ctypes.create_string_buffer(
        128
    )  # SID_AND_ATTRIBUTES + SECURITY_MAX_SID_SIZE
    length = wintypes.DWORD()
    if not adv.GetTokenInformation(
        -4, 1, token_user, len(token_user), ctypes.byref(length)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    sid = ctypes.c_void_p.from_buffer(token_user)
    value = wintypes.LPWSTR()
    if not adv.ConvertSidToStringSidW(sid, ctypes.byref(value)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return value.value
    finally:
        kernel.LocalFree(value)


@contextmanager
def _scheduler():
    import comtypes
    from comtypes.client import CreateObject

    comtypes.CoInitialize()
    try:
        service = CreateObject("Schedule.Service", dynamic=True)
        service.Connect()
        yield service, service.GetFolder("\\")
    except comtypes.COMError:
        raise RuntimeError("无法访问 Windows 任务计划程序，请检查权限。") from None
    finally:
        comtypes.CoUninitialize()


def _task_xml(service, exe: Path, sid: str) -> str:
    task = service.NewTask(0)
    task.RegistrationInfo.Description = _DESCRIPTION
    trigger = task.Triggers.Create(_LOGON)
    trigger.UserId = sid
    task.Principal.UserId = sid
    task.Principal.LogonType = _INTERACTIVE
    task.Principal.RunLevel = 0  # Least privilege.
    task.Settings.MultipleInstances = 2  # IgnoreNew
    task.Settings.DisallowStartIfOnBatteries = False
    task.Settings.StopIfGoingOnBatteries = False
    task.Settings.ExecutionTimeLimit = "PT0S"
    task.Settings.RestartInterval = "PT1M"
    task.Settings.RestartCount = 3
    action = task.Actions.Create(0)
    action.Path = str(exe)
    action.Arguments = "--logon"
    action.WorkingDirectory = str(exe.parent)
    return task.XmlText


def _lookup(folder, name):
    import comtypes

    try:
        task = folder.GetTask(name)
    except comtypes.COMError as error:
        # IDispatch can report a wrapped HRESULT in EXCEPINFO.scode.
        code = (error.details and error.details[4]) or error.hresult
        if code & 0xFFFFFFFF == 0x80070002:  # ERROR_FILE_NOT_FOUND
            return None
        raise
    if task.Definition.RegistrationInfo.Description != _DESCRIPTION:
        raise RuntimeError("存在同名计划任务，已保留原任务。")
    return task


def is_enabled(exe: Path) -> bool:
    sid = _user_sid()
    with _scheduler() as (_, folder):
        task = _lookup(folder, "DotBridge Portable " + sid)
        if task is None or not task.Enabled:
            return False
        definition = task.Definition
        actions = definition.Actions
        return (
            definition.Principal.LogonType == _INTERACTIVE
            and definition.Principal.RunLevel == 0
            and definition.Triggers.Count == 1
            and definition.Triggers.Item(1).Type == _LOGON
            and definition.Triggers.Item(1).Enabled
            and actions.Count == 1
            and Path(actions.Item(1).Path) == Path(exe).resolve()
            and actions.Item(1).Arguments == "--logon"
        )


def set_autostart(enabled: bool, exe: Path) -> None:
    sid = _user_sid()
    name = "DotBridge Portable " + sid
    with _scheduler() as (service, folder):
        existing = _lookup(folder, name)
        if not enabled:
            if existing is not None:
                folder.DeleteTask(name, 0)
            return
        path = Path(exe).resolve(strict=True)
        if not path.is_file() or path.suffix.lower() != ".exe" or "%" in str(path):
            raise ValueError("请将 DotBridge.exe 放在不含百分号的稳定路径。")
        xml = _task_xml(service, path, sid)
        flags = _CREATE if existing is None else _UPDATE
        folder.RegisterTask(name, xml, flags, sid, None, _INTERACTIVE)
