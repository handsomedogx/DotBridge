"""Small, thread-confined Windows SDK binding for DXGI desktop duplication.

COM slot numbers include inherited methods (dxgi.h, dxgi1_2.h, d3d11.h).
All returned COM pointers, acquired frames and mappings have lexical owners.
"""

import ctypes as ct
import time
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as wt
from uuid import UUID

import numpy as np

_P, _U = ct.c_void_p, ct.c_uint32
_NOT_FOUND = 0x887A0002
_WAIT_TIMEOUT = 0x887A0027
_FACTORY = UUID("770aae78-f26f-4dba-a829-253c83d1b387").bytes_le
_OUTPUT1 = UUID("00cddea8-939b-4b83-a340-a685226666cc").bytes_le
_TEXTURE = UUID("6f15aaf2-d208-4e89-9ab4-489535d34f9c").bytes_le


class _OutputDesc(ct.Structure):
    _fields_ = [
        ("name", wt.WCHAR * 32),
        ("bounds", wt.RECT),
        ("attached", wt.BOOL),
        ("rotation", _U),
        ("monitor", wt.HMONITOR),
    ]


class _Move(ct.Structure):
    _fields_ = [("source", wt.POINT), ("destination", wt.RECT)]


class _Frame(ct.Structure):
    _fields_ = [
        ("present", ct.c_int64),
        ("mouse_time", ct.c_int64),
        ("accumulated", _U),
        ("coalesced", wt.BOOL),
        ("masked", wt.BOOL),
        ("position", wt.POINT),
        ("visible", wt.BOOL),
        ("metadata_size", _U),
        ("shape_size", _U),
    ]


class ShapeInfo(ct.Structure):
    _fields_ = [
        ("kind", _U),
        ("width", _U),
        ("height", _U),
        ("pitch", _U),
        ("hotspot", wt.POINT),
    ]


class _Map(ct.Structure):
    _fields_ = [("data", _P), ("pitch", _U), ("depth_pitch", _U)]


class _TextureDesc(ct.Structure):
    _fields_ = [
        (name, _U)
        for name in (
            "width",
            "height",
            "mips",
            "array_size",
            "format",
            "samples",
            "quality",
            "usage",
            "bind",
            "cpu",
            "misc",
        )
    ]


def _check(hr):
    if hr < 0:
        raise OSError(f"Desktop duplication HRESULT 0x{hr & 0xFFFFFFFF:08x}")


def _method(slot, *types, result=ct.c_long):
    # Importable on non-Windows hosts for pixel/metadata unit tests.
    prototype = getattr(ct, "WINFUNCTYPE", ct.CFUNCTYPE)(result, _P, *types)

    def invoke(obj, *args):
        table = ct.cast(obj, ct.POINTER(ct.POINTER(_P)))[0]
        return prototype(table[slot])(obj, *args)

    return invoke


_query = _method(0, _P, _P)
_release = _method(2, result=_U)
_enum_adapters = _method(12, _U, _P)
_enum_outputs = _method(7, _U, _P)
_get_desc = _method(7, _P)
_duplicate = _method(22, _P, _P)
_acquire = _method(8, _U, _P, _P)
_dirty = _method(9, _U, _P, _P)
_moves = _method(10, _U, _P, _P)
_shape = _method(11, _U, _P, _P, _P)
_release_frame = _method(14)
_create_texture = _method(5, _P, _P, _P)
_texture_desc = _method(10, _P, result=None)
_map = _method(14, _P, _U, _U, _U, _P)
_unmap = _method(15, _P, _U, result=None)
_copy_region = _method(46, _P, _U, _U, _U, _U, _P, _U, _P, result=None)


def _owned(stack, method, *args):
    obj = _P()
    _check(method(*args, ct.byref(obj)))
    stack.callback(_release, obj)
    return obj


def _enumerate(stack, method, obj):
    index = 0
    while True:
        child = _P()
        hr = method(obj, index, ct.byref(child))
        if hr & 0xFFFFFFFF == _NOT_FOUND:
            return
        _check(hr)
        stack.callback(_release, child)
        yield child
        index += 1


def _bounds(rect):
    return rect.left, rect.top, rect.right, rect.bottom


def open_outputs(stack, monitors):
    """Match physical virtual-screen coordinates, independent of enumeration order."""
    expected = {
        (m["x"], m["y"], m["x"] + m["width"], m["y"] + m["height"]) for m in monitors
    }
    if not expected or len(expected) != len(monitors):
        raise RuntimeError("dxgi_ambiguous_layout")
    user = ct.windll.user32
    dpi = user.SetThreadDpiAwarenessContext
    dpi.argtypes, dpi.restype = [_P], _P
    previous = dpi(-4)
    if not previous:
        raise OSError("dxgi_dpi")
    outputs = []
    try:
        with ExitStack() as temp:
            create = ct.windll.dxgi.CreateDXGIFactory1
            create.argtypes = [_P, _P]
            factory = _owned(temp, create, _FACTORY)
            for adapter in _enumerate(temp, _enum_adapters, factory):
                for output in _enumerate(temp, _enum_outputs, adapter):
                    desc = _OutputDesc()
                    _check(_get_desc(output, ct.byref(desc)))
                    if not desc.attached:
                        continue
                    if desc.rotation != 1:  # DXGI_MODE_ROTATION_IDENTITY
                        raise RuntimeError("dxgi_rotated_output")
                    bounds = _bounds(desc.bounds)
                    if bounds not in expected:
                        raise RuntimeError("dxgi_layout_changed")
                    expected.remove(bounds)
                    modern = _owned(temp, _query, output, _OUTPUT1)
                    outputs.append(Output(stack, adapter, modern, bounds))
    finally:
        dpi(previous)
    if expected:
        raise RuntimeError("dxgi_missing_output")
    return outputs


