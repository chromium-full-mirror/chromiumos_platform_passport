# Copyright 2025 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Provides a gRPC server to control Unigraf video testing hardware.

This module implements the VideoTesterService gRPC service, allowing clients
to discover, open, close, and configure Unigraf UCD series video testers
using the UniTAP library.
"""

import atexit
import contextlib
import ctypes
import fcntl
import functools
import gc
import glob
import inspect
import logging
import math
import os
import re
import struct
import tempfile
import threading
import time
import types
from typing import Any

# pylint: disable=import-error
from chromiumos.test.lab.api.passport import (
    video_tester_service_pb2 as video_pb2,
)
from chromiumos.test.lab.api.passport import (
    video_tester_service_pb2_grpc as video_pb2_grpc,
)
import grpc
from ucd import translate
import UniTAP

from utils import constants
from utils import log_functionality


# pylint: enable=import-error

_DEFAULT_LOCK_TIMEOUT_SEC = 90.0
# Frame encoding runs outside the UCD lock; keep UniTAP's native image libs
# single-threaded as they were when everything ran under the UCD lock.
_ENCODE_LOCK = threading.Lock()
# Netlink libusb built in the container to override libTSI's static udev copy.
_NETLINK_LIBUSB_PATH = "/opt/unigraf/libusb-1.0.so.0"


def _preload_netlink_libusb() -> None:
    """Loads netlink libusb globally so libTSI uses it over static udev."""
    if not os.path.exists(_NETLINK_LIBUSB_PATH):
        return
    try:
        ctypes.CDLL(_NETLINK_LIBUSB_PATH, mode=ctypes.RTLD_GLOBAL)
    except OSError as e:
        logging.warning("Failed to preload %s: %s", _NETLINK_LIBUSB_PATH, e)


def rsetattr(obj, attr, val):
    """Sets a dotted attribute on obj, or invokes it if it is a routine.

    UniTAP exposes bulk parameter setters as methods (e.g.
    select_all_rgb_colorimetry) alongside plain properties. Uses
    inspect.isroutine rather than callable so MagicMock test doubles
    still take the setattr path, and requires the target attribute to
    exist so typos or removed UniTAP fields fail loudly.
    """
    pre, _, post = attr.rpartition(".")
    target = rgetattr(obj, pre) if pre else obj
    existing = getattr(target, post)
    if inspect.isroutine(existing):
        return existing(val)
    return setattr(target, post, val)


def rgetattr(obj, attr, *args):
    def _getattr(obj, attr):
        return getattr(obj, attr, *args)

    return functools.reduce(_getattr, [obj] + attr.split("."))


def _get_lock_timeout(self, args, kwargs) -> tuple[Any, float]:
    """Extracts the gRPC context and lock acquisition timeout in seconds."""
    context = kwargs.get("context")
    if context is None and len(args) >= 2:
        context = args[1]
    default_timeout = min(
        float(getattr(self, "_LOCK_TIMEOUT_SEC", _DEFAULT_LOCK_TIMEOUT_SEC)),
        threading.TIMEOUT_MAX,
    )
    time_remaining_fn = getattr(context, "time_remaining", None)
    if callable(time_remaining_fn):
        try:
            remaining = time_remaining_fn()
            if (
                isinstance(remaining, (int, float))
                and not isinstance(remaining, bool)
                and math.isfinite(remaining)
            ):
                return context, min(default_timeout, max(0.0, float(remaining)))
        except Exception:  # pylint: disable=broad-except
            pass
    return context, default_timeout


def synchronized(func):
    """Serializes RPC and lifecycle calls on a UcdServer instance."""

    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        lock = getattr(self, "_lock", None)
        if lock is None:
            return func(self, *args, **kwargs)
        context, timeout = _get_lock_timeout(self, args, kwargs)
        if timeout <= 0:
            acquired = lock.acquire(blocking=False)
        else:
            acquired = lock.acquire(timeout=timeout)
        if not acquired:
            msg = (
                f"Timed out after {timeout:.2f}s waiting for UCD lock in"
                f" {func.__name__}"
            )
            logging.error(msg)
            if context is not None:
                context.set_code(grpc.StatusCode.DEADLINE_EXCEEDED)
                context.set_details(msg)
                context.abort(grpc.StatusCode.DEADLINE_EXCEEDED, msg)
            raise TimeoutError(msg)
        try:
            return func(self, *args, **kwargs)
        finally:
            lock.release()

    return wrapper


@contextlib.contextmanager
def temp_file_path(suffix: str = "", extra_suffixes: tuple[str, ...] = ()):
    """Creates a closed temporary file path and unlinks it on exit."""
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp_path = tmp.name
    try:
        yield tmp_path
    finally:
        for ext in ("",) + tuple(extra_suffixes):
            path = f"{tmp_path}{ext}"
            try:
                if os.path.exists(path):
                    os.unlink(path)
            except OSError as e:
                logging.debug("Failed to remove temp file %s: %s", path, e)


def _save_dsc_frame_as_bmp(frame, path: str) -> None:
    """Decodes a DSC frame into a BMP file with UniTAP's native libraries.

    Byte-identical to UniTAP's save_image_to_file, minus its Python glue that
    copies the frame byte by byte twice (about 8x slower, minutes on lab
    hosts for 8K) and never frees the decoded image (b/578947985).
    """
    # pylint: disable=import-outside-toplevel,import-error
    from UniTAP.libs.lib_dscl import dscl
    from UniTAP.libs.lib_dscl import dscl_types
    from UniTAP.libs.lib_uicl import uicl

    # UniTAP prepends the header unless b"DSCF" occurs anywhere in the data,
    # so a payload that happens to contain those bytes fails to decode.
    data = frame.data
    if not data.startswith(b"DSCF"):
        data = b"DSCF" + data
    encoded = dscl_types.DSCL_Image()
    encoded.DataSize = len(data)
    encoded.DataPtr = (ctypes.c_uint8 * len(data)).from_buffer_copy(data)
    decoded = dscl.DSCL_Decode(
        encoded,
        decode_simple422_to_444=frame.compression_info.is_simple_as_444,
    )
    try:
        result = uicl.UICL_SaveToFile(
            decoded, path, uicl.UICL_ImageFileFormat.FILE_FORMAT_BMP
        )
        if result < uicl.UICL_SUCCESS:
            raise RuntimeError(f"Saving decoded DSC frame failed: {result}")
    finally:
        uicl.UICL_FreeImage(decoded)


class UcdServer(video_pb2_grpc.VideoTesterServiceServicer):
    """Implements functionality common to all Unigraf video testers.

    Methods that need specialization:
    - SetLinkVideoTester
    - GetLinkVideoTester
    - HpdPulseVideoTester
    - AttachVideoTester
    - StartEventCapture
    - StopEventCapture
    - DrainEventCapture
    - _get_number_of_video_streams
    - _role_set_quirks
    """

    _TSI_DEVCAP_CONTROL = 0x210
    _TSI_DEVCAP_FLUSH_FX3 = 0x40000000
    _TSI_W_CAP_COMMAND = 0x301
    _TSI_CAP_CMD_START = 1
    _TSI_CAP_CMD_STOP = 2
    _TSI_CAP_CONFIG = 0x302
    _TSI_CAP_CONFIG_EVENT = 1 << 5
    _TSI_USBC_FLUSH_BULK_PIPES_W = 0x5002C004
    _TSI_VIDCAP_SIGNAL_CRC_R = 0x10380
    # FPGA FIFO counter is 8-bit (max 255); >=300 hangs.
    _MAX_CRC_FRAMES_PER_CALL = 240
    # ~60s at 60Hz; bounds UcdServer._lock hold time and response size.
    _MAX_CRC_FRAME_COUNT = 3600
    # Cap each live DrainEventCapture read to a single snapshot of at most this
    # many events so high-rate filters cannot hold UcdServer._lock indefinitely.
    _MAX_DRAIN_EVENTS = 4096
    _TSI_EVCAP_DATA_R = 0x365
    _TSI_EVCAP_COUNT_R = 0x366
    _TSI_EVCAP_CTRL = 0x367
    _EVT_TYPE_I2C = 2
    _EVT_TYPE_I2C_PLAIN_TEXT = 13
    _EVT_TYPE_HPD = 3
    _EVT_TYPE_DP_AUX = 5
    _EVT_TYPE_DP_MSA_CHG = 11
    _EVT_TYPE_DP_VBID_CHG = 12
    _EVT_TYPE_DP_LINK_PAT = 15
    _I2C_EVENT_TYPES = frozenset({_EVT_TYPE_I2C, _EVT_TYPE_I2C_PLAIN_TEXT})
    _NOTABLE_EVENT_TYPES = _I2C_EVENT_TYPES | frozenset(
        {
            _EVT_TYPE_HPD,
            _EVT_TYPE_DP_MSA_CHG,
            _EVT_TYPE_DP_VBID_CHG,
            _EVT_TYPE_DP_LINK_PAT,
        }
    )
    _MAX_NOTABLE_EVENT_BRIEFS = 20
    _ROLE_SELECT_RETRIES = 2
    # Minimum capture memory the device must report in its info string; 0
    # disables the check (overridden per device type).
    _MIN_CAPTURE_MEMORY_KIB = 0
    _SCREENSHOT_MAX_ATTEMPTS = 3
    _SCREENSHOT_LATCH_DELAY_SEC = 0.5
    _SCREENSHOT_RETRY_DELAY_SEC = 1.0
    _LOCK_TIMEOUT_SEC = _DEFAULT_LOCK_TIMEOUT_SEC
    _HW_RESET_INITIAL_WAIT_SEC = constants.UCD_HW_RESET_TIMEOUT_S
    _USB_REENUMERATION_SETTLE_SEC = 2.0
    _POWER_CYCLE_POLL_INTERVAL_SEC = 2.0
    _POWER_CYCLE_MAX_POLL_ATTEMPTS = 10
    _OPEN_BOOT_POLL_MAX_ATTEMPTS = 21
    _UNIGRAF_USB_VENDOR_IDS = ("16a6", "1992")
    _PDC_RESET_POLL_INTERVAL_SEC = 0.5
    _PDC_RESET_MAX_POLL_ATTEMPTS = 6

    @log_functionality.logger
    def __init__(self, device_name):
        self._lock = threading.RLock()
        self._dev = None
        self._serial = None
        self._role = None
        self._port_rx = None
        self._port_tx = None
        self._last_requested_role = None
        self._event_capture_active = False
        # Hardware timestamp (ns) of the last frame popped from the capturer.
        self._last_frame_timestamp_ns = None
        self._device_name = device_name

        # UniTAP disables its logger on import, which also stops TsiLib() from
        # registering libTSI's native log callback, so capture failures only
        # surface as "Minimum buffer size must be more than 0". Re-enable it
        # before TsiLib() and keep only libTSI errors to avoid log spam.
        tsi_logger = logging.getLogger("unitap")
        tsi_logger.disabled = False
        tsi_logger.handlers.clear()
        tsi_logger.propagate = True
        tsi_logger.setLevel(logging.ERROR)

        _preload_netlink_libusb()
        self._tsilib = UniTAP.TsiLib()
        atexit.register(self.__del__)

        logging.info("%sServer init done", self._device_name)

    # =========== Not implemented methods ===========
    def SetLinkVideoTester(self, request, context):
        """Sets advanced link parameters for a given video tester."""
        raise NotImplementedError("Method not implemented!")

    def GetLinkVideoTester(self, request, context):
        """Gets the current advanced link parameters."""
        raise NotImplementedError("Method not implemented!")

    def HpdPulseVideoTester(self, request, context):
        """Sends an HPD (Hot Plug Detect) pulse to a video tester."""
        raise NotImplementedError("Method not implemented!")

    def AttachVideoTester(self, request, context):
        """Simulates attaching/detaching."""
        raise NotImplementedError("Method not implemented!")

    def StartEventCapture(self, request, context):
        """Starts the event capture with the specified filters."""
        raise NotImplementedError("Method not implemented!")

    def StopEventCapture(self, request, context):
        """Stops the event capture and optionally gets the capture files."""
        raise NotImplementedError("Method not implemented!")

    def DrainEventCapture(self, request, context):
        """Drains buffered events and returns a summary without stopping.

        Reads at most 4,096 events per underlying Capturer per call; the
        rest stay in the tester buffer for the next drain or
        StopEventCapture. Aborts with FAILED_PRECONDITION if capture is not
        active or the ports are not initialized.
        """
        raise NotImplementedError("Method not implemented!")

    def _get_number_of_video_streams(self):
        raise RuntimeError("Method is not implemented!")

    def _role_set_quirks(self, role_to_set):
        raise RuntimeError("Method is not implemented!")

    # =========== Low-level UniTAP / libTSI SDK Interop ===========
    # pylint: disable=protected-access
    def _rescan_devices(self) -> None:
        """Refreshes libTSI's internal USB table when no handle is open."""
        if self._dev is not None:
            return
        tsi_mod = getattr(
            getattr(getattr(UniTAP, "libs", None), "lib_tsi", None),
            "tsi",
            None,
        )
        rescan_fn = getattr(tsi_mod, "TSIX_DEV_RescanDevices", None)
        if callable(rescan_fn):
            try:
                rescan_fn()
            except Exception as e:  # pylint: disable=broad-except
                logging.debug("TSIX_DEV_RescanDevices failed: %s", e)

    def _has_populated_role_list(self, dev=None) -> bool:
        """Returns False only if the device's internal role list is []."""
        target_dev = self._dev if dev is None else dev
        if target_dev is None:
            return False
        role_list = getattr(target_dev, "_TSIDevice__role_list", None)
        if isinstance(role_list, list) and not role_list:
            return False
        return True

    def _clear_sdk_role(self, dev=None) -> None:
        """Clears the cached role reference inside UniTAP DeviceIO."""
        target_dev = self._dev if dev is None else dev
        if target_dev is None:
            return
        try:
            target_dev._TSIDevice__io.set_role(None)
        except Exception as e:  # pylint: disable=broad-except
            logging.debug("Failed to clear SDK role reference: %s", e)

    def _get_fw_info(self) -> str:
        """Reads the prepared firmware version from the open UCD handle."""
        return self._dev._TSIDevice__io.get_prepared_fw_info()

    def _write_device_io_reg(self, reg: int, val: int) -> None:
        """Writes a 32-bit device-level TSI configuration item."""
        self._dev._TSIDevice__io.set(reg, val)

    def _flush_fx3(self) -> None:
        """Flushes the Cypress FX3 USB bulk endpoints via TSI control."""
        if self._dev is None:
            return
        try:
            self._write_device_io_reg(
                self._TSI_DEVCAP_CONTROL,
                self._TSI_DEVCAP_FLUSH_FX3,
            )
        except Exception as e:  # pylint: disable=broad-except
            logging.debug(
                "Failed to flush FX3 status on %s: %s", self._serial, e
            )

    def _reset_device_io(self) -> None:
        """Issues an in-band NIOS/FPGA reset via TSI_DEVICE_HW_RESET."""
        self._dev._TSIDevice__io.reset()

    def _get_rx_port_io(self):
        """Returns the underlying PortIO instance for the RX port, if any."""
        return self._get_port_io(self._port_rx)

    @staticmethod
    def _get_port_io(port):
        """Returns the underlying PortIO instance for port, if any."""
        if port is None:
            return None
        port_dict = getattr(port, "__dict__", {})
        if "_TSIPort__io" in port_dict:
            return port._TSIPort__io
        return getattr(port, "_Port__io", None) or getattr(
            port, "_TSIPort__io", None
        )

    def _clear_sdk_capturer_buffers(self) -> None:
        """Clears UniTAP's internal bulk buffer and video memory manager."""
        if self._dev is None:
            return
        try:
            self._dev._TSIDevice__capturer.clear_bulk_buffer()
        except Exception as e:  # pylint: disable=broad-except
            logging.debug("Failed to clear bulk buffer during reset: %s", e)
        try:
            self._dev._TSIDevice__memory_manager.reset()
        except Exception as e:  # pylint: disable=broad-except
            logging.debug(
                "Failed to reset video memory manager during reset: %s", e
            )

    @staticmethod
    def _get_event_capturer_buffer(event_capturer) -> list[Any] | None:
        """Returns a copy of the pending event buffer from an EventCapturer."""
        res = getattr(event_capturer, "_EventCapturer__result", None)
        buf = getattr(res, "buffer", None)
        if isinstance(buf, list):
            return list(buf)
        return None

    @staticmethod
    def _restore_event_capturer_buffer(
        event_capturer, saved_events: list[Any]
    ) -> None:
        """Prepends previously saved events back onto an EventCapturer."""
        res = getattr(event_capturer, "_EventCapturer__result", None)
        buf = getattr(res, "buffer", None)
        if isinstance(buf, list):
            buf[:0] = saved_events

    @staticmethod
    def _update_event_capturer_fw_version(port, fw_version: str) -> None:
        """Updates the cached ucd_fw_version string inside EventCapturer."""
        if port is None:
            return
        fw_dict = getattr(port.event_capturer, "_EventCapturer__fw_info", None)
        if isinstance(fw_dict, dict):
            # Same sanitizing UniTAP 3.12 applies before HTML substitution.
            fw_dict["ucd_fw_version"] = fw_version.replace("\r\n", "")

    @staticmethod
    def _save_event_report_html(capture_result, path: str) -> None:
        """Saves event HTML, writing the FW header even if buffer is empty.

        Raises:
            RuntimeError: buffer has events but UniTAP wrote no HTML at path.
        """
        # Truncate so leftover bytes cannot pass for a fresh report below.
        with open(path, "wb"):
            pass
        capture_result.save_to_file_all_events(
            file_format=UniTAP.EventFileFormat.HTML, path=path
        )
        if os.path.exists(path) and os.path.getsize(path) > 0:
            return
        if capture_result.buffer:
            raise RuntimeError(
                "Event HTML report was not written despite"
                f" {len(capture_result.buffer)} buffered events"
            )
        # TODO(b/597751564): Remove once UniTAP writes HTML headers for
        # empty buffers. UniTAP 3.12 writes nothing on an empty buffer (e.g.
        # after DrainEventCapture), dropping the FW version header.
        event_utils = UniTAP.dev.ports.modules.capturer.event.event_utils
        event_utils.save_to_html_file(
            path=path,
            events=[],
            fw_info=capture_result._ResultEventObject__fw_info,
            long_type_string=False,
        )

    @staticmethod
    def _is_tsi_reply(res) -> bool:
        """True if res looks like a DeviceIO (TSI_RESULT, value, ...) tuple."""
        return (
            isinstance(res, tuple)
            and len(res) >= 2
            and isinstance(res[0], int)
            and not isinstance(res[0], bool)
        )

    @staticmethod
    def _checked_evcap_get(device_io, reg: int, *args) -> tuple:
        """Reads an event capture register, raising on TSI_RESULT < 0."""
        res = device_io.get(reg, *args)
        if res[0] < 0:
            raise RuntimeError(f"TSI read 0x{reg:X} failed with error {res[0]}")
        return res

    @classmethod
    def _stop_event_capturers(cls, event_capturers) -> None:
        """Stops event capture, raising if the tester rejects the stop.

        UniTAP's EventCapturer.stop() drops the TSI_EVCAP_CTRL write result,
        so a dead tester (or a failed stop that keeps events streaming into
        the unbounded pop_all_elements_as_result_object()) looks like an
        empty capture. Write it checked first, once per shared Capturer.
        """
        seen_capturers: list[Any] = []
        for event_capturer in event_capturers:
            capturer = getattr(event_capturer, "_EventCapturer__capturer", None)
            device_io = getattr(capturer, "device", None)
            if callable(getattr(device_io, "set", None)) and cls._first_use(
                capturer, seen_capturers
            ):
                rc = device_io.set(cls._TSI_EVCAP_CTRL, 0)
                if cls._is_tsi_error(rc):
                    raise RuntimeError(
                        f"Stopping event capture failed with error {rc}"
                    )
            event_capturer.stop()

    @staticmethod
    def _first_use(capturer, seen_capturers: list[Any]) -> bool:
        """True, and records capturer, the first time a Capturer is seen.

        One Capturer can back several ports (TX and RX on UCD-500).
        """
        if any(capturer is seen for seen in seen_capturers):
            return False
        seen_capturers.append(capturer)
        return True

    @staticmethod
    def _evcap_device_io(event_capturer) -> tuple[Any, Any]:
        """Returns (Capturer, DeviceIO or None) behind an EventCapturer."""
        capturer = getattr(event_capturer, "_EventCapturer__capturer", None)
        device_io = getattr(capturer, "device", None)
        if not callable(getattr(device_io, "get", None)):
            device_io = None
        return capturer, device_io

    @staticmethod
    def _is_tsi_error(rc) -> bool:
        """True if rc is a negative TSI_RESULT code."""
        return isinstance(rc, int) and not isinstance(rc, bool) and rc < 0

    @classmethod
    def _configure_event_capturer_checked(
        cls, event_capturer, event_filter, port_io
    ) -> None:
        """Configures event_capturer, raising if the tester rejects a filter.

        UniTAP's configure_capturer() drops the TSI_RESULT of each
        TSIX_TS_SetPortConfigItem write, so a rejected write leaves stale
        filters behind a capture that looks configured. Repeat the same
        writes through the port's PortIO (same device handle and port
        index), checked. Skips the check if the filter or IO is unknown.
        """
        event_capturer.configure_capturer(event_filter)
        items = getattr(event_filter, "additional_filter", None)
        control_ci = getattr(event_filter, "_control_ci", None)
        if (
            port_io is None
            or not isinstance(items, list)
            or not isinstance(control_ci, int)
        ):
            return
        writes = [(item.ci_control, item.value) for item in items]
        writes.append((control_ci, event_filter.config))
        for ci, value in writes:
            rc = port_io.set(
                ci,
                value,
                ctypes.c_uint32,
                data_count=len(value) if isinstance(value, list) else 1,
            )
            if cls._is_tsi_error(rc):
                raise RuntimeError(f"Event filter write 0x{ci:X} failed ({rc})")

    @classmethod
    def _verify_event_capture_started(cls, event_capturers) -> None:
        """Raises RuntimeError unless the tester reports event capture on.

        UniTAP's EventCapturer.start() drops the TSI_RESULT of its writes,
        so a dead tester or a rejected start looks like a running capture
        that never sees events. Reads TSI_EVCAP_CTRL and TSI_CAP_CONFIG back
        once per shared Capturer (skipping IO it cannot read); on failure,
        stops every capturer (best effort) before raising. Capturer.status
        is not checked: libTSI rejects TSI_W_CAP_COMMAND start (-39) for an
        event-only capture, so it is never Running here.
        """
        seen_capturers: list[Any] = []
        error = None
        for event_capturer in event_capturers:
            capturer, device_io = cls._evcap_device_io(event_capturer)
            if (
                not cls._first_use(capturer, seen_capturers)
                or device_io is None
            ):
                continue
            ctrl = device_io.get(cls._TSI_EVCAP_CTRL, ctypes.c_uint32)
            config = device_io.get(cls._TSI_CAP_CONFIG, ctypes.c_uint32)
            if not (cls._is_tsi_reply(ctrl) and cls._is_tsi_reply(config)):
                continue
            if ctrl[0] < 0 or config[0] < 0:
                error = f"TSI read failed ({ctrl[0]}, {config[0]})"
            elif (ctrl[1] & 0xFF) != 1 or not (
                config[1] & cls._TSI_CAP_CONFIG_EVENT
            ):
                error = (
                    f"tester reports TSI_EVCAP_CTRL=0x{ctrl[1]:X},"
                    f" TSI_CAP_CONFIG=0x{config[1]:X}"
                )
            if error:
                break
        if error is None:
            return
        for event_capturer in event_capturers:
            try:
                event_capturer.stop()
            except Exception as e:  # pylint: disable=broad-except
                logging.warning("Failed to stop event capture: %s", e)
        raise RuntimeError(f"Starting event capture failed: {error}")

    @classmethod
    def _read_events_checked(cls, device_io, max_events) -> list[Any] | None:
        """Reads pending events via TSI_EVCAP_COUNT_R / TSI_EVCAP_DATA_R.

        UniTAP's Capturer drops negative TSI_RESULT codes, turning a dead
        tester into an empty, truncated or zero-filled read, so read the
        registers directly and raise on errors. Reads a snapshot of at most
        max_events (None: all of it). Returns None if the IO is unknown.
        """
        res = device_io.get(cls._TSI_EVCAP_COUNT_R, ctypes.c_uint32)
        if not cls._is_tsi_reply(res):
            return None
        if res[0] < 0:
            raise RuntimeError(
                f"TSI read 0x{cls._TSI_EVCAP_COUNT_R:X} failed"
                f" with error {res[0]}"
            )
        available = res[1]
        to_read = (
            available if max_events is None else min(available, max_events)
        )
        if available > to_read:
            logging.warning(
                "Event buffer has %d pending events; draining capped batch"
                " of %d",
                available,
                to_read,
            )
        events: list[Any] = []
        for _ in range(to_read):
            size = cls._checked_evcap_get(
                device_io, cls._TSI_EVCAP_DATA_R, None, 0
            )[0]
            if size <= 0:
                break
            # DeviceIO (TSIX) returns a raw c_ubyte array, or an int when
            # size == 1.
            rc, raw = cls._checked_evcap_get(
                device_io, cls._TSI_EVCAP_DATA_R, ctypes.c_ubyte, size
            )[:2]
            if rc <= 0:
                break
            data = [raw] if isinstance(raw, int) else raw[:rc]
            events.append(types.SimpleNamespace(data=bytearray(data)))
        return events

    @classmethod
    def _read_events_once(
        cls, event_capturers, max_events
    ) -> list[list[Any] | None]:
        """Returns checked reads per EventCapturer, one per shared Capturer.

        Later ports on an already read Capturer get []. None means the IO
        is unknown and the caller must fall back to UniTAP.
        """
        read_capturers: list[Any] = []
        per_capturer: list[list[Any] | None] = []
        for event_capturer in event_capturers:
            capturer, device_io = cls._evcap_device_io(event_capturer)
            events = None
            if device_io is not None:
                if any(capturer is seen for seen in read_capturers):
                    events = []
                else:
                    events = cls._read_events_checked(device_io, max_events)
                    if events is not None:
                        read_capturers.append(capturer)
            per_capturer.append(events)
        return per_capturer

    @classmethod
    def _stop_and_pop_event_results(cls, event_capturers) -> list[Any]:
        """Stops event capture and pops one result object per EventCapturer.

        Once the checked stop succeeds the buffer is finite, so it is read
        whole with checked TSI reads into a fresh ResultEventObject sharing
        the capturer's fw_info dict (for the HTML report), instead of
        UniTAP's pop_all_elements_as_result_object(), which silently
        truncates on a USB failure. A Capturer shared by several ports is
        read once.
        """
        cls._stop_event_capturers(event_capturers)
        results: list[Any] = []
        for event_capturer, events in zip(
            event_capturers, cls._read_events_once(event_capturers, None)
        ):
            if events is None:
                results.append(
                    event_capturer.pop_all_elements_as_result_object()
                )
                continue
            result = event_capturer.capture_result
            fw_info = getattr(event_capturer, "_EventCapturer__fw_info", None)
            if isinstance(fw_info, dict) and result is not None:
                # Fresh, like UniTAP's pop: ResultEventObject keeps stale
                # parsed events after a failed save_to_file_all_events().
                result = type(result)(fw_info)
            result.buffer[:] = events
            results.append(result)
        return results

    @classmethod
    def _drain_event_capturers(cls, event_capturers) -> list[Any]:
        """Drains a bounded snapshot of buffered events from event_capturers.

        UniTAP's pop_all_elements_as_result_object() loops while
        get_available_events_count() > 0 with no cap, which can spin
        indefinitely under high-rate filters (HDMI InfoFrames, DP SDP/AUX)
        while holding UcdServer._lock. Snapshot the pending count once and cap
        to _MAX_DRAIN_EVENTS per underlying Capturer instead. Registers are
        read directly because UniTAP's Capturer drops negative TSI_RESULT
        codes, turning a dead tester into an empty or zero-filled drain.
        """
        drained: list[Any] = []
        for event_capturer, events in zip(
            event_capturers,
            cls._read_events_once(event_capturers, cls._MAX_DRAIN_EVENTS),
        ):
            if events is not None:
                drained.extend(events)
                continue
            logging.warning(
                "UniTAP EventCapturer internals changed; draining without the"
                " %d-event cap",
                cls._MAX_DRAIN_EVENTS,
            )
            drained.extend(
                event_capturer.pop_all_elements_as_result_object().buffer
            )
        return drained

    def _remove_from_tsilib_device_list(self, dev) -> None:
        """Ensures a closed TSIDevice is removed from TsiLib's device list."""
        try:
            dev_list = getattr(self._tsilib, "_TsiLib__device_list", None)
            if isinstance(dev_list, list) and dev in dev_list:
                dev_list.remove(dev)
        except Exception as e:  # pylint: disable=broad-except
            logging.debug(
                "Failed to remove device from TsiLib device list: %s", e
            )

    # pylint: enable=protected-access

    # =========== Device Handle & Capture Lifecycle ===========
    def _open_device(self, serial: str):
        """Rescans libTSI USB descriptors and opens the requested UCD serial."""
        if self._dev is not None:
            self._close_device()
        self._rescan_devices()
        self._dev = self._tsilib.open(serial)
        return self._dev

    def _stop_active_capturers(self) -> None:
        """Stops any active event or video capturers on RX and TX ports."""
        self._event_capture_active = False
        for port in (self._port_rx, self._port_tx):
            if port is not None:
                for attr in ("event_capturer", "video_capturer"):
                    try:
                        getattr(port, attr).stop()
                    except Exception as e:  # pylint: disable=broad-except
                        logging.debug(
                            "Failed to stop %s during close: %s", attr, e
                        )

    def _close_device(self) -> None:
        """Stops active capturers and closes the current UCD handle."""
        self._stop_active_capturers()
        self._port_rx = None
        self._port_tx = None
        self._role = None
        if self._dev is not None:
            dev = self._dev
            self._dev = None
            try:
                dev.opf_handler = None
            except Exception as e:  # pylint: disable=broad-except
                logging.debug("Failed to clear opf_handler before close: %s", e)
            self._clear_sdk_role(dev)
            try:
                self._tsilib.close(dev)
            except Exception as e:  # pylint: disable=broad-except
                logging.warning(
                    "Error closing UCD device %s (%s); clearing handle anyway.",
                    self._serial,
                    e,
                )
            self._remove_from_tsilib_device_list(dev)
            del dev
            gc.collect()

    def _resume_event_capture_if_active(self) -> None:
        """Re-arms FPGA event capture if video_capturer.stop() halted it."""
        if not self._event_capture_active:
            return
        port_io = self._get_rx_port_io()
        if port_io is not None:
            try:
                port_io.set(self._TSI_W_CAP_COMMAND, self._TSI_CAP_CMD_START)
            except Exception as e:  # pylint: disable=broad-except
                logging.debug(
                    "Failed to re-arm event capture after video stop: %s", e
                )

    @classmethod
    def _summarize_events(cls, events) -> video_pb2.EventCaptureSummary:
        """Counts buffered event packets by header type and extracts briefs.

        HPD and DP link briefs take priority; HDMI I2C briefs fill only the
        slots they leave free. Briefs stay in buffer order.
        """
        summary = video_pb2.EventCaptureSummary()
        # (buffer index, type, packet); I2C kept apart so DDC bursts cannot
        # crowd HPD and DP link events out of the 20 briefs.
        notable_raw: list[tuple[int, int, bytes]] = []
        i2c_raw: list[tuple[int, int, bytes]] = []

        for ev in events:
            data = getattr(ev, "data", None)
            if not isinstance(data, (bytes, bytearray, memoryview)):
                continue
            if len(data) < 24:
                continue
            raw_bytes = bytes(data)
            # 12B TSI header + >=12B payload; type is low byte of dword 5.
            ptype = struct.unpack_from("<I", raw_bytes, 20)[0] & 0xFF
            summary.total_events += 1

            if ptype == UcdServer._EVT_TYPE_HPD:
                summary.hpd_events += 1
            elif ptype == UcdServer._EVT_TYPE_DP_MSA_CHG:
                summary.dp_msa_change_events += 1
            elif ptype == UcdServer._EVT_TYPE_DP_VBID_CHG:
                summary.dp_vbid_change_events += 1
            elif ptype == UcdServer._EVT_TYPE_DP_LINK_PAT:
                summary.dp_link_pattern_events += 1
            elif ptype == UcdServer._EVT_TYPE_DP_AUX:
                summary.dp_aux_events += 1
            elif ptype in UcdServer._I2C_EVENT_TYPES:
                summary.hdmi_i2c_events += 1
            else:
                summary.other_events += 1

            if ptype in UcdServer._NOTABLE_EVENT_TYPES:
                bucket = (
                    i2c_raw
                    if ptype in UcdServer._I2C_EVENT_TYPES
                    else notable_raw
                )
                if len(bucket) < UcdServer._MAX_NOTABLE_EVENT_BRIEFS:
                    bucket.append((summary.total_events, ptype, raw_bytes))

        free = UcdServer._MAX_NOTABLE_EVENT_BRIEFS - len(notable_raw)
        notable_raw = sorted(notable_raw + i2c_raw[:free])
        if notable_raw:
            briefs: list[str] = []
            try:
                # UniTAP may be a MagicMock in unit tests without submodules.
                tsi_mod = getattr(
                    getattr(getattr(UniTAP, "libs", None), "lib_tsi", None),
                    "tsi",
                    None,
                )
                parser_cls = getattr(tsi_mod, "TSIEventParser", None)
                if parser_cls is None:
                    # pylint: disable=import-outside-toplevel,import-error
                    from UniTAP.libs.lib_tsi import tsi as tsi_mod

                    parser_cls = tsi_mod.TSIEventParser

                with parser_cls() as parser:
                    for _, ptype, raw_bytes in notable_raw:
                        brief = ""
                        try:
                            res = parser.parse(raw_bytes, to_dict=True)
                            if (
                                cls._is_tsi_reply(res)
                                and res[0] >= 0
                                and isinstance(res[1], dict)
                            ):
                                ev_type = str(res[1].get("type") or "").strip()
                                ev_brief = str(
                                    res[1].get("brief") or ""
                                ).strip()
                                if ptype == cls._EVT_TYPE_I2C_PLAIN_TEXT:
                                    # libTSI: brief is the constant "I2C
                                    # Plain text"; content is "Message:\n.."
                                    msg = str(res[1].get("content") or "")
                                    msg = msg.removeprefix("Message:").strip()
                                    ev_brief = msg or ev_brief
                                # libTSI wraps I2C hex dumps every 16 bytes.
                                if ev_brief and ptype in cls._I2C_EVENT_TYPES:
                                    ev_brief = ev_brief.splitlines()[0].strip()
                                brief = ": ".join(
                                    part for part in (ev_type, ev_brief) if part
                                )
                        except Exception:  # pylint: disable=broad-except
                            brief = ""
                        briefs.append(brief or f"type={ptype}")
            except Exception:  # pylint: disable=broad-except
                briefs = [f"type={ptype}" for _, ptype, _ in notable_raw]
            summary.notable_event_briefs.extend(briefs)

        return summary

    def _reset_video_capturer_pipeline(self) -> None:
        """Force-clears the video capturer pipeline and FPGA capture state."""
        if self._port_rx is None:
            return

        running_status = getattr(
            getattr(UniTAP, "EventCaptureStatus", None), "Running", object()
        )
        active_event_capturers = []
        for port in (self._port_rx, self._port_tx):
            event_capturer = getattr(port, "event_capturer", None)
            if (
                event_capturer is not None
                and getattr(event_capturer, "status", None) == running_status
            ):
                try:
                    saved_events = self._get_event_capturer_buffer(
                        event_capturer
                    )
                    event_capturer.stop()
                    active_event_capturers.append(
                        (event_capturer, saved_events)
                    )
                except Exception as e:  # pylint: disable=broad-except
                    logging.debug(
                        "Failed to stop event_capturer during reset: %s", e
                    )

        try:
            self._port_rx.video_capturer.stop()
        except Exception as e:  # pylint: disable=broad-except
            logging.debug("Failed to stop video_capturer during reset: %s", e)

        port_io = self._get_rx_port_io()
        if port_io is not None:
            for reg, val in (
                (self._TSI_CAP_CONFIG, 0),
                (self._TSI_W_CAP_COMMAND, self._TSI_CAP_CMD_STOP),
                (self._TSI_USBC_FLUSH_BULK_PIPES_W, 1),
            ):
                try:
                    port_io.set(reg, val)
                except Exception as e:  # pylint: disable=broad-except
                    logging.debug(
                        "Failed to write TSI reg %#x=%#x during capturer"
                        " reset: %s",
                        reg,
                        val,
                        e,
                    )

        self._clear_sdk_capturer_buffers()

        if (
            self._port_rx.video_capturer.status
            != UniTAP.VideoCaptureStatus.Idle
        ):
            try:
                try:
                    self._start_live_capture(
                        self._port_rx.video_capturer, stream_number=0
                    )
                finally:
                    self._port_rx.video_capturer.stop()
                time.sleep(0.2)
            except Exception as e:  # pylint: disable=broad-except
                logging.debug(
                    "Failed 0-frame pulse during capturer reset: %s", e
                )

        for event_capturer, saved_events in active_event_capturers:
            try:
                event_capturer.start()
                if saved_events:
                    self._restore_event_capturer_buffer(
                        event_capturer, saved_events
                    )
            except Exception as e:  # pylint: disable=broad-except
                logging.debug(
                    "Failed to restart event_capturer after reset: %s", e
                )

        self._resume_event_capture_if_active()

    def _ensure_video_capturer_idle(self) -> None:
        """Ensures the video capturer is Idle, stopping it if needed."""
        if self._port_rx is None:
            return
        current_status = self._port_rx.video_capturer.status
        if current_status != UniTAP.VideoCaptureStatus.Idle:
            logging.warning(
                "Video capturer is not idle (status: %s), attempting to reset",
                current_status,
            )
            try:
                self._port_rx.video_capturer.stop()
                time.sleep(0.2)
            except Exception as e:  # pylint: disable=broad-except
                logging.debug("Non-fatal error resetting capturer: %s", e)

            current_status = self._port_rx.video_capturer.status
            if current_status != UniTAP.VideoCaptureStatus.Idle:
                self._reset_video_capturer_pipeline()
                current_status = self._port_rx.video_capturer.status

            if current_status != UniTAP.VideoCaptureStatus.Idle:
                raise RuntimeError(
                    f"Video capturer is not idle (status: {current_status})"
                )

    # =========== Firmware Validation & Role Recovery Engine ===========
    def _get_active_fw_components(self, role=None) -> list[str]:
        """Returns the firmware component names active for the given role."""
        target_role = self._role if role is None else role
        fw_components = ["UX", "UF"]
        if hasattr(target_role, "pdcrx"):
            fw_components.append("PDRX")
        if hasattr(target_role, "pdctx"):
            fw_components.append("PDTX")
        return fw_components

    def _get_corrupted_fw_components(
        self, fw_info: str, role=None
    ) -> list[str]:
        """Returns active firmware components reporting 0.0.0 (or EMPTY)."""
        if not isinstance(fw_info, str):
            return []
        if not fw_info:
            return ["EMPTY"]
        corrupted = []
        for comp in self._get_active_fw_components(role):
            if re.search(rf"\b{comp}:\s*0\.0\.0(?:\.0)?\b", fw_info):
                corrupted.append(comp)
        return corrupted

    def _is_capture_memory_degraded(self, fw_info: str) -> bool:
        """Returns True if fw_info reports less capture memory than expected."""
        match = re.search(r"(\d+)\s*KiB", fw_info or "")
        return (
            bool(match) and int(match.group(1)) < self._MIN_CAPTURE_MEMORY_KIB
        )

    def _is_benign_ux_only_corruption(self, fw_info: str, role=None) -> bool:
        """Checks if only UX is 0.0.0 while UF and active PD are healthy."""
        if not isinstance(fw_info, str):
            return False
        if self._get_corrupted_fw_components(fw_info, role) != ["UX"]:
            return False
        for comp in self._get_active_fw_components(role):
            if comp == "UX":
                continue
            if not re.search(rf"\b{comp}:\s*\d+\.\d+\.\d+", fw_info):
                return False
        return True

    def _recover_corrupted_fw_in_place(
        self, fw_info: str, corrupted: list[str]
    ) -> tuple[str, list[str]]:
        """Attempts in-place recovery of corrupted PD or FX3 firmware state."""
        if "UF" not in corrupted and "EMPTY" not in corrupted:
            pd_controllers = (
                ("PDRX", "pdcrx", "RX"),
                ("PDTX", "pdctx", "TX"),
            )
            for comp, attr, label in pd_controllers:
                if comp in corrupted and hasattr(self._role, attr):
                    logging.warning(
                        "UCD %s reported %s: 0.0.0 (%s); resetting %s PD"
                        " controller in place.",
                        self._serial,
                        comp,
                        fw_info,
                        label,
                    )
                    try:
                        getattr(self._role, attr).controls.reset()
                        for attempt in range(self._PDC_RESET_MAX_POLL_ATTEMPTS):
                            time.sleep(self._PDC_RESET_POLL_INTERVAL_SEC)
                            post_fw_info = self._get_fw_info()
                            still_corrupted = self._get_corrupted_fw_components(
                                post_fw_info, self._role
                            )
                            if (
                                comp not in still_corrupted
                                and attr not in still_corrupted
                            ):
                                logging.info(
                                    "UCD %s %s recovered healthy firmware after"
                                    " %.1fs: %s",
                                    self._serial,
                                    attr,
                                    (attempt + 1)
                                    * self._PDC_RESET_POLL_INTERVAL_SEC,
                                    post_fw_info,
                                )
                                break
                        else:
                            logging.warning(
                                "UCD %s %s remained corrupted after %.1fs"
                                " reset polling.",
                                self._serial,
                                attr,
                                self._PDC_RESET_MAX_POLL_ATTEMPTS
                                * self._PDC_RESET_POLL_INTERVAL_SEC,
                            )
                        fw_info = post_fw_info
                        corrupted = still_corrupted
                    except Exception as e:  # pylint: disable=broad-except
                        logging.debug(
                            "Failed to reset %s on %s: %s",
                            attr,
                            self._serial,
                            e,
                        )

        if "UX" in corrupted:
            self._flush_fx3()

        return fw_info, corrupted

    @staticmethod
    def _resolve_usb_dev_dir(sys_path: str) -> str:
        """Normalizes a sysfs USB file or directory path to its device dir."""
        if os.path.basename(sys_path) in ("serial", "idVendor", "product"):
            return os.path.dirname(sys_path)
        return sys_path

    def _reset_usb_dev_dir(
        self, dev_dir: str, label: str, settle_delay_sec: float
    ) -> bool:
        """Resets a sysfs USB device directory via ioctl or authorized sysfs."""
        bus_path = os.path.join(dev_dir, "busnum")
        dev_num_path = os.path.join(dev_dir, "devnum")
        try:
            with (
                open(bus_path, "r", encoding="utf-8") as f_bus,
                open(dev_num_path, "r", encoding="utf-8") as f_dev,
            ):
                busnum = int(f_bus.read().strip())
                devnum = int(f_dev.read().strip())

            dev_path = f"/dev/bus/usb/{busnum:03d}/{devnum:03d}"
            logging.info(
                "Hardware resetting USB node %s for %s using ioctl",
                dev_path,
                label,
            )

            usbdevfs_reset = 21780
            fd = os.open(dev_path, os.O_WRONLY)
            try:
                fcntl.ioctl(fd, usbdevfs_reset, 0)
            finally:
                os.close(fd)

            if settle_delay_sec > 0:
                time.sleep(settle_delay_sec)
            return True
        except (OSError, ValueError) as e:
            logging.debug(
                "Transient error opening USB ioctl path for %s: %s",
                dev_dir,
                e,
            )
            auth_path = os.path.join(dev_dir, "authorized")
            try:
                with open(auth_path, "w", encoding="utf-8") as f_auth:
                    f_auth.write("0")
                time.sleep(0.5)
                with open(auth_path, "w", encoding="utf-8") as f_auth:
                    f_auth.write("1")
                if settle_delay_sec > 0:
                    time.sleep(settle_delay_sec)
                return True
            except OSError as auth_err:
                logging.debug(
                    "Fallback sysfs authorized toggle failed for %s: %s",
                    dev_dir,
                    auth_err,
                )
        return False

    @log_functionality.logger
    def _force_usb_reenumeration(
        self,
        serial_number: str | None = None,
        settle_delay_sec: float | None = None,
    ) -> bool:
        """Issues a USBDEVFS_RESET ioctl directly to the device node block.

        This does not require write privileges to /sys (which is often mounted
        read-only in containers) - it only requires write access to the specific
        character device (e.g., /dev/bus/usb/XXX/YYY) which Docker strictly
        permits via cgroups. It drops all lingering handles, unbinds the driver,
        bounces the hardware, and re-enumerates it in place without altering the
        devnum.

        Args:
            serial_number: Optional UCD serial number to match in sysfs.
            settle_delay_sec: Optional post-reset settle delay in seconds.

        Returns:
            True if a matching USB device node was reset, False otherwise.
        """
        if settle_delay_sec is None:
            settle_delay_sec = self._USB_REENUMERATION_SETTLE_SEC

        attempted_dirs: set[str] = set()
        if serial_number:
            target_serial = serial_number.strip().upper()
            for sys_path in glob.glob("/sys/bus/usb/devices/*/serial"):
                try:
                    dev_dir = self._resolve_usb_dev_dir(sys_path)
                    serial_path = os.path.join(dev_dir, "serial")
                    with open(serial_path, "r", encoding="utf-8") as f:
                        if f.read().strip().upper() != target_serial:
                            continue
                    vendor_path = os.path.join(dev_dir, "idVendor")
                    try:
                        with open(vendor_path, "r", encoding="utf-8") as f_ven:
                            if (
                                f_ven.read().strip().lower()
                                not in self._UNIGRAF_USB_VENDOR_IDS
                            ):
                                continue
                    except OSError:
                        pass

                    attempted_dirs.add(dev_dir)
                    if self._reset_usb_dev_dir(
                        dev_dir, f"serial {serial_number}", settle_delay_sec
                    ):
                        return True
                except OSError as e:
                    logging.debug(
                        "Transient error reading sysfs serial %s: %s",
                        sys_path,
                        e,
                    )

        target_model = self._device_name.replace("-", "").lower()
        for sys_path in glob.glob("/sys/bus/usb/devices/*/idVendor"):
            try:
                dev_dir = self._resolve_usb_dev_dir(sys_path)
                if dev_dir in attempted_dirs:
                    continue
                vendor_path = os.path.join(dev_dir, "idVendor")
                with open(vendor_path, "r", encoding="utf-8") as f_ven:
                    if (
                        f_ven.read().strip().lower()
                        not in self._UNIGRAF_USB_VENDOR_IDS
                    ):
                        continue

                if serial_number:
                    serial_path = os.path.join(dev_dir, "serial")
                    try:
                        with open(serial_path, "r", encoding="utf-8") as f_ser:
                            dev_serial = f_ser.read().strip()
                        if (
                            dev_serial
                            and dev_serial.upper()
                            != serial_number.strip().upper()
                        ):
                            continue
                    except OSError:
                        pass

                product_path = os.path.join(dev_dir, "product")
                product = ""
                try:
                    with open(product_path, "r", encoding="utf-8") as f_prod:
                        product = f_prod.read().strip()
                except OSError:
                    pass

                if product:
                    if target_model not in product.replace("-", "").lower():
                        continue
                elif not serial_number:
                    continue

                attempted_dirs.add(dev_dir)
                if self._reset_usb_dev_dir(
                    dev_dir, f"Unigraf {self._device_name}", settle_delay_sec
                ):
                    return True
            except OSError as e:
                logging.debug(
                    "Transient error reading sysfs idVendor %s: %s",
                    sys_path,
                    e,
                )

        if serial_number:
            logging.warning(
                "Failed to locate/reset USB device node for serial %s",
                serial_number,
            )
        else:
            logging.debug(
                "No matching %s USB device node found to reset",
                self._device_name,
            )
        return False

    def _scan_sysfs_matching_serials(self) -> list[str]:
        """Scans sysfs USB devices for matching Unigraf model serials."""
        target_model = self._device_name.replace("-", "").lower()
        serials: list[str] = []
        seen_dirs: set[str] = set()
        for sys_path in glob.glob("/sys/bus/usb/devices/*/idVendor"):
            try:
                dev_dir = self._resolve_usb_dev_dir(sys_path)
                if dev_dir in seen_dirs:
                    continue
                seen_dirs.add(dev_dir)
                vendor_path = os.path.join(dev_dir, "idVendor")
                with open(vendor_path, "r", encoding="utf-8") as f_ven:
                    if (
                        f_ven.read().strip().lower()
                        not in self._UNIGRAF_USB_VENDOR_IDS
                    ):
                        continue
                product_path = os.path.join(dev_dir, "product")
                with open(product_path, "r", encoding="utf-8") as f_prod:
                    product = f_prod.read().strip()
                if (
                    not product
                    or target_model not in product.replace("-", "").lower()
                ):
                    continue
                serial_path = os.path.join(dev_dir, "serial")
                with open(serial_path, "r", encoding="utf-8") as f_ser:
                    dev_serial = f_ser.read().strip().upper()
                if dev_serial and dev_serial not in serials:
                    serials.append(dev_serial)
            except OSError:
                continue
        return serials

    def _hard_reset_and_reopen(self, serial: str, context=None) -> None:
        """Executes in-band NIOS reset, bounces USB, and polls until reopen."""
        if self._dev is not None:
            try:
                logging.info(
                    "Attempting SDK-level hardware reset for UCD %s", serial
                )
                self._reset_device_io()
                # Always wait after TSI_DEVICE_HW_RESET before issuing
                # USBDEVFS_RESET so we never interrupt FPGA reconfiguration.
                time.sleep(self._HW_RESET_INITIAL_WAIT_SEC)
            except Exception as e:  # pylint: disable=broad-except
                logging.warning(
                    "Clean SDK reset failed on %s (%s); continuing to USB"
                    " bounce",
                    serial,
                    e,
                )
        self._close_device()
        self._force_usb_reenumeration(serial)
        self._poll_open_device(serial, context=context)

    def _poll_open_device(
        self,
        serial_number: str,
        max_attempts: int | None = None,
        poll_interval_sec: float | None = None,
        context=None,
    ) -> None:
        """Polls libTSI rescan + open until the UCD is ready with roles."""
        if max_attempts is None:
            max_attempts = self._POWER_CYCLE_MAX_POLL_ATTEMPTS
        if poll_interval_sec is None:
            poll_interval_sec = self._POWER_CYCLE_POLL_INTERVAL_SEC

        last_err = None
        for attempt in range(max_attempts):
            if attempt > 0 and poll_interval_sec > 0:
                time.sleep(poll_interval_sec)
            if context is not None and not context.is_active():
                raise RuntimeError(
                    f"Client canceled polling UCD {serial_number}"
                )
            try:
                self._open_device(serial_number)
                if not self._has_populated_role_list():
                    raise RuntimeError(
                        f"UCD {serial_number} opened with empty role list"
                        " while booting"
                    )
                if attempt > 0:
                    logging.info(
                        "Opened UCD %s on poll attempt %d/%d",
                        serial_number,
                        attempt + 1,
                        max_attempts,
                    )
                return
            except Exception as e:  # pylint: disable=broad-except
                last_err = e
                self._close_device()
                logging.warning(
                    "Open poll %d/%d for UCD %s not ready (%s)...",
                    attempt + 1,
                    max_attempts,
                    serial_number,
                    e,
                )

        raise RuntimeError(
            f"UCD {serial_number} not ready after {max_attempts} attempts:"
            f" {last_err}"
        ) from last_err

    def _select_role(self, role_to_set):
        """Selects the UCD role using a 3-tier recovery state machine.

        Attempt 1: Fast path (in-place PD/FX3 recovery).
        Attempt 2: Soft recovery (FX3 flush, close, libTSI rescan, reopen).
        Attempt 3: Hard recovery (NIOS reset, close, USBDEVFS_RESET, rescan,
                   and polled reopen until roles are populated).

        Args:
            role_to_set: The UniTAP role class to select on the open device.

        Raises:
            Exception: If role selection fails across all recovery tiers.
        """
        for attempt in range(self._ROLE_SELECT_RETRIES + 1):
            last_ux_only_benign = False
            try:
                if self._role is not None:
                    # Unigraf's C++ libTSI.so aborts via std::terminate() if
                    # TSIX_DEV_SelectRole is called a second time on the same
                    # TSI_HANDLE, so we must close and reopen a fresh handle.
                    self._close_device()
                if self._dev is None:
                    self._open_device(self._serial)

                if not self._has_populated_role_list():
                    raise UniTAP.dev.device.NotExistingRoleSelected(
                        f"UCD {self._serial} has empty role list (firmware"
                        " still booting)"
                    )

                self._role = self._dev.select_role(role_to_set)
                fw_info = self._get_fw_info()
                logging.info("UCD firmware info: %s", fw_info)
                if self._is_capture_memory_degraded(fw_info):
                    # Every screenshot would fail with "Minimum buffer size
                    # must be more than 0"; escalate through the recovery tiers.
                    raise RuntimeError(
                        f"UCD capture memory degraded: {fw_info}"
                    )
                corrupted = self._get_corrupted_fw_components(
                    fw_info, self._role
                )
                if corrupted:
                    fw_info, corrupted = self._recover_corrupted_fw_in_place(
                        fw_info, corrupted
                    )

                if corrupted:
                    last_ux_only_benign = self._is_benign_ux_only_corruption(
                        fw_info, self._role
                    )
                    if (
                        attempt == self._ROLE_SELECT_RETRIES
                        and last_ux_only_benign
                    ):
                        logging.warning(
                            "Proceeding despite UX: 0.0.0 after %d attempts"
                            " because FPGA and PD firmware are healthy: %s",
                            self._ROLE_SELECT_RETRIES + 1,
                            fw_info,
                        )
                        return
                    raise RuntimeError(
                        f"Corrupted UCD firmware version detected: {fw_info}"
                    )
                return
            except Exception as e:  # pylint: disable=broad-except
                if attempt == self._ROLE_SELECT_RETRIES:
                    raise
                if attempt == 0 or last_ux_only_benign:
                    logging.warning(
                        "UCD role selection attempt %d/%d failed (%s);"
                        " reopening device %s (Tier 2 soft recovery).",
                        attempt + 1,
                        self._ROLE_SELECT_RETRIES + 1,
                        e,
                        self._serial,
                    )
                    if self._dev is not None and not last_ux_only_benign:
                        self._flush_fx3()
                    self._close_device()
                else:
                    logging.warning(
                        "UCD role selection attempt %d/%d failed (%s);"
                        " escalating to NIOS reset and USB bounce on %s"
                        " (Tier 3 hard recovery).",
                        attempt + 1,
                        self._ROLE_SELECT_RETRIES + 1,
                        e,
                        self._serial,
                    )
                    self._hard_reset_and_reopen(self._serial)

    def _activate_role(self, role_to_set) -> None:
        """Selects the role with device quirks and verifies capturer."""
        self._last_requested_role = role_to_set
        self._role_set_quirks(role_to_set)
        # HDCP is off by default: with link encryption active the UCD masks
        # captured frames with solid blue RGB(0,0,255) (HDCP license rule).
        # Tests that verify protected content opt in via
        # SetLinkVideoTesterRequest.hdcp_capable.
        self._set_hdcp_rx_capable(False)
        self._ensure_video_capturer_idle()

    def _set_hdcp_rx_capable(self, capable: bool) -> None:
        """Sets HDCP 1.x and 2.x sink capability and keys on the RX port.

        Enabling loads production keys before marking the sink capable (the
        order UniTAP's HdcpSinkConfig.set executes). Disabling unloads keys
        and clears sink capability. Takes effect on the DUT's next HDCP
        authentication (i.e. next hotplug).

        Enabling reads each version back, since UniTAP drops TSI errors and
        only warns on missing HDCP hardware or keys; a version without HDCP
        hardware is skipped. It raises RuntimeError if the RX port is not
        set, no version has HDCP hardware, or a version does not read back
        capable with production keys (after a best-effort disable of both);
        an HDCP test can't run without it.

        Disabling is best effort and not read back, so it never breaks role
        selection or link setup; it warns only on errors UniTAP raises.
        """
        if self._port_rx is None:
            if capable:
                raise RuntimeError(
                    "UCD RX port is not set; cannot enable HDCP."
                )
            return
        specs = (
            (UniTAP.HdcpRxConfig.Config1x, UniTAP.HdcpSink1XKeys),
            (UniTAP.HdcpRxConfig.Config2x, UniTAP.HdcpSink2XKeys),
        )
        failed = False
        enabled = False
        for cfg_cls, keys_enum in specs:
            cfg = cfg_cls()
            cfg.keys = keys_enum.Production if capable else keys_enum.Unload
            cfg.capable = capable
            try:
                self._port_rx.hdcp.config.set(cfg)
                if not capable:
                    # shortcut: UniTAP's status read drops TSI errors (a dead
                    # tester reads as cleared) and can't decode 1.x "no keys",
                    # so disable is unverified; decode the raw status
                    # registers if a stuck HDCP sink is ever seen.
                    continue
                try:
                    actual = self._port_rx.hdcp.config.get(cfg_cls)
                except ValueError as e:
                    # 1.x key bits 0 (no keys) have no HdcpSink1XKeys value.
                    raise RuntimeError(
                        f"UCD HDCP sink ({cfg_cls.__name__}) has no keys."
                    ) from e
                if actual is None:
                    continue  # No HDCP hardware for this version.
                if not actual.capable or actual.keys != cfg.keys:
                    raise RuntimeError(
                        f"UCD HDCP sink ({cfg_cls.__name__}) read back"
                        f" capable={actual.capable} keys={actual.keys!r},"
                        f" want capable=True keys={cfg.keys!r}."
                    )
                enabled = True
            except Exception as e:  # pylint: disable=broad-except
                if capable:
                    # Don't leave the other version enabled after a failure.
                    self._set_hdcp_rx_capable(False)
                    raise
                failed = True
                logging.warning(
                    "Failed to disable HDCP sink capability (%s) on UCD: %s",
                    cfg_cls.__name__,
                    e,
                )
        if capable and not enabled:
            raise RuntimeError("UCD RX port has no HDCP sink hardware.")
        if not failed:
            logging.info(
                "Set HDCP sink capability on UCD RX port to %s.", capable
            )

    # =========== Common gRPC Methods ===========
    def _scan_matching_testers(
        self, context=None
    ) -> list[video_pb2.VideoTester]:
        """Scans libTSI available devices and returns matching VideoTesters."""
        testers = self._tsilib.get_list_of_available_devices()
        ret = []
        # Output of `get_list_of_available_devices` is of the form
        # ['0: UCD-abc [xxxxxxx]', '1: UCD-abc [yyyyyyy]']
        # where the number between the square brackets is the device serial.
        for tester in testers:
            if self._device_name.upper() not in tester.upper():
                continue

            serials = re.findall(r"\[([^]]*)\]", tester)
            if len(serials) != 1:
                logging.error("Serial parsing is malformed %s", tester)
                if context is not None:
                    context.set_code(grpc.StatusCode.INTERNAL)
                    context.set_details("Serial parsing is malformed")
                raise RuntimeError("Serial parsing is malformed!")

            ret.append(
                video_pb2.VideoTester(
                    id=serials[0],
                    name=self._device_name.upper(),
                )
            )

        return ret

    @synchronized
    @log_functionality.logger
    def GetVideoTesters(self, _, context):
        """Retrieves a list of available video testers."""
        if self._dev is None:
            self._rescan_devices()
        testers = self._scan_matching_testers(context)
        if not testers and self._dev is None:
            for serial in self._scan_sysfs_matching_serials():
                logging.warning(
                    "libTSI returned 0 %s testers; falling back to"
                    " read-only sysfs USB serial %s so OpenVideoTester"
                    " can run targeted recovery.",
                    self._device_name,
                    serial,
                )
                testers.append(
                    video_pb2.VideoTester(
                        id=serial,
                        name=self._device_name.upper(),
                    )
                )
        if (
            self._dev is not None
            and self._serial
            and all(t.id != self._serial for t in testers)
        ):
            testers.append(
                video_pb2.VideoTester(
                    id=self._serial,
                    name=self._device_name.upper(),
                )
            )
        return video_pb2.GetVideoTestersResponse(testers=testers)

    @synchronized
    @log_functionality.logger
    def SetRoleVideoTester(self, request, _):
        """Selects a specific role for a given video tester."""
        self._check_serial_active(request.id)

        if request.role not in translate.UCD_ROLES:
            raise RuntimeError(f"Role is unknown {request.role}")

        self._activate_role(translate.UCD_ROLES[request.role])
        return video_pb2.SetRoleResponse(success=True)

    @synchronized
    @log_functionality.logger
    def OpenVideoTester(self, request, context):
        """Opens a specific video tester for interaction."""
        if self._dev is not None:
            logging.warning(
                "Tester %s was left open; closing stale handle before"
                " reopening.",
                self._serial,
            )
            self._close_device()
        self._serial = None
        self._last_requested_role = None

        try:
            try:
                self._poll_open_device(
                    request.id,
                    max_attempts=self._OPEN_BOOT_POLL_MAX_ATTEMPTS,
                    context=context,
                )
            except Exception as first_err:  # pylint: disable=broad-except
                if not context.is_active():
                    raise
                logging.warning(
                    "OpenVideoTester('%s') failed (%s); running hard reset.",
                    request.id,
                    first_err,
                )
                self._hard_reset_and_reopen(request.id, context=context)
        except Exception as e:
            context.set_code(grpc.StatusCode.INTERNAL)
            raise RuntimeError(f"Failed to open device: {e}") from e

        self._serial = request.id

        return video_pb2.OpenVideoTesterResponse(success=True)

    @synchronized
    @log_functionality.logger
    def CloseVideoTester(self, request, _):
        """Closes an opened video tester."""
        if self._dev is None:
            logging.debug("Serial '%s' is already closed", request.id)
            self._serial = None
            self._last_requested_role = None
            return video_pb2.CloseVideoTesterResponse(success=True)

        if request.id and self._serial and request.id != self._serial:
            raise RuntimeError(
                f"Serial '{request.id}' is not the active device"
                f" '{self._serial}'"
            )

        self._close_device()
        self._serial = None
        self._last_requested_role = None

        return video_pb2.CloseVideoTesterResponse(success=True)

    def _ensure_dp_hpd_high(self) -> None:
        """Hook for subclasses to restore HPD before a compliance subtest."""

    @synchronized
    def RunComplianceTest(self, request, _):
        """Runs compliance test(s) for a given group and returns all results."""
        self._check_serial_active(request.id)

        # Validate that all test groups exist so that we fail early.
        for test in request.tests:
            if test.group_id not in translate.TEST_GROUPS:
                raise RuntimeError(f"Test group is unknown {test.group_id}")

        self._role.dut_tests.clear_results()
        for test in request.tests:
            self._ensure_dp_hpd_high()
            test_group = translate.TEST_GROUPS[test.group_id]

            test_params = self._role.dut_tests.get_default_parameters(
                test_group["default_param_class"]
            )
            if request.platform in test_group:
                platform_params = test_group[request.platform]
                for key, val in platform_params["default"].items():
                    rsetattr(test_params, key, val)
                if request.model in platform_params:
                    for key, val in platform_params[request.model].items():
                        rsetattr(test_params, key, val)

            self._role.dut_tests.run(
                test_group["group_id"],
                test.test_id,
                test_params,
            )

        i = 0
        results_array = []
        results = self._role.dut_tests.get_all_tests_results()
        for result in results.all_test_results():
            logging.info(
                "Ran test %s with result %s",
                result.test_name,
                result.test_result,
            )

            result_obj = video_pb2.ComplianceTestResultVideoTester(
                test=request.tests[i],
                status=translate.TEST_UNITAP_TO_GRPC[result.test_result],
            )
            results_array.append(result_obj)
            i = i + 1

        # make_report automatically appends .html to the filename passed to it.
        with temp_file_path(extra_suffixes=(".html",)) as tmp_base:
            self._role.dut_tests.make_report(tmp_base, tested_by="Passport")
            with open(f"{tmp_base}.html", "rb") as f:
                results_html = f.read()

        return video_pb2.RunComplianceTestResponse(
            results=results_array, results_html=results_html
        )

    @synchronized
    @log_functionality.logger
    def LoadEdidVideoTester(self, request, context):
        """Loads the provided EDID data onto a given video tester."""
        self._check_serial_active(request.id)

        max_streams = self._port_rx.video_capturer.max_stream_number
        # UniTAP only warns on an out-of-range stream and then writes the
        # currently selected stream, so reject it here (b/590494646).
        if not 0 <= request.id_stream < max_streams:
            msg = f"id_stream {request.id_stream} not in [0, {max_streams})"
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, msg)
            raise ValueError(msg)  # Unreachable with a real gRPC context.

        with temp_file_path(suffix=".bin") as tmp_path:
            with open(tmp_path, "wb") as f:
                f.write(request.edid)

            logging.info("Temp file name was %s", tmp_path)
            ret = self._port_rx.edid.load_edid(
                path=tmp_path, load_on_device=True, stream=request.id_stream
            )

        if len(ret) == 0:
            return video_pb2.LoadEdidVideoTesterResponse(success=False)

        # UniTAP EdidSink.write_edid ignores PortIO.set() errors (e.g. writing
        # stream > 0 while MST is disabled), so read back to confirm it landed.
        read_back = self._port_rx.edid.read_i2c()
        if not read_back.startswith(request.edid):
            logging.error(
                "EDID write verification failed on stream %d: wrote %d bytes,"
                " read back %d bytes that do not match",
                request.id_stream,
                len(request.edid),
                len(read_back),
            )
            return video_pb2.LoadEdidVideoTesterResponse(success=False)

        return video_pb2.LoadEdidVideoTesterResponse(success=True)

    @staticmethod
    def _frame_to_bmp(frame) -> bytes:
        """Encodes a captured frame as BMP bytes.

        Pure host-side work on an already captured frame: it never touches the
        device, so callers must not hold the UCD lock while it runs.

        Args:
            frame: UniTAP VideoFrame or VideoFrameDSC popped by the capturer.

        Returns:
            Raw BMP image bytes written by UniTAP.

        Raises:
            RuntimeError: If the saved BMP file is empty (0 bytes).
        """
        with _ENCODE_LOCK, temp_file_path(suffix=".bmp") as tmp_path:
            logging.info("Saving image to disk")
            if isinstance(frame, UniTAP.VideoFrameDSC):
                _save_dsc_frame_as_bmp(frame, tmp_path)
            else:
                UniTAP.utils.video_frame_save_to_file(
                    frame, tmp_path, UniTAP.utils.ImageFileFormat.IFF_BMP
                )
            with open(tmp_path, "rb") as f:
                screenshot_bytes = f.read()

        if not screenshot_bytes:
            raise RuntimeError("Screenshot file was written with 0 bytes")
        return screenshot_bytes

    @staticmethod
    def _is_non_positive_number(val: Any, min_valid: int = 1) -> bool:
        """Returns True if val is a numeric (non-bool) value < min_valid."""
        return (
            isinstance(val, (int, float))
            and not isinstance(val, bool)
            and val < min_valid
        )

    @staticmethod
    def _extract_stream_metric(stream: Any, nested_obj: Any, attr: str) -> Any:
        """Reads a numeric stream metric from stream or nested_obj."""
        direct_val = getattr(stream, attr, None)
        if isinstance(direct_val, (int, float)) and not isinstance(
            direct_val, bool
        ):
            return direct_val
        nested_val = getattr(nested_obj, attr, None)
        if isinstance(nested_val, (int, float)) and not isinstance(
            nested_val, bool
        ):
            return nested_val
        return nested_val if nested_val is not None else direct_val

    def _read_stream_status(self, stream_id: int):
        """Reads the SDK link status of stream_id (device-specific hook)."""
        return self._port_rx.link.status.stream(stream_id)

    def _start_live_capture(self, capturer, *, stream_number: int) -> None:
        """Starts live video capture on stream_number (device-specific hook)."""
        capturer.start(frames_count=0, stream_number=stream_number)

    def _check_dut_driving_valid_stream(
        self, stream_id: int
    ) -> tuple[bool, str]:
        """Checks whether the DUT is driving valid video on stream_id."""
        if self._port_rx is None:
            return True, ""
        try:
            if self._get_number_of_video_streams() <= 0:
                return False, "0 active streams"
        except RuntimeError:
            pass
        try:
            stream = self._read_stream_status(stream_id)
        except ValueError as e:
            if "not available" in str(e).lower():
                return False, str(e)
            logging.debug(
                "Unable to read stream %d status before capture: %s",
                stream_id,
                e,
            )
            return True, ""
        except Exception as e:  # pylint: disable=broad-except
            logging.debug(
                "Unable to read stream %d status before capture: %s",
                stream_id,
                e,
            )
            return True, ""

        video_mode = getattr(stream, "video_mode", None)
        timing = getattr(video_mode, "timing", None)
        color_info = getattr(video_mode, "color_info", None)

        hactive = self._extract_stream_metric(stream, timing, "hactive")
        vactive = self._extract_stream_metric(stream, timing, "vactive")
        bpp = self._extract_stream_metric(stream, color_info, "bpp")
        bpc = self._extract_stream_metric(stream, color_info, "bpc")

        has_valid_bpc = (
            isinstance(bpc, (int, float))
            and not isinstance(bpc, bool)
            and bpc >= 1
        )
        invalid_color_depth = (
            self._is_non_positive_number(bpp, 1) and not has_valid_bpc
        )

        if (
            self._is_non_positive_number(hactive, 1)
            or self._is_non_positive_number(vactive, 2)
            or invalid_color_depth
        ):
            return False, f"hactive={hactive}, vactive={vactive}, bpp={bpp}"
        return True, ""

    # Do not log the request as the screenshots can get very big.
    def ScreenshotVideoTester(self, request, context):
        """Captures a screenshot from a specific stream of a video tester.

        Only the hardware capture holds the UCD lock. Encoding the frame (DSC
        decode for 8K) runs unlocked so it can never starve other RPCs, and
        no new attempt starts once the client has given up.
        """
        logging.info(
            "Running ScreenshotVideoTester for stream %d on device %s",
            request.id_stream,
            request.id,
        )
        max_attempts = self._SCREENSHOT_MAX_ATTEMPTS
        last_error = None
        for attempt in range(1, max_attempts + 1):
            if attempt > 1 and not context.is_active():
                break
            # Lock timeouts and precondition errors raise/abort directly.
            frame, last_error = self._capture_frame(request, context, attempt)
            if frame is None and last_error is None:
                return video_pb2.ScreenshotVideoTesterResponse()
            if frame is not None:
                try:
                    screenshot_bytes = self._frame_to_bmp(frame)
                    logging.info(
                        "Screenshot capture successful (%d bytes)",
                        len(screenshot_bytes),
                    )
                    return video_pb2.ScreenshotVideoTesterResponse(
                        screenshot=screenshot_bytes
                    )
                except Exception as e:  # pylint: disable=broad-except
                    last_error = e
            logging.warning(
                "Screenshot capture attempt %d/%d failed: %s",
                attempt,
                max_attempts,
                last_error,
            )

        context.set_code(grpc.StatusCode.UNAVAILABLE)
        context.set_details(
            f"Screenshot capture failed after {max_attempts} attempts:"
            f" {last_error}"
        )
        raise RuntimeError(
            f"Screenshot capture failed after {max_attempts} attempts:"
            f" {last_error}"
        )

    @synchronized
    def _capture_frame(self, request, context, attempt: int):
        """Validates preconditions and captures one frame under the UCD lock.

        Returns:
            (frame, None) on success, (None, error) on a retryable capture
            failure, or (None, None) when aborted for FAILED_PRECONDITION.
        """
        self._check_serial_active(request.id)
        if attempt == 1:
            try:
                active_streams = self._get_number_of_video_streams()
                if (
                    request.id_stream < 0
                    or 0 < active_streams <= request.id_stream
                ):
                    msg = (
                        f"Requested stream {request.id_stream} exceeds"
                        f" available streams ({active_streams})"
                    )
                    logging.error(msg)
                    context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                    context.set_details(msg)
                    raise ValueError(msg)
            except RuntimeError:
                pass

            valid, details = self._check_dut_driving_valid_stream(
                request.id_stream
            )
            if not valid:
                logging.warning(
                    "Stream %d reports inactive/unlatched video (%s); waiting"
                    " 0.5s to re-check.",
                    request.id_stream,
                    details,
                )
                time.sleep(0.5)
                valid, details = self._check_dut_driving_valid_stream(
                    request.id_stream
                )
                if not valid:
                    msg = (
                        "DUT is not driving valid video on stream"
                        f" {request.id_stream} ({details})"
                    )
                    logging.error(msg)
                    context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
                    context.set_details(msg)
                    context.abort(grpc.StatusCode.FAILED_PRECONDITION, msg)
                    return None, None

        try:
            capturer = self._port_rx.video_capturer
            if attempt > 1:
                if capturer.status == UniTAP.VideoCaptureStatus.Idle:
                    self._reset_video_capturer_pipeline()
                time.sleep(self._SCREENSHOT_RETRY_DELAY_SEC)
            if (
                attempt == 1
                or capturer.status != UniTAP.VideoCaptureStatus.Idle
            ):
                self._ensure_video_capturer_idle()

            logging.info(
                "Start live video capture (attempt %d/%d)",
                attempt,
                self._SCREENSHOT_MAX_ATTEMPTS,
            )

            # Asynchronous live capture with hardware latch window.
            try:
                self._start_live_capture(
                    capturer, stream_number=request.id_stream
                )
                time.sleep(self._SCREENSHOT_LATCH_DELAY_SEC)
                capturer.pop_element()
            finally:
                # Guarantee hardware capturer is stopped in all paths.
                try:
                    capturer.stop()
                except Exception:  # pylint: disable=broad-except
                    pass
                self._ensure_video_capturer_idle()
                self._resume_event_capture_if_active()

            result = capturer.capture_result
            if not result.buffer:
                raise RuntimeError(
                    "Capturer completed but returned an empty frame buffer"
                )
            # Hold the frame itself: the next capture clears result.buffer.
            frame = result.buffer[0]
            self._log_hdcp_rx_status(frame)
            self._check_frame_is_new(frame)
            return frame, None
        except Exception as e:  # pylint: disable=broad-except
            return None, e

    def _log_hdcp_rx_status(self, frame) -> None:
        """Logs the RX HDCP2x state read right after capturing frame.

        The UCD masks captures to solid blue only while it sees HDCP active,
        so this tells an unmasked capture of protected content apart from a
        link the DUT never encrypted (b/588612769). Logged unconditionally:
        a corrupted register read shows up as all-False here.
        """
        timestamp_ns = getattr(getattr(frame, "timestamp", None), "value", None)
        try:
            # Returns None (with a warning) on testers without HDCP 2.x.
            status = self._port_rx.hdcp.status.get(UniTAP.HdcpStatus.StatusRx2x)
            logging.info(
                "Captured frame ts=%s ns; RX HDCP2x active=%s authenticated=%s"
                " capable=%s keys=%s",
                timestamp_ns,
                bool(status.active),
                bool(status.authenticated),
                bool(status.capable),
                status.keys.name,
            )
        except Exception as e:  # pylint: disable=broad-except
            logging.info(
                "Captured frame ts=%s ns; RX HDCP status unavailable: %s",
                timestamp_ns,
                e,
            )

    def _check_frame_is_new(self, frame) -> None:
        """Raises if the capturer handed back the previously popped frame.

        When UCD-500 cannot latch a new frame (e.g. a corrupted 8K DSC stream
        with zero wire CRCs), it returns the last latched frame, header
        included, instead of failing (b/581098211). Distinct frames always
        carry distinct hardware timestamps, so this never rejects a new frame.

        Raises:
            RuntimeError: If the frame's timestamp equals the last popped one.
        """
        timestamp_ns = getattr(getattr(frame, "timestamp", None), "value", None)
        # Timestamp(0) is UniTAP's default for frames without a header time.
        if not isinstance(timestamp_ns, (int, float)) or timestamp_ns <= 0:
            return
        last_ns = self._last_frame_timestamp_ns
        self._last_frame_timestamp_ns = timestamp_ns
        if timestamp_ns == last_ns:
            raise RuntimeError(
                "Capturer returned the previously captured frame (hardware"
                f" timestamp {timestamp_ns} ns); no new frame was latched"
            )

    @synchronized
    @log_functionality.logger
    def GetStreamInfoVideoTester(self, request, _):
        """Gets the current stream parameters for a given video tester."""
        self._check_serial_active(request.id)

        stream_num = self._get_number_of_video_streams()

        res = []
        for i in range(0, stream_num):
            try:
                stream = self._read_stream_status(i)
            except ValueError as e:
                if "not available" in str(e).lower():
                    logging.debug(
                        "Stream %d not available in link status (%s); returning"
                        " inactive stream entry.",
                        i,
                        e,
                    )
                    res.append(video_pb2.StreamInfoVideoTester())
                    continue
                raise
            color_format = translate.SDK_COLOR_FORMAT_TO_GRPC[
                stream.video_mode.color_info.color_format
            ]
            colometry = translate.SDK_COLOMETRY_TO_GRPC[
                stream.video_mode.color_info.colorimetry
            ]
            dynamic_range = translate.SDK_DYNAMIC_RANGE_TO_GRPC[
                stream.video_mode.color_info.dynamic_range
            ]
            raw_bpp = stream.video_mode.color_info.bpp
            raw_bpc = getattr(stream.video_mode.color_info, "bpc", 0)
            if (
                self._is_non_positive_number(raw_bpp, 1)
                and isinstance(raw_bpc, int)
                and not isinstance(raw_bpc, bool)
                and raw_bpc > 0
            ):
                effective_bpp = raw_bpc * 3
            else:
                effective_bpp = raw_bpp
            stream_info = video_pb2.StreamInfoVideoTester(
                frame_rate=stream.video_mode.timing.frame_rate,
                hactive=stream.video_mode.timing.hactive,
                vactive=stream.video_mode.timing.vactive,
                htotal=stream.video_mode.timing.htotal,
                vtotal=stream.video_mode.timing.vtotal,
                hstart=stream.video_mode.timing.hstart,
                vstart=stream.video_mode.timing.vstart,
                hswidth=stream.video_mode.timing.hswidth,
                vswidth=stream.video_mode.timing.vswidth,
                bpp=effective_bpp,
                color_format=color_format,
                colormetry=colometry,
                dynamic_range=dynamic_range,
                crc=stream.crc,
            )
            res.append(stream_info)

        return video_pb2.GetStreamInfoVideoTesterResponse(streams=res)

    def _check_crc_rx_health(self, port_io) -> Any:
        """Device-specific checked TSI read before the stream count.

        UniTAP status wrappers drop negative TSI_RESULT codes, so a dead
        tester would otherwise look like a DUT with no active streams.
        Returns the state read, passed on to _prepare_crc_stream().
        """
        del port_io

    def _prepare_crc_stream(
        self, stream_id: int, port_io, rx_health: Any = None
    ) -> None:
        """Device-specific stream selection or readiness check before CRCs.

        CaptureFrameCrcs passes what _check_crc_rx_health() returned.
        """
        del stream_id, port_io, rx_health

    # Do not use @log_functionality.logger: responses carry up to 3,600 CRCs.
    @synchronized
    def CaptureFrameCrcs(self, request, context):
        """Captures per-frame hardware CRCs in <=240-frame FIFO batches.

        Aborts with INVALID_ARGUMENT if frame_count is outside [1, 3600] or
        id_stream is negative or >= the active stream count, and with
        FAILED_PRECONDITION if the RX port is not initialized, no stream is
        active, DP RX DSC is active, the DP link is not trained or id_stream
        has no active MSA (UCD-500), or HDMI timing is not latched
        (UCD-422). TSI errors raise RuntimeError. Holds the tester lock for
        the whole capture, checking for client cancellation between
        batches, and always stops the live capture it started.
        """
        logging.info(
            "Running CaptureFrameCrcs for stream %d (%d frames) on device %s",
            request.id_stream,
            request.frame_count,
            request.id,
        )
        self._check_serial_active(request.id)

        if (
            request.frame_count <= 0
            or request.frame_count > self._MAX_CRC_FRAME_COUNT
        ):
            msg = (
                "frame_count must be in [1,"
                f" {self._MAX_CRC_FRAME_COUNT}], got {request.frame_count}"
            )
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, msg)
            raise ValueError(msg)

        if request.id_stream < 0:
            msg = f"id_stream must be non-negative, got {request.id_stream}"
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, msg)
            raise ValueError(msg)

        port_io = self._get_rx_port_io()
        if port_io is None:
            msg = "RX port IO is unavailable for CaptureFrameCrcs"
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, msg)
            raise RuntimeError(msg)

        # Subclasses return the state; the base hook returns None.
        # pylint: disable-next=assignment-from-no-return
        rx_health = self._check_crc_rx_health(port_io)
        try:
            active_streams = self._get_number_of_video_streams()
        except RuntimeError:
            active_streams = None

        if active_streams is not None:
            if active_streams <= 0:
                msg = (
                    "DUT is not driving valid video on stream"
                    f" {request.id_stream} (0 active streams)"
                )
                context.abort(grpc.StatusCode.FAILED_PRECONDITION, msg)
                raise RuntimeError(msg)
            if request.id_stream >= active_streams:
                msg = (
                    f"Requested stream {request.id_stream} exceeds available"
                    f" streams ({active_streams})"
                )
                context.abort(grpc.StatusCode.INVALID_ARGUMENT, msg)
                raise ValueError(msg)

        try:
            self._prepare_crc_stream(request.id_stream, port_io, rx_health)
        except ValueError as e:
            msg = (
                f"Stream {request.id_stream} is not ready for CRC capture: {e}"
            )
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, msg)
            raise

        crcs: list[video_pb2.FrameCrc] = []
        batch_start_indices: list[int] = []
        remaining = int(request.frame_count)
        try:
            while remaining > 0:
                # Release the lock early if the caller gave up mid-capture.
                if not context.is_active():
                    raise RuntimeError("Client canceled CaptureFrameCrcs")
                batch = min(remaining, self._MAX_CRC_FRAMES_PER_CALL)
                res = port_io.get(
                    self._TSI_VIDCAP_SIGNAL_CRC_R,
                    ctypes.c_uint16,
                    3 * batch,
                )
                if not self._is_tsi_reply(res):
                    raise RuntimeError(
                        f"Unexpected TSI_VIDCAP_SIGNAL_CRC_R response: {res!r}"
                    )
                rc = res[0]
                raw = res[1]
                if rc < 0:
                    raise RuntimeError(
                        f"TSI_VIDCAP_SIGNAL_CRC_R failed with error {rc}"
                    )
                # rc is bytes read (6 per frame); raw is padded to 3 * batch.
                got_frames = min(batch, rc // 6, len(raw) // 3)
                if got_frames <= 0:
                    raise RuntimeError(
                        f"TSI_VIDCAP_SIGNAL_CRC_R returned 0 frames (rc={rc})"
                    )
                batch_start_indices.append(len(crcs))
                for i in range(got_frames):
                    base = i * 3
                    crcs.append(
                        video_pb2.FrameCrc(
                            r=int(raw[base]),
                            g=int(raw[base + 1]),
                            b=int(raw[base + 2]),
                        )
                    )
                remaining -= got_frames
        finally:
            try:
                port_io.set(self._TSI_W_CAP_COMMAND, self._TSI_CAP_CMD_STOP)
            except Exception as e:  # pylint: disable=broad-except
                logging.warning(
                    "Failed to stop live capture after CaptureFrameCrcs: %s", e
                )

        logging.info(
            "CaptureFrameCrcs captured %d frames in %d batches on stream %d",
            len(crcs),
            len(batch_start_indices),
            request.id_stream,
        )
        return video_pb2.CaptureFrameCrcsResponse(
            crcs=crcs,
            batch_start_indices=batch_start_indices,
        )

    @synchronized
    @log_functionality.logger
    def GetRolesVideoTester(self, request, _):
        """Gets the list of supported roles."""
        self._check_serial_active(request.id)

        inv_role_map = {v: k for k, v in translate.UCD_ROLES.items()}
        ret = []
        for role in self._dev.available_roles:
            ret.append(inv_role_map[role])

        return video_pb2.GetRolesResponse(roles=ret)

    @synchronized
    def PowerCycle(self, request, context):
        """Power cycles the video tester and restores its active role."""
        del context
        request_id = getattr(request, "id", None)
        if request_id and self._serial and request_id != self._serial:
            raise RuntimeError(
                f"Serial '{request_id}' is not the active device"
                f" '{self._serial}'"
            )
        target_serial = request_id or self._serial
        if not target_serial:
            raise RuntimeError("Tester serial id is required for PowerCycle")

        was_open = self._dev is not None
        saved_role = self._last_requested_role
        if saved_role is None and self._role is not None:
            saved_role = self._role.__class__

        logging.info("PowerCycling UCD %s", target_serial)

        self._serial = None
        self._last_requested_role = None
        self._hard_reset_and_reopen(target_serial)
        if was_open:
            self._serial = target_serial
            if saved_role is not None:
                self._activate_role(saved_role)
        else:
            self._close_device()

        return video_pb2.PowerCycleResponse()

    def _check_serial_active(self, serial):
        if self._serial is None:
            raise RuntimeError(f"Tester {serial} is not open")

        if serial != self._serial:
            raise RuntimeError(
                f"Serials dont match, got {serial} expected {self._serial}"
            )

    @log_functionality.logger
    def __del__(self):
        logging.info("Delete function will ran")
        self._close_device()
        self._tsilib.cleanup()
