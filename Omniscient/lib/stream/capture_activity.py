"""Scoped macOS activity for a user-requested video stream's background clock."""
from __future__ import annotations

import ctypes
import logging
import sys
import threading

logger = logging.getLogger(__name__)


class _MacActivityBackend:
    # Public NSProcessInfo options: protect latency-sensitive video without
    # disabling idle system sleep or changing any persistent macOS setting.
    OPTIONS = 0x00EFFFFF | 0xFF00000000

    def __init__(self):
        self.foundation = ctypes.CDLL('/System/Library/Frameworks/Foundation.framework/Foundation')
        self.objc = ctypes.CDLL('/usr/lib/libobjc.A.dylib')
        pointer = ctypes.c_void_p
        self.objc.objc_getClass.argtypes = [ctypes.c_char_p]
        self.objc.objc_getClass.restype = pointer
        self.objc.sel_registerName.argtypes = [ctypes.c_char_p]
        self.objc.sel_registerName.restype = pointer
        self.send_object = ctypes.CFUNCTYPE(pointer, pointer, pointer)(('objc_msgSend', self.objc))
        self.send_void = ctypes.CFUNCTYPE(None, pointer, pointer)(('objc_msgSend', self.objc))
        self.send_string = ctypes.CFUNCTYPE(pointer, pointer, pointer, ctypes.c_char_p)(('objc_msgSend', self.objc))
        self.send_begin = ctypes.CFUNCTYPE(pointer, pointer, pointer, ctypes.c_uint64, pointer)(('objc_msgSend', self.objc))
        self.send_end = ctypes.CFUNCTYPE(None, pointer, pointer, pointer)(('objc_msgSend', self.objc))
        self.selectors = {name:self.objc.sel_registerName(name.encode()) for name in
                          ('alloc', 'init', 'drain', 'retain', 'release', 'processInfo',
                           'initWithUTF8String:', 'beginActivityWithOptions:reason:', 'endActivity:')}
        self.pool_class = self.objc.objc_getClass(b'NSAutoreleasePool')
        self.string_class = self.objc.objc_getClass(b'NSString')
        process_class = self.objc.objc_getClass(b'NSProcessInfo')
        if not all((self.pool_class, self.string_class, process_class)):
            raise RuntimeError('Foundation activity classes are unavailable')
        self.process = self.send_object(process_class, self.selectors['processInfo'])

    def _pool(self):
        allocated = self.send_object(self.pool_class, self.selectors['alloc'])
        return self.send_object(allocated, self.selectors['init'])

    def begin(self):
        pool = self._pool()
        reason = None
        try:
            allocated = self.send_object(self.string_class, self.selectors['alloc'])
            reason = self.send_string(allocated, self.selectors['initWithUTF8String:'],
                                      b'Omniscient live viewport video')
            token = self.send_begin(self.process, self.selectors['beginActivityWithOptions:reason:'],
                                    self.OPTIONS, reason)
            if not token:
                raise RuntimeError('NSProcessInfo did not return an activity token')
            return self.send_object(token, self.selectors['retain'])
        finally:
            if reason:
                self.send_void(reason, self.selectors['release'])
            self.send_void(pool, self.selectors['drain'])

    def end(self, token):
        pool = self._pool()
        try:
            self.send_end(self.process, self.selectors['endActivity:'], token)
            self.send_void(token, self.selectors['release'])
        finally:
            self.send_void(pool, self.selectors['drain'])


class CaptureActivity:
    def __init__(self, backend_factory=None):
        self._factory = backend_factory or (lambda:_MacActivityBackend() if sys.platform == 'darwin' else None)
        self._backend = None
        self._initialized = False
        self._failed = False
        self._token = None
        self._lock = threading.Lock()

    @property
    def active(self):
        return self._token is not None

    def set_active(self, requested):
        with self._lock:
            if bool(requested) == self.active or self._failed:
                return
            try:
                if requested:
                    if not self._initialized:
                        self._backend = self._factory()
                        self._initialized = True
                    if self._backend is not None:
                        self._token = self._backend.begin()
                elif self._token is not None:
                    token, self._token = self._token, None
                    self._backend.end(token)
            except Exception:
                self._failed = True
                logger.exception('Could not update the scoped macOS video activity')