def _metadata(dupe, method, record, size):
    buf = (record * ((size + ct.sizeof(record) - 1) // ct.sizeof(record)))()
    used = _U()
    _check(method(dupe, size, buf, ct.byref(used)))
    if used.value > size or used.value % ct.sizeof(record):
        raise RuntimeError("dxgi_bad_metadata")
    return buf[: used.value // ct.sizeof(record)]


class Output:
    def __init__(self, stack, adapter, output, bounds):
        self.x, self.y, right, bottom = bounds
        self.width, self.height = right - self.x, bottom - self.y
        device, self.context = _P(), _P()
        create = ct.windll.d3d11.D3D11CreateDevice
        create.argtypes = [_P, _U, _P, _U, _P, _U, _U, _P, _P, _P]
        _check(
            create(
                adapter,
                0,
                None,
                0x20,
                None,
                0,
                7,
                ct.byref(device),
                None,
                ct.byref(self.context),
            )
        )
        stack.callback(_release, device)
        stack.callback(_release, self.context)
        self.dupe = _owned(stack, _duplicate, output, device)
        # BGRA8_UNORM, D3D11_USAGE_STAGING, D3D11_CPU_ACCESS_READ.
        desc = _TextureDesc(self.width, self.height, 1, 1, 87, 1, 0, 3, 0, 0x20000, 0)
        self.staging = _owned(stack, _create_texture, device, ct.byref(desc), None)

    @contextmanager
    def acquire(self, timeout_ms, *, first):
        resource, info = _P(), _Frame()
        deadline = time.monotonic() + 1.0
        while True:
            hr = _acquire(
                self.dupe,
                100 if first else timeout_ms,
                ct.byref(info),
                ct.byref(resource),
            )
            if hr & 0xFFFFFFFF != _WAIT_TIMEOUT:
                _check(hr)
                break
            if not first:
                yield None
                return
            if time.monotonic() >= deadline:
                raise RuntimeError("dxgi_first_frame_timeout")
        try:
            yield info, resource
        finally:
            _release(resource)
            _check(_release_frame(self.dupe))

    def candidates(self, info):
        size = info.metadata_size
        if not size or size > 4 * 1024 * 1024:
            # Mouse-only updates have no desktop metadata or present timestamp.
            return [(0, 0, self.width, self.height)] if info.present else []
        moves = _metadata(self.dupe, _moves, _Move, size)
        dirty = _metadata(self.dupe, _dirty, wt.RECT, size)
        # The new surface already includes all moves, in DXGI's order. Compare
        # both ends against our previous pixels, avoiding overlapping blits.
        boxes = [_bounds(rect) for rect in dirty]
        for move in moves:
            x, y = move.source.x, move.source.y
            l, t, r, b = _bounds(move.destination)
            boxes.extend([(l, t, r, b), (x, y, x + r - l, y + b - t)])
        return boxes

    def shape(self, size):
        if size > 8 * 1024 * 1024:
            raise RuntimeError("dxgi_cursor_too_large")
        data, used, shape = ct.create_string_buffer(size), _U(), ShapeInfo()
        _check(_shape(self.dupe, size, data, ct.byref(used), ct.byref(shape)))
        return shape, data.raw[: used.value]

    @contextmanager
    def read(self, resource, boxes):
        """Copy only the candidate regions. Other staging pixels are undefined."""
        with ExitStack() as temp:
            texture = _owned(temp, _query, resource, _TEXTURE)
            desc = _TextureDesc()
            _texture_desc(texture, ct.byref(desc))
            if (desc.width, desc.height, desc.format) != (self.width, self.height, 87):
                raise RuntimeError("dxgi_surface_changed")
            for l, t, r, b in boxes:
                if not 0 <= l < r <= self.width or not 0 <= t < b <= self.height:
                    raise RuntimeError("dxgi_bad_rectangle")
                region = (_U * 6)(l, t, 0, r, b, 1)
                _copy_region(self.context, self.staging, 0, l, t, 0, texture, 0, region)
            mapped = _Map()
            _check(_map(self.context, self.staging, 0, 1, 0, ct.byref(mapped)))
            temp.callback(_unmap, self.context, self.staging, 0)
            if not mapped.data or mapped.pitch < self.width * 4:
                raise RuntimeError("dxgi_invalid_pitch")
            buf = (ct.c_ubyte * (mapped.pitch * self.height)).from_address(mapped.data)
            yield np.ndarray(
                (self.height, self.width), np.uint32, buf, strides=(mapped.pitch, 4)
            )
