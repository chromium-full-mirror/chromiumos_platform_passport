# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for UcdServer, Ucd500Server, and Ucd422Server."""

from __future__ import annotations

import ctypes
import enum
import itertools
import os
import site
import sys
import threading
import time
import types
from typing import Any
import unittest
from unittest import mock
import weakref


os.environ.setdefault("PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION", "python")
_CONFIG_PYTHON = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "../../../../../config/python")
)
if os.path.isdir(_CONFIG_PYTHON) and _CONFIG_PYTHON not in sys.path:
    # After PYTHONPATH entries (so they win) but before site-packages.
    _SITE_DIRS = set(site.getsitepackages() + [site.getusersitepackages()])
    sys.path.insert(
        next(
            (i for i, p in enumerate(sys.path) if p in _SITE_DIRS),
            len(sys.path),
        ),
        _CONFIG_PYTHON,
    )


# Provide lightweight fallback modules when running without grpc or PIL.
# pylint: disable=unknown-option-value,g-import-not-at-top,invalid-name,g-bad-exception-name
# pylint: disable=wrong-import-position,import-error
try:
    import grpc  # pylint: disable=unused-import
except ModuleNotFoundError:
    grpc_stub = types.ModuleType("grpc")

    class _StatusCode(enum.Enum):
        OK = 0
        INVALID_ARGUMENT = 3
        DEADLINE_EXCEEDED = 4
        FAILED_PRECONDITION = 9
        INTERNAL = 13
        UNAVAILABLE = 14

    class _RpcError(Exception):
        """Stub gRPC error raised when running tests without grpcio."""

    grpc_stub.StatusCode = _StatusCode  # type: ignore[attr-defined]
    grpc_stub.RpcError = _RpcError  # type: ignore[attr-defined]
    sys.modules["grpc"] = grpc_stub

    pb2_grpc_name = (
        "chromiumos.test.lab.api.passport.video_tester_service_pb2_grpc"
    )
    if pb2_grpc_name not in sys.modules:
        pb2_grpc_stub = types.ModuleType(pb2_grpc_name)

        class _VideoTesterServiceServicer:
            """Stub servicer base class."""

        setattr(
            pb2_grpc_stub,
            "VideoTesterServiceServicer",
            _VideoTesterServiceServicer,
        )
        sys.modules[pb2_grpc_name] = pb2_grpc_stub

try:
    import PIL  # pylint: disable=unused-import
except ModuleNotFoundError:
    pil_stub = types.ModuleType("PIL")
    pil_image_stub = types.ModuleType("PIL.Image")
    pil_stub.Image = pil_image_stub  # type: ignore[attr-defined]
    sys.modules["PIL"] = pil_stub
    sys.modules["PIL.Image"] = pil_image_stub

try:
    import UniTAP  # pylint: disable=unused-import
except ModuleNotFoundError:
    unitap_stub = mock.MagicMock()

    class _VideoCaptureStatus(enum.Enum):
        Idle = 0
        LiveModeActive = 1
        Malfunction = 2

    class _EventCaptureStatus(enum.Enum):
        Stop = 0
        Running = 1

    class _NotExistingRoleSelected(Exception):
        pass

    class _DeviceRoleIsAlreadySelected(Exception):
        pass

    class _USBCSourceUSBCSink:
        # Mirrors the real UniTAP role, which exposes both PD controllers.
        pdcrx = None
        pdctx = None

    class _DPSourceUSBCSink:
        pass

    class _USBCSourceDPSink:
        pass

    class _DPSourceDPSink:
        pass

    class _HDMISourceHDMISink:
        pass

    class _Config1x:

        def __init__(self):
            self.capable = None
            self.keys = None

    class _Config2x:

        def __init__(self):
            self.capable = None
            self.keys = None

    class _HdcpRxConfig:
        Config1x = _Config1x
        Config2x = _Config2x

    class _HdcpSink1XKeys(enum.IntEnum):
        Unknown = -1
        Test = 0x001
        Production = 0x002
        Unload = 0x003

    class _HdcpSink2XKeys(enum.IntEnum):
        Unknown = -1
        TestR1 = 0x000
        TestR2 = 0x001
        Production = 0x002
        Unload = 0x003

    class _VideoFrameDSC:
        pass

    class _HdmiModeRx(enum.IntEnum):
        Unknown = -1
        HDMI_1_4 = 0
        HDMI_2_0 = 1
        HDMI_2_1 = 2

    unitap_stub.HdmiModeRx = _HdmiModeRx
    unitap_stub.VideoFrameDSC = _VideoFrameDSC
    unitap_stub.VideoCaptureStatus = _VideoCaptureStatus
    unitap_stub.EventCaptureStatus = _EventCaptureStatus
    unitap_stub.HdcpRxConfig = _HdcpRxConfig
    unitap_stub.HdcpSink1XKeys = _HdcpSink1XKeys
    unitap_stub.HdcpSink2XKeys = _HdcpSink2XKeys
    unitap_stub.dev.UCD422.HDMISourceHDMISink = _HDMISourceHDMISink
    unitap_stub.dev.UCD500.USBCSourceUSBCSink = _USBCSourceUSBCSink
    unitap_stub.dev.UCD500.DPSourceUSBCSink = _DPSourceUSBCSink
    unitap_stub.dev.UCD500.USBCSourceDPSink = _USBCSourceDPSink
    unitap_stub.dev.UCD500.DPSourceDPSink = _DPSourceDPSink
    unitap_stub.dev.device.NotExistingRoleSelected = _NotExistingRoleSelected
    unitap_stub.dev.device.DeviceRoleIsAlreadySelected = (
        _DeviceRoleIsAlreadySelected
    )
    sys.modules["UniTAP"] = unitap_stub
    sys.modules["UniTAP.dev"] = unitap_stub.dev
    sys.modules["UniTAP.dev.modules"] = unitap_stub.dev.modules
    sys.modules["UniTAP.dev.modules.dut_tests"] = (
        unitap_stub.dev.modules.dut_tests
    )
    sys.modules["UniTAP.dev.modules.dut_tests.dut_default_params"] = (
        unitap_stub.dev.modules.dut_tests.dut_default_params
    )

from chromiumos.test.lab.api.passport import (
    video_tester_service_pb2 as video_pb2,
)
import grpc
from ucd import server as ucd_server
from ucd import ucd422
from ucd import ucd500
import UniTAP


# pylint: enable=g-import-not-at-top,g-bad-exception-name
# pylint: enable=wrong-import-position,import-error

FAKE_SERIAL = "2236C961"
HEALTHY_FW_INFO = (
    "UCD-500|2236C961|"
    "UX: 1.0.21, UF: 1.0.22, MFMN500: F.0.7.32.0.0.0/N.3.7.18.0.0.0/M.0.0.8, "
    "PDRX: 0.2.3, PDTX: 0.2.3|"
    "1.0|2048"
)
WEDGED_PD_FW_INFO = (
    "UCD-500|2236C961|"
    "UX: 1.0.21, UF: 1.0.22, MFMN500: F.0.7.32.0.0.0/N.3.7.18.0.0.0/M.0.0.8, "
    "PDRX: 0.0.0, PDTX: 0.0.0|"
    "1.0|2048"
)


def _ucd500_rx_reply(reg, streams=1, ila=True, h_active=1920, v_active=1080):
    """Fakes UCD-500 PortIO.get for DSC, link and MSA reads, else None."""
    if reg == 0x2CD:
        return (4, 0x55)  # DSC inactive (bit 1 == 0).
    if reg == 0x2B0:
        return (4, (1 << 16) if ila else 0)  # Bit 16 is ILA.
    if reg == 0x50021048:
        # Four 64-byte DpMsa structs as uint16; h/v_active are words 6/7.
        raw = [0] * (4 * 32)
        for i in range(streams):
            raw[i * 32 + 6] = h_active
            raw[i * 32 + 7] = v_active
        return (streams * 64, raw, streams * 32)
    return None


# pylint: disable=protected-access
class TestUcd500Server(unittest.TestCase):
    """Unit test suite for UcdServer, Ucd500Server, and Ucd422Server."""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock.patch("ucd.server.atexit.register"))
        mock_tsilib_cls = self.enterContext(
            mock.patch("ucd.server.UniTAP.TsiLib")
        )
        self.mock_tsilib = mock_tsilib_cls.return_value
        self.mock_dev = mock.MagicMock()
        self.mock_io = mock.MagicMock()
        self.mock_io.get_prepared_fw_info.return_value = HEALTHY_FW_INFO
        self.mock_dev._TSIDevice__io = self.mock_io

        self.mock_role = mock.MagicMock(
            spec=UniTAP.dev.UCD500.USBCSourceUSBCSink
        )
        self.mock_port_rx = mock.MagicMock()
        self.mock_port_tx = mock.MagicMock()
        self.mock_port_rx.video_capturer.status = UniTAP.VideoCaptureStatus.Idle
        self.mock_port_rx.video_capturer.max_stream_number = 4
        # Read-back of the EDID most LoadEdidVideoTester tests write.
        self.mock_port_rx.edid.read_i2c.return_value = bytearray(
            b"\x00\xff" * 64
        )
        self.mock_port_rx.event_capturer.status = UniTAP.EventCaptureStatus.Stop
        self.mock_port_tx.event_capturer.status = UniTAP.EventCaptureStatus.Stop
        self.mock_port_rx.hdcp.config.get.side_effect = self._last_hdcp_config
        self.mock_role.dprx = self.mock_port_rx
        self.mock_role.dptx = self.mock_port_tx
        self.mock_role.pdcrx = mock.MagicMock()
        self.mock_dev.select_role.return_value = self.mock_role
        self.mock_tsilib.open.return_value = self.mock_dev

        self.server = ucd500.Ucd500Server()
        self.context = mock.MagicMock()
        self.mock_save_frame = self.enterContext(
            mock.patch("ucd.server.UniTAP.utils.video_frame_save_to_file")
        )

    def _last_hdcp_config(self, cfg_cls):
        """Fake HDCP config read-back: the last config written of cfg_cls."""
        for call in reversed(self.mock_port_rx.hdcp.config.set.call_args_list):
            if isinstance(call.args[0], cfg_cls):
                return call.args[0]
        return None

    def _open_and_set_role(self) -> None:
        """Helper to open the fake UCD-500 and select USBCSourceUSBCSink."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
        ):
            self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

    @mock.patch("ucd.server.time.sleep")
    def test_screenshot_success_when_capturer_idle(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies ScreenshotVideoTester succeeds when capturer is Idle."""
        del mock_sleep
        self._open_and_set_role()
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        link_caps = self.mock_port_rx.link.capabilities.link_caps_status
        link_caps.return_value.mst = False
        self.mock_port_rx.video_capturer.capture_result.buffer = [object()]

        def write_bmp(frame, path, file_type):
            del frame, file_type
            with open(path, "wb") as f:
                f.write(b"BM_FAKE_IMAGE_DATA")

        self.mock_save_frame.side_effect = write_bmp

        reply = self.server.ScreenshotVideoTester(
            video_pb2.ScreenshotVideoTesterRequest(id=FAKE_SERIAL, id_stream=0),
            self.context,
        )
        self.assertEqual(reply.screenshot, b"BM_FAKE_IMAGE_DATA")
        self.context.set_code.assert_not_called()

    @mock.patch("ucd.server.time.sleep")
    def test_screenshot_normal_stream_failure_does_not_report_not_idle(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies normal stream failures do not report capturer not idle."""
        del mock_sleep
        self._open_and_set_role()
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        link_caps = self.mock_port_rx.link.capabilities.link_caps_status
        link_caps.return_value.mst = False
        self.mock_port_rx.video_capturer.status = UniTAP.VideoCaptureStatus.Idle
        self.mock_port_rx.video_capturer.pop_element.side_effect = ValueError(
            "Minimum buffer size must be more than 0"
        )

        with self.assertRaises(RuntimeError) as ctx:
            self.server.ScreenshotVideoTester(
                video_pb2.ScreenshotVideoTesterRequest(
                    id=FAKE_SERIAL, id_stream=0
                ),
                self.context,
            )

        self.context.set_code.assert_called_once_with(
            grpc.StatusCode.UNAVAILABLE
        )
        details = self.context.set_details.call_args[0][0]
        self.assertIn("Minimum buffer size must be more than 0", details)
        self.assertNotIn("Video capturer is not idle", details)
        self.assertNotIn("Video capturer is not idle", str(ctx.exception))

    @mock.patch("ucd.server.time.sleep")
    def test_screenshot_wedged_capturer_reports_not_idle(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies non-idle capturer surfaces 'Video capturer is not idle'."""
        del mock_sleep
        self._open_and_set_role()
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        link_caps = self.mock_port_rx.link.capabilities.link_caps_status
        link_caps.return_value.mst = False
        self.mock_port_rx.video_capturer.status = (
            UniTAP.VideoCaptureStatus.LiveModeActive
        )

        with self.assertRaises(RuntimeError) as ctx:
            self.server.ScreenshotVideoTester(
                video_pb2.ScreenshotVideoTesterRequest(
                    id=FAKE_SERIAL, id_stream=0
                ),
                self.context,
            )

        details = self.context.set_details.call_args[0][0]
        self.assertIn("Video capturer is not idle", details)
        self.assertIn("Video capturer is not idle", str(ctx.exception))

    def test_set_role_fails_when_pdrx_pdtx_firmware_is_zero(self) -> None:
        """Verifies SetRoleVideoTester fails when PDRX/PDTX is 0.0.0."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.mock_io.get_prepared_fw_info.return_value = WEDGED_PD_FW_INFO

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
            self.assertRaises(RuntimeError) as ctx,
        ):
            self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertIn(
            "Corrupted UCD firmware version detected", str(ctx.exception)
        )

    @mock.patch("ucd.server.time.sleep")
    def test_set_role_fails_when_video_capturer_not_idle(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies SetRoleVideoTester fails when video capturer is non-idle."""
        del mock_sleep
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.mock_port_rx.video_capturer.status = (
            UniTAP.VideoCaptureStatus.Malfunction
        )

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            self.assertRaises(RuntimeError) as ctx,
        ):
            self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertIn("Video capturer is not idle", str(ctx.exception))

    def test_set_role_allows_inactive_pdtx_zero_on_dp_source_role(self) -> None:
        """Verifies PDTX: 0.0.0 is allowed on DP-source roles without pdctx."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        dp_source_role = mock.MagicMock(spec=UniTAP.dev.UCD500.DPSourceUSBCSink)
        dp_source_role.dprx = self.mock_port_rx
        dp_source_role.dptx = self.mock_port_tx
        dp_source_role.pdcrx = mock.MagicMock()
        self.mock_dev.select_role.return_value = dp_source_role
        self.mock_io.get_prepared_fw_info.return_value = (
            "UCD-500|2236C961|UX: 2.6.1, UF: 1.3.4, PDRX: 1.4.20, PDTX: 0.0.0|"
            "1.0|2048"
        )

        with mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"):
            reply = self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_DPSOURCE_USBCSINK,
                ),
                self.context,
            )
        self.assertTrue(reply.success)

    def test_set_role_reopens_once_on_initial_ux_zero_stall(self) -> None:
        """Verifies _role_set_quirks reopens and retries on UX: 0.0.0 stall."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        stalled_fw = (
            "UCD-500|2236C961|UX: 0.0.0, UF: 0.0.0, PDRX: 0.0.0, PDTX: 0.0.0|"
            "1.0|2048"
        )
        self.mock_io.get_prepared_fw_info.side_effect = [
            stalled_fw,
            HEALTHY_FW_INFO,
            HEALTHY_FW_INFO,
        ]

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
        ):
            reply = self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertTrue(reply.success)
        self.assertEqual(self.mock_dev.select_role.call_count, 2)
        self.mock_tsilib.close.assert_called_once_with(self.mock_dev)

    def test_set_role_reopens_on_degraded_capture_memory(self) -> None:
        """Verifies a 1 GiB capture-memory report triggers reopen and retry."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.mock_io.get_prepared_fw_info.side_effect = [
            HEALTHY_FW_INFO + "| 1048576 KiB",
            HEALTHY_FW_INFO + "| 16777216 KiB",
            HEALTHY_FW_INFO + "| 16777216 KiB",
        ]

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
        ):
            reply = self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertTrue(reply.success)
        self.assertEqual(self.mock_dev.select_role.call_count, 2)

    def test_set_role_fails_when_capture_memory_stays_degraded(self) -> None:
        """Verifies persistent degraded capture memory fails SetRole."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.mock_io.get_prepared_fw_info.return_value = (
            HEALTHY_FW_INFO + "| 1048576 KiB"
        )

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
            mock.patch.object(self.server, "_hard_reset_and_reopen") as hard,
            self.assertRaises(RuntimeError) as ctx,
        ):
            self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertIn("UCD capture memory degraded", str(ctx.exception))
        hard.assert_called_once()

    def test_set_role_reopens_on_not_existing_role_selected(self) -> None:
        """Verifies _role_set_quirks reopens when select_role raises."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.mock_dev.select_role.side_effect = [
            UniTAP.dev.device.NotExistingRoleSelected(
                "Role is not supported by the device."
            ),
            self.mock_role,
        ]

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
        ):
            reply = self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertTrue(reply.success)
        self.assertEqual(self.mock_dev.select_role.call_count, 2)
        self.mock_tsilib.close.assert_called_once_with(self.mock_dev)

    def test_set_role_reopens_twice_on_already_selected_then_ux_zero(
        self,
    ) -> None:
        """Verifies _role_set_quirks recovers across 2 reopens."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        stalled_fw = (
            "UCD-500|2236C961|UX: 0.0.0, UF: 0.0.0, PDRX: 0.0.0, PDTX: 0.0.0|"
            "1.0|2048"
        )
        self.mock_dev.select_role.side_effect = [
            UniTAP.dev.device.DeviceRoleIsAlreadySelected(
                "Device role is already selected."
            ),
            self.mock_role,
            self.mock_role,
        ]
        self.mock_io.get_prepared_fw_info.side_effect = [
            stalled_fw,
            HEALTHY_FW_INFO,
            HEALTHY_FW_INFO,
        ]

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
        ):
            reply = self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertTrue(reply.success)
        self.assertEqual(self.mock_dev.select_role.call_count, 3)
        self.assertEqual(self.mock_tsilib.close.call_count, 2)

    def test_set_role_recovers_even_when_close_raises(self) -> None:
        """Verifies _select_role still reopens if close() raises on bad dev."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.mock_dev.select_role.side_effect = [
            UniTAP.dev.device.NotExistingRoleSelected(
                "Role is not supported by the device."
            ),
            self.mock_role,
        ]
        self.mock_tsilib.close.side_effect = [
            RuntimeError("USB close error"),
            None,
        ]

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
        ):
            reply = self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertTrue(reply.success)
        self.assertEqual(self.mock_dev.select_role.call_count, 2)
        self.assertEqual(self.mock_tsilib.open.call_count, 2)

    def test_open_video_tester_closes_stale_open_device(self) -> None:
        """Verifies OpenVideoTester closes a stale open handle first."""
        self._open_and_set_role()
        reply = self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.assertTrue(reply.success)
        self.mock_port_rx.video_capturer.stop.assert_called_once()
        self.mock_port_rx.event_capturer.stop.assert_called_once()
        self.mock_port_tx.video_capturer.stop.assert_called_once()
        self.mock_port_tx.event_capturer.stop.assert_called_once()
        self.mock_tsilib.close.assert_called_once_with(self.mock_dev)
        self.assertEqual(self.mock_tsilib.open.call_count, 2)

    def test_close_video_tester_stops_capturers(self) -> None:
        """Verifies CloseVideoTester stops active capturers before closing."""
        self._open_and_set_role()
        reply = self.server.CloseVideoTester(
            video_pb2.CloseVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.assertTrue(reply.success)
        self.mock_port_rx.video_capturer.stop.assert_called_once()
        self.mock_port_rx.event_capturer.stop.assert_called_once()
        self.mock_port_tx.video_capturer.stop.assert_called_once()
        self.mock_port_tx.event_capturer.stop.assert_called_once()
        self.mock_tsilib.close.assert_called_once_with(self.mock_dev)
        self.assertIsNone(self.server._port_rx)
        self.assertIsNone(self.server._port_tx)
        self.assertIsNone(self.server._role)
        self.assertIsNone(self.server._dev)

    @mock.patch("ucd.server.time.sleep")
    def test_power_cycle_invokes_direct_io_reset(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies PowerCycle calls _TSIDevice__io.reset() directly."""
        del mock_sleep
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        with mock.patch.object(
            self.server, "_force_usb_reenumeration", return_value=True
        ):
            self.server.PowerCycle(
                video_pb2.PowerCycleRequest(id=FAKE_SERIAL), self.context
            )
        self.mock_io.reset.assert_called_once()

    def test_stop_event_capture_refreshes_live_fw_version(self) -> None:
        """Verifies StopEventCapture refreshes cached fw_info."""
        self._open_and_set_role()
        tx_fw_info = {"ucd_fw_version": "UX: 1.0.21, PDRX: 0.2.3, PDTX: 0.2.3"}
        rx_fw_info = {"ucd_fw_version": "UX: 1.0.21, PDRX: 0.2.3, PDTX: 0.2.3"}
        self.mock_port_tx.event_capturer._EventCapturer__fw_info = tx_fw_info
        self.mock_port_rx.event_capturer._EventCapturer__fw_info = rx_fw_info
        self.mock_io.get_prepared_fw_info.return_value = WEDGED_PD_FW_INFO

        def _write_html(file_format, path: str) -> None:
            del file_format
            with open(path, "wb") as f:
                f.write(b"<html></html>")

        for ec in (
            self.mock_port_tx.event_capturer,
            self.mock_port_rx.event_capturer,
        ):
            res = ec.pop_all_elements_as_result_object.return_value
            res.save_to_file_all_events.side_effect = _write_html

        self.server.StopEventCapture(
            video_pb2.StopEventCaptureRequest(
                id=FAKE_SERIAL, generate_reports=True
            ),
            self.context,
        )

        self.assertIn("PDRX: 0.0.0, PDTX: 0.0.0", tx_fw_info["ucd_fw_version"])
        self.assertIn("PDRX: 0.0.0, PDTX: 0.0.0", rx_fw_info["ucd_fw_version"])

    @mock.patch("ucd.server.time.sleep")
    def test_ensure_video_capturer_idle_recovers_via_pipeline_reset(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies _ensure_video_capturer_idle resets wedged pipeline."""
        del mock_sleep
        self._open_and_set_role()
        self.mock_port_rx.video_capturer.status = (
            UniTAP.VideoCaptureStatus.LiveModeActive
        )
        self.mock_port_rx.event_capturer.status = (
            UniTAP.EventCaptureStatus.Running
        )
        self.mock_port_rx.event_capturer._EventCapturer__result.buffer = [
            "evt1",
            "evt2",
        ]

        def stop_event_capturer() -> None:
            self.mock_port_rx.event_capturer.status = (
                UniTAP.EventCaptureStatus.Stop
            )
            self.mock_port_rx.event_capturer._EventCapturer__result.buffer = []

        def start_event_capturer() -> None:
            self.mock_port_rx.event_capturer.status = (
                UniTAP.EventCaptureStatus.Running
            )

        def write_port_reg(reg: int, val: int) -> None:
            if (
                reg == 0x301
                and val == 2
                and self.mock_port_rx.event_capturer.status
                == UniTAP.EventCaptureStatus.Stop
            ):
                self.mock_port_rx.video_capturer.status = (
                    UniTAP.VideoCaptureStatus.Idle
                )

        self.mock_port_rx.event_capturer.stop.side_effect = stop_event_capturer
        self.mock_port_rx.event_capturer.start.side_effect = (
            start_event_capturer
        )
        self.mock_port_rx._Port__io.set.side_effect = write_port_reg

        self.server._ensure_video_capturer_idle()

        self.assertEqual(
            self.mock_port_rx.video_capturer.status,
            UniTAP.VideoCaptureStatus.Idle,
        )
        self.mock_port_rx._Port__io.set.assert_has_calls(
            [
                mock.call(0x302, 0),
                mock.call(0x301, 2),
                mock.call(0x5002C004, 1),
            ]
        )
        capturer = self.mock_dev._TSIDevice__capturer
        capturer.clear_bulk_buffer.assert_called_once()
        self.mock_dev._TSIDevice__memory_manager.reset.assert_called_once()
        self.mock_port_rx.event_capturer.start.assert_called_once()
        self.assertEqual(
            self.mock_port_rx.event_capturer._EventCapturer__result.buffer,
            ["evt1", "evt2"],
        )

    @mock.patch("ucd.server.time.sleep")
    def test_ensure_video_capturer_idle_recovers_malfunction_via_pulse(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies Malfunction status clears via 0-frame start/stop pulse."""
        del mock_sleep
        self._open_and_set_role()
        self.mock_port_rx.video_capturer.status = (
            UniTAP.VideoCaptureStatus.Malfunction
        )
        pulsed = {"zero_frame_started": False}

        def start_capturer(
            frames_count: int = 0, stream_number: int = 0
        ) -> None:
            if frames_count == 0 and stream_number == 0:
                pulsed["zero_frame_started"] = True

        def stop_capturer() -> None:
            if pulsed["zero_frame_started"]:
                self.mock_port_rx.video_capturer.status = (
                    UniTAP.VideoCaptureStatus.Idle
                )

        self.mock_port_rx.video_capturer.start.side_effect = start_capturer
        self.mock_port_rx.video_capturer.stop.side_effect = stop_capturer

        self.server._ensure_video_capturer_idle()

        self.assertEqual(
            self.mock_port_rx.video_capturer.status,
            UniTAP.VideoCaptureStatus.Idle,
        )
        self.mock_port_rx.video_capturer.start.assert_called_once_with(
            frames_count=0, stream_number=0
        )

    @mock.patch("ucd.server.time.sleep")
    def test_screenshot_recovers_on_retry_after_min_buffer_size_error(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies ScreenshotVideoTester resets pipeline and retries."""
        del mock_sleep
        self._open_and_set_role()
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        link_caps = self.mock_port_rx.link.capabilities.link_caps_status
        link_caps.return_value.mst = False
        stream = self.mock_port_rx.link.status.stream.return_value
        stream.video_mode.timing.hactive = 3840
        stream.video_mode.timing.vactive = 2160
        stream.video_mode.color_info.bpp = 24
        self.mock_port_rx.video_capturer.pop_element.side_effect = [
            ValueError("Minimum buffer size must be more than 0"),
            None,
        ]
        self.mock_port_rx.video_capturer.capture_result.buffer = [object()]

        def write_bmp(frame, path, file_type) -> None:
            del frame, file_type
            with open(path, "wb") as f:
                f.write(b"BM_RECOVERED_IMAGE")

        self.mock_save_frame.side_effect = write_bmp

        reply = self.server.ScreenshotVideoTester(
            video_pb2.ScreenshotVideoTesterRequest(id=FAKE_SERIAL, id_stream=0),
            self.context,
        )

        self.assertEqual(reply.screenshot, b"BM_RECOVERED_IMAGE")
        capturer = self.mock_dev._TSIDevice__capturer
        capturer.clear_bulk_buffer.assert_called_once()
        self.mock_dev._TSIDevice__memory_manager.reset.assert_called_once()
        self.context.set_code.assert_not_called()

    @mock.patch("ucd.server.time.sleep")
    def test_screenshot_rejects_previously_captured_frame(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies a re-delivered frame (same hardware timestamp) fails."""
        del mock_sleep
        self._open_and_set_role()
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        link_caps = self.mock_port_rx.link.capabilities.link_caps_status
        link_caps.return_value.mst = False
        capture_result = self.mock_port_rx.video_capturer.capture_result

        def write_bmp(frame, path, file_type) -> None:
            del file_type
            with open(path, "wb") as f:
                f.write(b"BM_%d" % frame.timestamp.value)

        self.mock_save_frame.side_effect = write_bmp
        request = video_pb2.ScreenshotVideoTesterRequest(
            id=FAKE_SERIAL, id_stream=0
        )
        old_frame = mock.MagicMock()
        old_frame.timestamp.value = 1000
        capture_result.buffer = [old_frame]
        reply = self.server.ScreenshotVideoTester(request, self.context)
        self.assertEqual(reply.screenshot, b"BM_1000")

        # No new frame latched: the capturer hands back the same frame.
        with self.assertRaisesRegex(RuntimeError, "previously captured frame"):
            self.server.ScreenshotVideoTester(request, self.context)
        self.assertEqual(self.mock_save_frame.call_count, 1)
        self.context.set_code.assert_called_with(grpc.StatusCode.UNAVAILABLE)

        new_frame = mock.MagicMock()
        new_frame.timestamp.value = 2000
        capture_result.buffer = [new_frame]
        reply = self.server.ScreenshotVideoTester(request, self.context)
        self.assertEqual(reply.screenshot, b"BM_2000")

    def test_set_role_recovers_pdrx_zero_in_place_via_pdc_reset(self) -> None:
        """Verifies PDRX: 0.0.0 is recovered in-place via pdcrx reset."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.mock_io.get_prepared_fw_info.side_effect = [
            WEDGED_PD_FW_INFO,
            HEALTHY_FW_INFO,
            HEALTHY_FW_INFO,
        ]

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
        ):
            reply = self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertTrue(reply.success)
        self.mock_role.pdcrx.controls.reset.assert_called_once()
        self.mock_dev.select_role.assert_called_once()
        self.mock_tsilib.close.assert_not_called()

    def test_recover_corrupted_fw_in_place_polls_until_pdrx_healthy_without_reopen(
        self,
    ) -> None:
        """Verifies _recover_corrupted_fw_in_place polls up to 6 times and recovers."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.mock_io.get_prepared_fw_info.side_effect = [
            WEDGED_PD_FW_INFO,
            WEDGED_PD_FW_INFO,
            WEDGED_PD_FW_INFO,
            HEALTHY_FW_INFO,
            HEALTHY_FW_INFO,
        ]

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep") as mock_sleep,
        ):
            reply = self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertTrue(reply.success)
        self.mock_role.pdcrx.controls.reset.assert_called_once()
        self.mock_dev.select_role.assert_called_once()
        self.mock_tsilib.close.assert_not_called()
        mock_sleep.assert_any_call(0.5)

    def test_role_set_quirks_recovers_pdrx_wedged_after_reconnect(self) -> None:
        """Verifies _role_set_quirks recovers PDRX wedged after reconnect."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.mock_io.get_prepared_fw_info.side_effect = [
            HEALTHY_FW_INFO,
            WEDGED_PD_FW_INFO,
            HEALTHY_FW_INFO,
            HEALTHY_FW_INFO,
        ]

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
            mock.patch.object(
                self.server,
                "_recover_corrupted_fw_in_place",
                wraps=self.server._recover_corrupted_fw_in_place,
            ) as spy_recover,
        ):
            reply = self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertTrue(reply.success)
        spy_recover.assert_called_once()
        self.mock_role.pdcrx.controls.reset.assert_called_once()

    def test_role_set_quirks_raises_when_pdrx_wedged_after_reconnect_unrecoverable(
        self,
    ) -> None:
        """Verifies _role_set_quirks raises RuntimeError if PDRX remains 0.0.0."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.mock_io.get_prepared_fw_info.side_effect = itertools.chain(
            [HEALTHY_FW_INFO], itertools.repeat(WEDGED_PD_FW_INFO)
        )

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
            self.assertRaises(RuntimeError) as ctx,
        ):
            self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertIn(
            "Corrupted UCD firmware version after USB-PD quirks",
            str(ctx.exception),
        )
        self.mock_role.pdcrx.controls.reset.assert_called_once()
        self.mock_role.pdctx.controls.reset.assert_called_once()

    def test_set_role_recovers_pdrx_zero_via_reopen_when_pdc_reset_insufficient(
        self,
    ) -> None:
        """Verifies _select_role reopens handle if in-place PDC reset fails."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        # 1 role-select read + 6 RX polls + 6 TX polls stay wedged.
        self.mock_io.get_prepared_fw_info.side_effect = [
            WEDGED_PD_FW_INFO
        ] * 13 + [HEALTHY_FW_INFO, HEALTHY_FW_INFO]

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
        ):
            reply = self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertTrue(reply.success)
        self.mock_role.pdcrx.controls.reset.assert_called_once()
        self.mock_role.pdctx.controls.reset.assert_called_once()
        self.assertEqual(self.mock_dev.select_role.call_count, 2)
        self.mock_tsilib.close.assert_called_once_with(self.mock_dev)

    def test_set_role_allows_benign_ux_only_zero_after_retries_exhausted(
        self,
    ) -> None:
        """Verifies benign UX: 0.0.0 with healthy UF/PDRX succeeds at end."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        benign_ux_zero_fw = (
            "UCD-500|2236C961|UX: 0.0.0, UF: 1.0.22, PDRX: 0.2.3, PDTX: 0.2.3|"
            "1.0|2048"
        )
        self.mock_io.get_prepared_fw_info.return_value = benign_ux_zero_fw

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
        ):
            reply = self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertTrue(reply.success)
        self.mock_io.set.assert_called_with(0x210, 0x40000000)
        self.assertEqual(self.mock_dev.select_role.call_count, 3)

    def test_set_role_recovers_pdrx_zero_with_concurrent_benign_ux_zero(
        self,
    ) -> None:
        """Verifies pdcrx is reset even when UX: 0.0.0 is also present."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        ux_and_pdrx_zero_fw = (
            "UCD-500|2236C961|UX: 0.0.0, UF: 1.0.22, PDRX: 0.0.0, PDTX: 0.2.3|"
            "1.0|2048"
        )
        benign_ux_zero_fw = (
            "UCD-500|2236C961|UX: 0.0.0, UF: 1.0.22, PDRX: 0.2.3, PDTX: 0.2.3|"
            "1.0|2048"
        )
        self.mock_io.get_prepared_fw_info.side_effect = [
            ux_and_pdrx_zero_fw
        ] + [benign_ux_zero_fw] * 5

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
        ):
            reply = self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertTrue(reply.success)
        self.mock_role.pdcrx.controls.reset.assert_called_once()
        self.mock_io.set.assert_called_with(0x210, 0x40000000)
        self.assertEqual(self.mock_dev.select_role.call_count, 3)

    @mock.patch("ucd.server.time.sleep")
    def test_pipeline_reset_prefers_tsi_port_io_and_close_breaks_ref_cycle(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies _TSIPort__io lookup and _close_device cycle break."""
        del mock_sleep
        self._open_and_set_role()
        tsi_port_io = mock.MagicMock()
        self.mock_port_rx._TSIPort__io = tsi_port_io
        self.server._reset_video_capturer_pipeline()

        tsi_port_io.set.assert_has_calls(
            [
                mock.call(0x302, 0),
                mock.call(0x301, 2),
                mock.call(0x5002C004, 1),
            ]
        )

        self.server._close_device()
        self.assertIsNone(self.mock_dev.opf_handler)
        self.mock_io.set_role.assert_called_with(None)

    def test_select_role_clears_existing_role_when_switching_roles(
        self,
    ) -> None:
        """Verifies switching roles clears SDK role and reopens TSI handle."""
        self._open_and_set_role()
        self.mock_io.set_role.reset_mock()
        dp_role = mock.MagicMock(spec=UniTAP.dev.UCD500.DPSourceUSBCSink)
        dp_role.dprx = self.mock_port_rx
        dp_role.dptx = self.mock_port_tx
        dp_role.pdcrx = mock.MagicMock()
        self.mock_dev.select_role.return_value = dp_role

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
        ):
            reply = self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_DPSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertTrue(reply.success)
        self.mock_io.set_role.assert_called_once_with(None)
        self.mock_tsilib.close.assert_called_once_with(self.mock_dev)
        self.assertEqual(self.mock_tsilib.open.call_count, 2)

    def test_select_role_recovers_from_empty_role_list(self) -> None:
        """Verifies _select_role reopens and rescans when role_list is []."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.mock_dev._TSIDevice__role_list = []

        def reopen_with_roles(serial: str):
            del serial
            self.mock_dev._TSIDevice__role_list = [
                UniTAP.dev.UCD500.USBCSourceUSBCSink
            ]
            return self.mock_dev

        self.mock_tsilib.open.side_effect = reopen_with_roles

        with (
            mock.patch(
                "ucd.server.UniTAP.libs.lib_tsi.tsi.TSIX_DEV_RescanDevices"
            ) as mock_rescan,
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
        ):
            reply = self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertTrue(reply.success)
        self.mock_tsilib.close.assert_called_once_with(self.mock_dev)
        mock_rescan.assert_called_once()
        self.assertEqual(self.mock_dev.select_role.call_count, 1)

    def test_select_role_tier3_hard_recovery_polls_until_roles_populated(
        self,
    ) -> None:
        """Verifies Tier 3 hard recovery runs NIOS reset, bounce, and poll."""
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.mock_dev.select_role.side_effect = [
            UniTAP.dev.device.NotExistingRoleSelected("Attempt 1 failed"),
            UniTAP.dev.device.NotExistingRoleSelected("Attempt 2 failed"),
            self.mock_role,
        ]

        booting_dev = mock.MagicMock()
        booting_dev._TSIDevice__role_list = []
        self.mock_dev._TSIDevice__role_list = [
            UniTAP.dev.UCD500.USBCSourceUSBCSink
        ]
        self.mock_tsilib.open.side_effect = [
            self.mock_dev,
            RuntimeError("USB still enumerating"),
            booting_dev,
            self.mock_dev,
        ]

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch("ucd.server.time.sleep"),
            mock.patch.object(
                self.server, "_force_usb_reenumeration", return_value=True
            ) as mock_usb_bounce,
        ):
            reply = self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(
                    id=FAKE_SERIAL,
                    role=video_pb2.ROLE_USBCSOURCE_USBCSINK,
                ),
                self.context,
            )

        self.assertTrue(reply.success)
        self.mock_io.reset.assert_called_once()
        mock_usb_bounce.assert_called_once_with(FAKE_SERIAL)
        self.assertEqual(self.mock_dev.select_role.call_count, 3)

    @mock.patch("ucd.server.time.sleep")
    def test_power_cycle_polls_rescan_and_restores_role(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies PowerCycle waits 30s, polls rescan, and restores role."""
        self._open_and_set_role()
        self.mock_tsilib._TsiLib__device_list = [self.mock_dev]
        booting_dev = mock.MagicMock()
        booting_dev._TSIDevice__role_list = []
        ready_dev = self.mock_dev
        ready_dev._TSIDevice__role_list = [UniTAP.dev.UCD500.USBCSourceUSBCSink]
        self.mock_tsilib.open.side_effect = [
            RuntimeError("Device not yet enumerated"),
            booting_dev,
            ready_dev,
        ]

        with (
            mock.patch(
                "ucd.server.UniTAP.libs.lib_tsi.tsi.TSIX_DEV_RescanDevices"
            ) as mock_rescan,
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch.object(
                self.server, "_force_usb_reenumeration", return_value=True
            ) as mock_usb_bounce,
        ):
            self.server.PowerCycle(
                video_pb2.PowerCycleRequest(id=FAKE_SERIAL),
                self.context,
            )

        self.mock_io.reset.assert_called_once()
        self.assertEqual(self.server._HW_RESET_INITIAL_WAIT_SEC, 30)
        mock_sleep.assert_any_call(30)
        mock_usb_bounce.assert_called_once_with(FAKE_SERIAL)
        self.assertEqual(mock_rescan.call_count, 3)
        self.assertEqual(self.mock_dev.select_role.call_count, 2)
        self.assertEqual(self.mock_tsilib._TsiLib__device_list, [])

    @mock.patch("ucd.server.time.sleep")
    def test_power_cycle_rejects_mismatched_serial(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies PowerCycle rejects a mismatched request.id when open."""
        del mock_sleep
        self._open_and_set_role()
        self.mock_io.reset.reset_mock()

        with (
            mock.patch.object(
                self.server, "_force_usb_reenumeration"
            ) as mock_usb_bounce,
            self.assertRaises(RuntimeError) as ctx,
        ):
            self.server.PowerCycle(
                video_pb2.PowerCycleRequest(id="WRONG_SERIAL"),
                self.context,
            )

        self.assertIn(
            f"Serial 'WRONG_SERIAL' is not the active device '{FAKE_SERIAL}'",
            str(ctx.exception),
        )
        self.mock_io.reset.assert_not_called()
        mock_usb_bounce.assert_not_called()
        self.assertEqual(self.server._serial, FAKE_SERIAL)

    @mock.patch("ucd.server.time.sleep")
    def test_close_then_power_cycle_leaves_device_closed_without_role_set(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies CloseVideoTester + PowerCycle leaves tester closed."""
        del mock_sleep
        self._open_and_set_role()
        self.server.CloseVideoTester(
            video_pb2.CloseVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.assertIsNone(self.server._last_requested_role)
        self.assertIsNone(self.server._dev)
        self.assertIsNone(self.server._serial)
        self.mock_dev.select_role.reset_mock()

        with mock.patch.object(
            self.server, "_force_usb_reenumeration", return_value=True
        ):
            self.server.PowerCycle(
                video_pb2.PowerCycleRequest(id=FAKE_SERIAL), self.context
            )

        self.mock_dev.select_role.assert_not_called()
        self.assertIsNone(self.server._dev)
        self.assertIsNone(self.server._role)
        self.assertIsNone(self.server._serial)
        self.assertIsNone(self.server._last_requested_role)

    @mock.patch("ucd.server.time.sleep")
    def test_screenshot_retries_on_dsc_decode_error_minus_5_and_cleans_temp_bmp(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies DSC -5 error triggers retry and unlinks temp BMP files."""
        self._open_and_set_role()
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        link_caps = self.mock_port_rx.link.capabilities.link_caps_status
        link_caps.return_value.mst = False
        self.mock_port_rx.video_capturer.capture_result.buffer = [object()]

        seen_paths: list[str] = []
        attempt_counter = {"count": 0}

        def save_bmp(frame, path, file_type) -> None:
            del frame, file_type
            seen_paths.append(path)
            attempt_counter["count"] += 1
            if attempt_counter["count"] == 1:
                with open(path, "wb") as f:
                    f.write(b"PARTIAL")
                raise RuntimeError("Decoding failed with error code: -5")
            with open(path, "wb") as f:
                f.write(b"BM_DSC_DECODED_OK")

        self.mock_save_frame.side_effect = save_bmp

        reply = self.server.ScreenshotVideoTester(
            video_pb2.ScreenshotVideoTesterRequest(id=FAKE_SERIAL, id_stream=0),
            self.context,
        )

        self.assertEqual(reply.screenshot, b"BM_DSC_DECODED_OK")
        self.assertEqual(len(seen_paths), 2)
        for path in seen_paths:
            self.assertFalse(os.path.exists(path))
        mock_sleep.assert_any_call(self.server._SCREENSHOT_RETRY_DELAY_SEC)

    @mock.patch("ucd.server.time.sleep")
    def test_screenshot_encodes_frame_without_holding_ucd_lock(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies other RPCs can take the UCD lock while a frame encodes."""
        del mock_sleep
        self._open_and_set_role()
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        link_caps = self.mock_port_rx.link.capabilities.link_caps_status
        link_caps.return_value.mst = False
        frame = object()
        self.mock_port_rx.video_capturer.capture_result.buffer = [frame]
        lock_free_during_encode: list[bool] = []

        def probe_lock() -> None:
            acquired = self.server._lock.acquire(blocking=False)
            if acquired:
                self.server._lock.release()
            lock_free_during_encode.append(acquired)

        def write_bmp(saved_frame, path, file_type) -> None:
            del file_type
            self.assertIs(saved_frame, frame)
            # A concurrent capture clearing the buffer must not matter.
            self.mock_port_rx.video_capturer.capture_result.buffer = []
            prober = threading.Thread(target=probe_lock)
            prober.start()
            prober.join()
            with open(path, "wb") as f:
                f.write(b"BM_UNLOCKED")

        self.mock_save_frame.side_effect = write_bmp

        reply = self.server.ScreenshotVideoTester(
            video_pb2.ScreenshotVideoTesterRequest(id=FAKE_SERIAL, id_stream=0),
            self.context,
        )

        self.assertEqual(reply.screenshot, b"BM_UNLOCKED")
        self.assertEqual(lock_free_during_encode, [True])

    @mock.patch("ucd.server.time.sleep")
    def test_screenshot_decodes_dsc_frames_natively(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies DSC frames bypass UniTAP's slow Python save path."""
        del mock_sleep
        self._open_and_set_role()
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        link_caps = self.mock_port_rx.link.capabilities.link_caps_status
        link_caps.return_value.mst = False
        frame = UniTAP.VideoFrameDSC()
        self.mock_port_rx.video_capturer.capture_result.buffer = [frame]

        def write_bmp(saved_frame, path) -> None:
            self.assertIs(saved_frame, frame)
            with open(path, "wb") as f:
                f.write(b"BM_DSC")

        with mock.patch.object(
            ucd_server, "_save_dsc_frame_as_bmp", side_effect=write_bmp
        ):
            reply = self.server.ScreenshotVideoTester(
                video_pb2.ScreenshotVideoTesterRequest(
                    id=FAKE_SERIAL, id_stream=0
                ),
                self.context,
            )

        self.assertEqual(reply.screenshot, b"BM_DSC")
        self.mock_save_frame.assert_not_called()

    @mock.patch("ucd.server.time.sleep")
    def test_screenshot_stops_retrying_once_client_is_gone(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies no new capture attempt starts after the client gave up."""
        del mock_sleep
        self._open_and_set_role()
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        link_caps = self.mock_port_rx.link.capabilities.link_caps_status
        link_caps.return_value.mst = False
        self.mock_port_rx.video_capturer.capture_result.buffer = [object()]
        self.mock_save_frame.side_effect = RuntimeError(
            "Decoding failed with error code: -5"
        )
        self.context.is_active.return_value = False

        with self.assertRaises(RuntimeError):
            self.server.ScreenshotVideoTester(
                video_pb2.ScreenshotVideoTesterRequest(
                    id=FAKE_SERIAL, id_stream=0
                ),
                self.context,
            )

        self.mock_port_rx.video_capturer.pop_element.assert_called_once()
        self.context.set_code.assert_called_once_with(
            grpc.StatusCode.UNAVAILABLE
        )

    def test_save_dsc_frame_as_bmp_prepends_header_and_frees_image(
        self,
    ) -> None:
        """Verifies the DSCF header is always prepended and the image freed."""
        dscl = mock.MagicMock()
        uicl = mock.MagicMock(UICL_SUCCESS=0)
        uicl.UICL_SaveToFile.return_value = -1
        fake_modules = {
            "UniTAP.libs": mock.MagicMock(),
            "UniTAP.libs.lib_dscl": mock.MagicMock(dscl=dscl),
            "UniTAP.libs.lib_uicl": mock.MagicMock(uicl=uicl),
        }
        frame = mock.MagicMock()
        # b"DSCF" mid-payload made UniTAP skip the header and fail with -25.
        frame.data = bytearray(b"PPS..DSCF..SLICES")
        frame.compression_info.is_simple_as_444 = False

        with mock.patch.dict(sys.modules, fake_modules):
            with self.assertRaisesRegex(RuntimeError, "failed: -1"):
                ucd_server._save_dsc_frame_as_bmp(frame, "unused.bmp")

        encoded = dscl.DSCL_Decode.call_args.args[0]
        self.assertEqual(bytes(encoded.DataPtr), b"DSCFPPS..DSCF..SLICES")
        self.assertEqual(encoded.DataSize, len(b"DSCFPPS..DSCF..SLICES"))
        uicl.UICL_FreeImage.assert_called_once_with(
            dscl.DSCL_Decode.return_value
        )

    @mock.patch("ucd.server.time.sleep")
    def test_screenshot_preserves_active_event_capture(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies ScreenshotVideoTester re-arms event capture if active."""
        del mock_sleep
        self._open_and_set_role()
        self.server.StartEventCapture(
            video_pb2.StartEventCaptureRequest(id=FAKE_SERIAL), self.context
        )
        self.assertTrue(self.server._event_capture_active)

        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        link_caps = self.mock_port_rx.link.capabilities.link_caps_status
        link_caps.return_value.mst = False
        self.mock_port_rx.video_capturer.capture_result.buffer = [object()]

        def write_bmp(frame, path, file_type) -> None:
            del frame, file_type
            with open(path, "wb") as f:
                f.write(b"BM_WITH_EVENTS")

        self.mock_save_frame.side_effect = write_bmp

        self.server.ScreenshotVideoTester(
            video_pb2.ScreenshotVideoTesterRequest(id=FAKE_SERIAL, id_stream=0),
            self.context,
        )
        self.mock_port_rx._Port__io.set.assert_any_call(0x301, 1)

    def test_stop_event_capture_and_load_edid_clean_up_temp_files(
        self,
    ) -> None:
        """Verifies StopEventCapture and LoadEdidVideoTester unlink temps."""
        self._open_and_set_role()
        event_paths: list[str] = []

        def save_events(file_format, path) -> None:
            del file_format
            event_paths.append(path)
            with open(path, "wb") as f:
                f.write(b"<html>events</html>")

        tx_capturer = self.mock_port_tx.event_capturer
        rx_capturer = self.mock_port_rx.event_capturer
        tx_res = tx_capturer.pop_all_elements_as_result_object.return_value
        rx_res = rx_capturer.pop_all_elements_as_result_object.return_value
        tx_res.save_to_file_all_events.side_effect = save_events
        rx_res.save_to_file_all_events.side_effect = save_events
        tx_res.buffer = [self._make_event_packet(3)]
        rx_res.buffer = [self._make_event_packet(5)]

        resp = self.server.StopEventCapture(
            video_pb2.StopEventCaptureRequest(
                id=FAKE_SERIAL, generate_reports=True
            ),
            self.context,
        )
        self.assertEqual(resp.summary.total_events, 2)
        self.assertEqual(resp.dptx_capture_html, b"<html>events</html>")
        self.assertEqual(resp.dprx_capture_html, b"<html>events</html>")
        self.assertEqual(len(event_paths), 2)
        for path in event_paths:
            self.assertFalse(os.path.exists(path))

        edid_paths: list[str] = []

        def load_edid(path, load_on_device, stream):
            del load_on_device, stream
            edid_paths.append(path)
            self.assertTrue(os.path.exists(path))
            return [1]

        self.mock_port_rx.edid.load_edid.side_effect = load_edid
        edid_resp = self.server.LoadEdidVideoTester(
            video_pb2.LoadEdidVideoTesterRequest(
                id=FAKE_SERIAL, edid=b"\x00\xff" * 64, id_stream=0
            ),
            self.context,
        )
        self.assertTrue(edid_resp.success)
        self.assertEqual(len(edid_paths), 1)
        self.assertFalse(os.path.exists(edid_paths[0]))

    def test_load_edid_rejects_out_of_range_stream(self) -> None:
        """Verifies valid stream >= 1 loads and out-of-range is rejected."""
        self._open_and_set_role()
        edid = self.mock_port_rx.edid
        edid.load_edid.return_value = [1]

        resp = self.server.LoadEdidVideoTester(
            video_pb2.LoadEdidVideoTesterRequest(
                id=FAKE_SERIAL, edid=b"\x00\xff" * 64, id_stream=1
            ),
            self.context,
        )
        self.assertTrue(resp.success)
        self.assertEqual(edid.load_edid.call_args.kwargs["stream"], 1)

        with self.assertRaises(ValueError):
            self.server.LoadEdidVideoTester(
                video_pb2.LoadEdidVideoTesterRequest(
                    id=FAKE_SERIAL, edid=b"\x00\xff" * 64, id_stream=4
                ),
                self.context,
            )
        edid.load_edid.assert_called_once()  # Rejected request never writes.
        self.assertEqual(
            self.context.abort.call_args.args[0],
            grpc.StatusCode.INVALID_ARGUMENT,
        )

    def test_load_edid_verifies_readback(self) -> None:
        """Verifies LoadEdidVideoTester checks read_i2c() match."""
        self._open_and_set_role()
        edid = self.mock_port_rx.edid
        edid.load_edid.return_value = [1]
        expected = b"\x00\xff" * 64
        cases = {
            "exact match": (expected, True),
            "match with trailing padding": (expected + b"\x00" * 128, True),
            "empty (failed TSI_EDID_TE_INPUT read)": (b"", False),
            "truncated": (expected[:64], False),
            "stale factory EDID (write dropped)": (b"\xaa\xbb" * 64, False),
        }
        for name, (read_back, want) in cases.items():
            with self.subTest(name):
                edid.read_i2c.return_value = bytearray(read_back)
                resp = self.server.LoadEdidVideoTester(
                    video_pb2.LoadEdidVideoTesterRequest(
                        id=FAKE_SERIAL, edid=expected, id_stream=1
                    ),
                    self.context,
                )
                self.assertEqual(resp.success, want)

    def test_synchronized_lock_serializes_concurrent_rpcs(self) -> None:
        """Verifies self._lock prevents overlapping RPC execution."""
        self._open_and_set_role()
        in_first = threading.Event()
        release_first = threading.Event()
        execution_order: list[str] = []

        def slow_get_testers():
            execution_order.append("first_enter")
            in_first.set()
            release_first.wait(timeout=2.0)
            execution_order.append("first_exit")
            return [f"0: UCD-500 [{FAKE_SERIAL}]"]

        self.mock_tsilib.get_list_of_available_devices.side_effect = (
            slow_get_testers
        )
        self.mock_dev.available_roles = [UniTAP.dev.UCD500.USBCSourceUSBCSink]

        def call_get_roles():
            in_first.wait(timeout=2.0)
            second_started.set()
            self.server.GetRolesVideoTester(
                video_pb2.GetRolesRequest(id=FAKE_SERIAL), self.context
            )
            execution_order.append("second_done")

        second_started = threading.Event()
        worker = threading.Thread(target=call_get_roles)
        worker.start()
        in_first_thread = threading.Thread(
            target=self.server.GetVideoTesters, args=(None, self.context)
        )
        in_first_thread.start()
        in_first.wait(timeout=2.0)
        second_started.wait(timeout=2.0)
        release_first.set()
        in_first_thread.join(timeout=2.0)
        worker.join(timeout=2.0)

        self.assertEqual(
            execution_order, ["first_enter", "first_exit", "second_done"]
        )

    def test_synchronized_lock_timeout_with_context_time_remaining(
        self,
    ) -> None:
        """Verifies @synchronized bounds lock wait with time_remaining()."""
        self._open_and_set_role()
        lock_held = threading.Event()
        release_lock = threading.Event()

        def hold_lock() -> None:
            with self.server._lock:
                lock_held.set()
                release_lock.wait(timeout=2.0)

        holder = threading.Thread(target=hold_lock)
        holder.start()
        lock_held.wait(timeout=2.0)
        try:
            timed_context = mock.MagicMock()
            timed_context.time_remaining.return_value = 0.01

            with self.assertRaises(TimeoutError):
                self.server.PowerCycle(
                    video_pb2.PowerCycleRequest(id=FAKE_SERIAL),
                    timed_context,
                )

            timed_context.set_code.assert_called_once_with(
                grpc.StatusCode.DEADLINE_EXCEEDED
            )
            timed_context.abort.assert_called_once()
        finally:
            release_lock.set()
            holder.join(timeout=2.0)

    def test_synchronized_lock_timeout_caps_gpr_inf_future_deadline(
        self,
    ) -> None:
        """Verifies unset gRPC deadline (gpr_inf_future) does not overflow."""
        self.assertIsInstance(self.server._lock, type(threading.RLock()))
        self.assertEqual(self.server._LOCK_TIMEOUT_SEC, 90.0)
        self.mock_tsilib.get_list_of_available_devices.return_value = [
            f"0: UCD-500 [{FAKE_SERIAL}]"
        ]

        inf_future_ctx = mock.MagicMock()
        # grpcio returns INT64_MAX ns (~9223372036.854776s > TIMEOUT_MAX) when
        # a client does not set a gRPC deadline.
        inf_future_ctx.time_remaining.return_value = 9223372036.854776

        _, capped_timeout = ucd_server._get_lock_timeout(
            self.server, (None, inf_future_ctx), {}
        )
        self.assertEqual(capped_timeout, 90.0)

        reply = self.server.GetVideoTesters(None, inf_future_ctx)
        self.assertEqual(len(reply.testers), 1)
        self.assertEqual(reply.testers[0].id, FAKE_SERIAL)

        short_ctx = mock.MagicMock()
        short_ctx.time_remaining.return_value = 12.5
        _, short_timeout = ucd_server._get_lock_timeout(
            self.server, (None, short_ctx), {}
        )
        self.assertEqual(short_timeout, 12.5)

    def test_ucd422_server_inherits_tiered_role_selection(self) -> None:
        """Verifies Ucd422Server uses UcdServer._select_role and binds hdrx."""
        hdmi_server = ucd422.Ucd422Server()
        hdmi_role = mock.MagicMock(spec=UniTAP.dev.UCD422.HDMISourceHDMISink)
        hdmi_role.hdrx = mock.MagicMock()
        hdmi_role.hdrx.video_capturer.status = UniTAP.VideoCaptureStatus.Idle
        self.mock_dev.select_role.side_effect = [
            UniTAP.dev.device.NotExistingRoleSelected("Transient open race"),
            hdmi_role,
        ]
        hdmi_server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )

        reply = hdmi_server.SetRoleVideoTester(
            video_pb2.SetRoleRequest(
                id=FAKE_SERIAL,
                role=video_pb2.ROLE_HDMISOURCE_HDMISINK,
            ),
            self.context,
        )
        self.assertTrue(reply.success)
        self.assertIs(hdmi_server._port_rx, hdmi_role.hdrx)

    def test_ucd422_live_capture_omits_stream_number(self) -> None:
        """UniTAP 3.12 HDMI capturer start() takes no stream_number."""
        hdmi_server = ucd422.Ucd422Server()
        capturer = mock.MagicMock()
        hdmi_server._start_live_capture(capturer, stream_number=0)
        capturer.start.assert_called_once_with(frames_count=0)

    def test_ucd422_stops_live_capture_started_by_stream_status(self) -> None:
        """HDMI stream status reads leave live capture on; Ucd422 stops it."""
        hdmi_server = ucd422.Ucd422Server()
        hdmi_server._port_rx = mock.MagicMock()
        port_io = mock.MagicMock()
        stream = hdmi_server._port_rx.link.status.stream.return_value

        with mock.patch.object(
            hdmi_server, "_get_rx_port_io", return_value=port_io
        ):
            self.assertIs(hdmi_server._read_stream_status(0), stream)
        port_io.set.assert_called_once_with(
            hdmi_server._TSI_W_CAP_COMMAND, hdmi_server._TSI_CAP_CMD_STOP
        )

    @staticmethod
    def _build_edid_with_cta_payload(cta_data_blocks: bytes) -> bytes:
        base = bytearray(128)
        base[126] = 1
        cta = bytearray(128)
        cta[0] = 0x02
        cta[1] = 0x03
        cta[2] = 4 + len(cta_data_blocks)
        cta[4 : 4 + len(cta_data_blocks)] = cta_data_blocks
        return bytes(base) + bytes(cta)

    @mock.patch("ucd.ucd422.time.sleep")
    def test_ucd422_load_edid_sets_matching_hdmi_mode(self, mock_sleep) -> None:
        """Verifies deferred HdmiModeRx update from CTA HF-VSDB before HPD."""
        hdmi_server = ucd422.Ucd422Server()
        hdmi_role = mock.MagicMock(spec=UniTAP.dev.UCD422.HDMISourceHDMISink)
        hdmi_role.hdrx = mock.MagicMock()
        hdmi_role.hdrx.video_capturer.status = UniTAP.VideoCaptureStatus.Idle
        hdmi_role.hdrx.video_capturer.max_stream_number = 1
        hdmi_role.hdrx.edid.load_edid.return_value = [1]
        hdmi_role.hdrx.link.status.hdmi_mode = UniTAP.HdmiModeRx.HDMI_2_1
        self.mock_dev.select_role.return_value = hdmi_role
        hdmi_server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        hdmi_server.SetRoleVideoTester(
            video_pb2.SetRoleRequest(
                id=FAKE_SERIAL,
                role=video_pb2.ROLE_HDMISOURCE_HDMISINK,
            ),
            self.context,
        )

        # 1. HDMI 1.4 EDID: LoadEdid + Attach(False) defers hdmi_mode write.
        edid_14 = self._build_edid_with_cta_payload(
            b"\x67\x03\x0c\x00\x10\x00\xb8\x1e"
        )
        hdmi_role.hdrx.edid.read_i2c.return_value = bytearray(edid_14)
        resp_14 = hdmi_server.LoadEdidVideoTester(
            video_pb2.LoadEdidVideoTesterRequest(
                id=FAKE_SERIAL, edid=edid_14, id_stream=0
            ),
            self.context,
        )
        self.assertTrue(resp_14.success)
        hdmi_server.AttachVideoTester(
            video_pb2.AttachVideoTesterRequest(id=FAKE_SERIAL, attach=False),
            self.context,
        )
        self.assertEqual(
            hdmi_role.hdrx.link.status.hdmi_mode, UniTAP.HdmiModeRx.HDMI_2_1
        )
        mock_sleep.assert_not_called()

        # Attach(True) applies deferred HDMI_1_4 mode and sleeps 2.5s.
        hdmi_server.AttachVideoTester(
            video_pb2.AttachVideoTesterRequest(id=FAKE_SERIAL, attach=True),
            self.context,
        )
        self.assertEqual(
            hdmi_role.hdrx.link.status.hdmi_mode, UniTAP.HdmiModeRx.HDMI_1_4
        )
        mock_sleep.assert_called_once_with(2.5)
        mock_sleep.reset_mock()

        # Repeating same EDID + Attach(True) is a no-op without 2.5s sleep.
        resp_14_repeat = hdmi_server.LoadEdidVideoTester(
            video_pb2.LoadEdidVideoTesterRequest(
                id=FAKE_SERIAL, edid=edid_14, id_stream=0
            ),
            self.context,
        )
        self.assertTrue(resp_14_repeat.success)
        hdmi_server.AttachVideoTester(
            video_pb2.AttachVideoTesterRequest(id=FAKE_SERIAL, attach=True),
            self.context,
        )
        self.assertEqual(
            hdmi_role.hdrx.link.status.hdmi_mode, UniTAP.HdmiModeRx.HDMI_1_4
        )
        mock_sleep.assert_not_called()

        # 2. HDMI 2.0 EDID (HF-VSDB 0xC45DD8 with Max_FRL_Rate=0) on Attach.
        edid_20 = self._build_edid_with_cta_payload(
            b"\x67\x03\x0c\x00\x10\x00\xb8\x3c"
            b"\x67\xd8\x5d\xc4\x01\x78\x80\x00"
        )
        hdmi_role.hdrx.edid.read_i2c.return_value = bytearray(edid_20)
        resp_20 = hdmi_server.LoadEdidVideoTester(
            video_pb2.LoadEdidVideoTesterRequest(
                id=FAKE_SERIAL, edid=edid_20, id_stream=0
            ),
            self.context,
        )
        self.assertTrue(resp_20.success)
        hdmi_server.AttachVideoTester(
            video_pb2.AttachVideoTesterRequest(id=FAKE_SERIAL, attach=True),
            self.context,
        )
        self.assertEqual(
            hdmi_role.hdrx.link.status.hdmi_mode, UniTAP.HdmiModeRx.HDMI_2_0
        )
        mock_sleep.assert_called_once_with(2.5)
        mock_sleep.reset_mock()

        # 3. HDMI 2.1 EDID applied inside HpdPulse without extra 2.5s sleep.
        edid_21 = self._build_edid_with_cta_payload(
            b"\x67\x03\x0c\x00\x10\x00\xb8\x3c"
            b"\x67\xd8\x5d\xc4\x01\x78\x80\x67"
        )
        hdmi_role.hdrx.edid.read_i2c.return_value = bytearray(edid_21)
        resp_21 = hdmi_server.LoadEdidVideoTester(
            video_pb2.LoadEdidVideoTesterRequest(
                id=FAKE_SERIAL, edid=edid_21, id_stream=0
            ),
            self.context,
        )
        self.assertTrue(resp_21.success)
        hdmi_server.HpdPulseVideoTester(
            video_pb2.HpdPulseVideoTesterRequest(id=FAKE_SERIAL),
            self.context,
        )
        self.assertEqual(
            hdmi_role.hdrx.link.status.hdmi_mode, UniTAP.HdmiModeRx.HDMI_2_1
        )
        mock_sleep.assert_called_once_with(3)

    def test_ucd422_infers_hdmi_2_1_from_hf_scdb(self) -> None:
        """Verifies HF-SCDB (extended tag 0x79) is parsed like HF-VSDB."""
        scdb_frl = self._build_edid_with_cta_payload(
            b"\xe7\x79\x00\x00\x01\x78\x80\x67"
        )
        scdb_tmds = self._build_edid_with_cta_payload(
            b"\xe7\x79\x00\x00\x01\x78\x80\x00"
        )
        self.assertEqual(
            ucd422._infer_hdmi_mode_from_edid(scdb_frl),
            UniTAP.HdmiModeRx.HDMI_2_1,
        )
        self.assertEqual(
            ucd422._infer_hdmi_mode_from_edid(scdb_tmds),
            UniTAP.HdmiModeRx.HDMI_2_0,
        )

    @mock.patch("ucd.ucd422.time.sleep")
    @mock.patch("ucd.ucd422.time.monotonic")
    def test_ucd422_relatches_stuck_rx_with_one_hpd_pulse(
        self, mock_monotonic: mock.MagicMock, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies the b/586509400 workaround pulses HPD only once."""
        hdmi_server = ucd422.Ucd422Server()
        hdmi_server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        status = mock.MagicMock()
        status.hpd_status = True
        status.channel_lock = [False, False, False, False]
        hdmi_server._port_rx = mock.MagicMock()
        hdmi_server._port_rx.link.status = status
        port_io = mock.MagicMock()
        port_io.get.return_value = (13, [0] * 13, 3)
        attach = video_pb2.AttachVideoTesterRequest(id=FAKE_SERIAL, attach=True)

        def read_status_at(now: float) -> None:
            mock_monotonic.return_value = now
            with mock.patch.object(
                hdmi_server, "_get_rx_port_io", return_value=port_io
            ):
                with self.assertRaises(ValueError):
                    hdmi_server._read_stream_status(0)

        mock_monotonic.return_value = 100.0
        hdmi_server.AttachVideoTester(attach, self.context)
        status.set_assert_state.reset_mock()

        # Lanes unlocked or unreported (no valid source signal): never pulse.
        status.channel_lock = []
        read_status_at(110.0)
        status.channel_lock = [False, False, False, False]
        read_status_at(111.0)
        status.set_assert_state.assert_not_called()

        # Lanes locked but < 5s since assert: no pulse yet.
        status.channel_lock = [True, True, True, False]
        mock_monotonic.return_value = 200.0
        hdmi_server.AttachVideoTester(attach, self.context)
        status.set_assert_state.reset_mock()
        read_status_at(203.0)
        status.set_assert_state.assert_not_called()

        # Lanes locked and >= 5s since assert: pulse HPD exactly once.
        read_status_at(206.0)
        self.assertEqual(
            status.set_assert_state.call_args_list,
            [mock.call(False), mock.call(True)],
        )
        mock_sleep.assert_called_with(hdmi_server._RX_RELATCH_HPD_LOW_SEC)
        status.set_assert_state.reset_mock()
        read_status_at(220.0)
        read_status_at(226.0)
        status.set_assert_state.assert_not_called()

        # A failing de-assert still re-asserts HPD and raises only ValueError.
        mock_monotonic.return_value = 230.0
        hdmi_server.AttachVideoTester(attach, self.context)
        status.set_assert_state.reset_mock()
        status.set_assert_state.side_effect = [RuntimeError("usb"), None]
        read_status_at(236.0)
        self.assertEqual(
            status.set_assert_state.call_args_list,
            [mock.call(False), mock.call(True)],
        )

    @mock.patch("ucd.ucd422.time.sleep")
    @mock.patch("ucd.ucd422.time.monotonic")
    def test_ucd422_rearms_rx_relatch_after_latched_read(
        self, mock_monotonic: mock.MagicMock, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies latched timing re-arms recovery on resume (b/597615517)."""
        del mock_sleep
        hdmi_server = ucd422.Ucd422Server()
        hdmi_server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        status = mock.MagicMock()
        status.hpd_status = True
        status.channel_lock = [True, True, True, False]
        hdmi_server._port_rx = mock.MagicMock()
        hdmi_server._port_rx.link.status = status
        port_io = mock.MagicMock()
        unlatched = (13, [0] * 13, 3)
        port_io.get.return_value = unlatched
        attach = video_pb2.AttachVideoTesterRequest(id=FAKE_SERIAL, attach=True)

        def read_status_at(now: float) -> None:
            mock_monotonic.return_value = now
            with mock.patch.object(
                hdmi_server, "_get_rx_port_io", return_value=port_io
            ):
                with self.assertRaises(ValueError):
                    hdmi_server._read_stream_status(0)

        def read_latched_at(now: float) -> None:
            port_io.get.return_value = (13, [2200, 1125, 1920, 1080], 3)
            mock_monotonic.return_value = now
            hdmi_server._prepare_crc_stream(0, port_io)  # Passive CRC path.
            port_io.get.return_value = unlatched

        def assert_pulsed(pulsed: bool) -> None:
            expected = [mock.call(False), mock.call(True)] if pulsed else []
            self.assertEqual(status.set_assert_state.call_args_list, expected)
            status.set_assert_state.reset_mock()

        mock_monotonic.return_value = 100.0
        hdmi_server.AttachVideoTester(attach, self.context)
        status.set_assert_state.reset_mock()

        # A latched read drops the assert time: the 5s window starts at the
        # first stuck read (110.0), not at the assert (100.0).
        read_latched_at(102.0)
        read_status_at(110.0)
        assert_pulsed(False)
        read_status_at(115.5)
        assert_pulsed(True)
        # Disarmed: no more pulses however long it stays stuck.
        read_status_at(120.0)
        read_status_at(126.0)
        assert_pulsed(False)

        # A latched read re-arms (resume without HPD assert). Unlocked lanes
        # (e.g. suspended) end the episode, so the window restarts at 166.0.
        read_latched_at(150.0)
        read_status_at(160.0)
        status.channel_lock = [False] * 4
        read_status_at(162.0)
        status.channel_lock = [True, True, True, False]
        read_status_at(166.0)
        read_status_at(170.0)
        assert_pulsed(False)
        read_status_at(171.5)
        assert_pulsed(True)
        read_status_at(220.0)
        read_status_at(226.0)
        assert_pulsed(False)

        # SetLink without a mode write does not cycle HPD: stays disarmed.
        mock_monotonic.return_value = 230.0
        hdmi_server.SetLinkVideoTester(
            video_pb2.SetLinkVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        read_status_at(231.0)
        read_status_at(240.0)
        assert_pulsed(False)

        def set_hdmi_mode_at(now: float) -> None:
            mock_monotonic.return_value = now
            hdmi_server.SetLinkVideoTester(
                video_pb2.SetLinkVideoTesterRequest(
                    id=FAKE_SERIAL,
                    video_spec=video_pb2.VIDEO_SPECIFICATION_HDMI_2_0,
                ),
                self.context,
            )

        # A mode write cycles HPD in FW asynchronously, so it re-arms while
        # disarmed; the window starts at the next stuck read (242.0).
        set_hdmi_mode_at(241.0)
        read_status_at(242.0)
        read_status_at(246.0)
        assert_pulsed(False)
        read_status_at(247.5)
        assert_pulsed(True)

        # It also drops a running window (251.0), which restarts at 258.0.
        read_latched_at(250.0)
        read_status_at(251.0)
        read_status_at(255.0)
        set_hdmi_mode_at(255.5)
        read_status_at(258.0)
        read_status_at(262.0)
        assert_pulsed(False)
        read_status_at(263.5)
        assert_pulsed(True)

        # No reads for > 2x the window (suspend with lanes still locked on
        # both sides): the window restarts instead of pulsing on resume.
        read_latched_at(300.0)
        read_status_at(301.0)
        read_status_at(315.0)
        # Each stuck read extends the watch, so 326.0 is not another gap.
        read_status_at(319.0)
        assert_pulsed(False)
        read_status_at(326.0)
        assert_pulsed(True)

        # Too few locked lanes or HPD low (seen by any RPC): no source
        # signal, so the running window ends and restarts once it is back.
        read_latched_at(400.0)
        read_status_at(401.0)
        status.channel_lock = [True, True]
        read_status_at(403.0)
        status.channel_lock = [True, True, True, False]
        read_status_at(407.0)
        read_status_at(409.0)
        assert_pulsed(False)
        status.hpd_status = False
        mock_monotonic.return_value = 411.0
        resp = hdmi_server.GetStreamInfoVideoTester(
            video_pb2.GetStreamInfoVideoTesterRequest(id=FAKE_SERIAL),
            self.context,
        )
        self.assertFalse(resp.streams)
        status.hpd_status = True
        read_status_at(415.0)
        # HPD dropping during a status read also ends the window.
        status.hpd_status = False
        read_status_at(417.0)
        status.hpd_status = True
        read_status_at(421.0)
        read_status_at(425.0)
        assert_pulsed(False)
        read_status_at(426.5)
        assert_pulsed(True)

        # Detach disarms even after a latched read.
        read_latched_at(500.0)
        mock_monotonic.return_value = 501.0
        hdmi_server.AttachVideoTester(
            video_pb2.AttachVideoTesterRequest(id=FAKE_SERIAL, attach=False),
            self.context,
        )
        status.set_assert_state.reset_mock()
        read_status_at(502.0)
        read_status_at(510.0)
        assert_pulsed(False)

        # An HPD pulse re-arms and starts the window at its assert (520.0).
        mock_monotonic.return_value = 520.0
        hdmi_server.HpdPulseVideoTester(
            video_pb2.HpdPulseVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        status.set_assert_state.reset_mock()
        read_status_at(523.0)
        assert_pulsed(False)
        read_status_at(526.0)
        assert_pulsed(True)

        # Selecting a role disarms even after a latched read.
        read_latched_at(530.0)
        hdmi_server._role = mock.MagicMock(hdrx=hdmi_server._port_rx)
        with mock.patch.object(hdmi_server, "_select_role"):
            hdmi_server._role_set_quirks(None)
        read_status_at(531.0)
        read_status_at(537.0)
        assert_pulsed(False)

    @mock.patch("ucd.ucd422.time.sleep")
    @mock.patch("ucd.ucd422.time.monotonic")
    def test_ucd422_relatches_hdmi21_tmds_fallback(
        self, mock_monotonic: mock.MagicMock, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies HDMI_2_1 raw TMDS lane-lock fallback (b/597755186)."""
        del mock_sleep
        hdmi_server = ucd422.Ucd422Server()
        hdmi_server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        status = mock.MagicMock()
        status.hpd_status = True
        status.hdmi_mode = UniTAP.HdmiModeRx.HDMI_2_1
        status.channel_lock = [False, False, False, False]
        hdmi_server._port_rx = mock.MagicMock()
        hdmi_server._port_rx.link.status = status
        attach = video_pb2.AttachVideoTesterRequest(id=FAKE_SERIAL, attach=True)

        link_reply = (4, 0xDF400F7)

        def fake_get(reg, *_args):
            if reg == hdmi_server._TSI_HDRX_VIDEO_MODE_R:
                return (13, [0] * 13, 3)
            if reg == 0x810:
                return link_reply
            raise AssertionError(f"Unexpected register read: {reg:#x}")

        port_io = mock.MagicMock()
        port_io.get.side_effect = fake_get

        def read_status_at(now: float) -> None:
            mock_monotonic.return_value = now
            with mock.patch.object(
                hdmi_server, "_get_rx_port_io", return_value=port_io
            ):
                with self.assertRaises(ValueError):
                    hdmi_server._read_stream_status(0)

        mock_monotonic.return_value = 100.0
        hdmi_server.AttachVideoTester(attach, self.context)
        status.set_assert_state.reset_mock()

        # Unlocked or bad 0x810 replies: never pulse, end a running episode
        # window (an exception would leave it set), and log the raw reply.
        for bad_reply, expected_raw in (
            ((4, 0xDF40087), "0xdf40087"),
            ((4, 0x0), "0x0"),
            ((4, 0x30), "0x30"),  # Only lanes 0-1 locked.
            ((-1, 0x70), "(-1, 112)"),
            ((4,), "(4,)"),
            ((4, None), "(4, None)"),
            ((4, True), "(4, True)"),
        ):
            link_reply = bad_reply
            # 6 s into the window: a false "locked" would pulse HPD now.
            hdmi_server._rx_relatch_since = 104.0
            hdmi_server._rx_relatch_seen = 109.0
            with self.assertLogs(level="WARNING") as cm:
                read_status_at(110.0)
            status.set_assert_state.assert_not_called()
            self.assertIsNone(hdmi_server._rx_relatch_since)
            self.assertTrue(
                any(
                    f"link_status={expected_raw} tmds_locked=False" in msg
                    for msg in cm.output
                ),
                cm.output,
            )

        # HDMI_1_4 with channel_lock unlocked: must not query 0x810 or pulse.
        status.hdmi_mode = UniTAP.HdmiModeRx.HDMI_1_4
        link_reply = (4, 0xDF400F7)
        port_io.get.reset_mock()
        with self.assertLogs(level="WARNING") as cm:
            read_status_at(112.0)
        status.set_assert_state.assert_not_called()
        for call_args in port_io.get.call_args_list:
            self.assertNotEqual(call_args.args[0], 0x810)
        self.assertFalse(any("link_status=" in msg for msg in cm.output))

        # HDMI_2_1 with FRL channel_lock already True: must not query 0x810.
        status.hdmi_mode = UniTAP.HdmiModeRx.HDMI_2_1
        status.channel_lock = [True, True, True, True]
        port_io.get.reset_mock()
        with self.assertLogs(level="WARNING") as cm:
            read_status_at(113.0)
        status.set_assert_state.assert_not_called()
        for call_args in port_io.get.call_args_list:
            self.assertNotEqual(call_args.args[0], 0x810)
        self.assertFalse(any("link_status=" in msg for msg in cm.output))

        # HDMI_2_1 with HPD low: must not query 0x810 or pulse.
        status.hpd_status = False
        status.channel_lock = [False, False, False, False]
        port_io.get.reset_mock()
        with self.assertLogs(level="WARNING") as cm:
            read_status_at(114.0)
        status.set_assert_state.assert_not_called()
        for call_args in port_io.get.call_args_list:
            self.assertNotEqual(call_args.args[0], 0x810)
        self.assertIsNone(hdmi_server._rx_relatch_since)
        self.assertFalse(any("link_status=" in msg for msg in cm.output))

        # HDMI_2_1 with 0x810 TMDS lanes 0-2 locked (0xDF400F7): first locked
        # stuck read starts the 5s window, second at +5s pulses HPD once.
        status.hpd_status = True
        with self.assertLogs(level="WARNING") as cm:
            read_status_at(115.0)
        status.set_assert_state.assert_not_called()
        self.assertEqual(hdmi_server._rx_relatch_since, 115.0)
        self.assertTrue(
            any(
                "link_status=0xdf400f7 tmds_locked=True" in msg
                for msg in cm.output
            ),
            cm.output,
        )
        read_status_at(120.0)
        self.assertEqual(
            status.set_assert_state.call_args_list,
            [mock.call(False), mock.call(True)],
        )
        status.set_assert_state.reset_mock()
        read_status_at(126.0)
        status.set_assert_state.assert_not_called()

    @mock.patch("ucd.ucd422.time.sleep")
    def test_ucd422_unlatched_video_mode_fast_fails_without_live_capture(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies 0x0 timing skips StatusRx.stream() and retries once."""
        hdmi_server = ucd422.Ucd422Server()
        hdmi_server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        hdmi_server._port_rx = mock.MagicMock()
        hdmi_server._port_rx.link.status.hpd_status = True
        port_io = mock.MagicMock()
        stream = hdmi_server._port_rx.link.status.stream.return_value

        # Case 1: Persistent 0x0 timing raises ValueError without live capture.
        port_io.get.return_value = (13, [0] * 13, 3)
        with mock.patch.object(
            hdmi_server, "_get_rx_port_io", return_value=port_io
        ):
            with self.assertRaisesRegex(ValueError, "Video is not available"):
                hdmi_server._read_stream_status(0)
            info_resp = hdmi_server.GetStreamInfoVideoTester(
                video_pb2.GetStreamInfoVideoTesterRequest(id=FAKE_SERIAL),
                self.context,
            )

        hdmi_server._port_rx.link.status.stream.assert_not_called()
        port_io.set.assert_not_called()
        mock_sleep.assert_called_with(hdmi_server._HDMI_TIMING_RELATCH_WAIT_SEC)
        self.assertEqual(len(info_resp.streams), 1)
        self.assertEqual(info_resp.streams[0].hactive, 0)

        # Case 2: Latches on second poll after 0.25s wait -> reads & stops cap.
        mock_sleep.reset_mock()
        port_io.get.side_effect = [
            (13, [0] * 13, 3),
            (13, [2200, 1125, 1920, 1080] + [0] * 9, 3),
        ]
        with mock.patch.object(
            hdmi_server, "_get_rx_port_io", return_value=port_io
        ):
            self.assertIs(hdmi_server._read_stream_status(0), stream)
        mock_sleep.assert_called_once_with(
            hdmi_server._HDMI_TIMING_RELATCH_WAIT_SEC
        )
        hdmi_server._port_rx.link.status.stream.assert_called_once_with(0)
        port_io.set.assert_called_once_with(
            hdmi_server._TSI_W_CAP_COMMAND, hdmi_server._TSI_CAP_CMD_STOP
        )

    def test_ucd422_read_stream_status_retries_transient_zero_timing(
        self,
    ) -> None:
        """Verifies 0x0 StatusRx.stream() retries only if re-latched."""
        hdmi_server = ucd422.Ucd422Server()
        hdmi_server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        hdmi_server._port_rx = mock.MagicMock()
        port_io = mock.MagicMock()
        latched = (13, [4400, 2250, 3840, 2160] + [0] * 9, 3)
        unlatched = (13, [0] * 13, 3)

        zero_stream = mock.MagicMock()
        zero_stream.video_mode.timing.hactive = 0
        zero_stream.video_mode.timing.vactive = 0
        zero_stream.crc = [673, 23043, 47350]
        good_stream = mock.MagicMock()
        good_stream.video_mode.timing.hactive = 3840
        good_stream.video_mode.timing.vactive = 2160

        # Case 1: 0x0 returned during stream(), but RX already re-latched ->
        # retries once and returns valid stream, stopping capture each time.
        port_io.get.side_effect = [latched, latched]
        hdmi_server._port_rx.link.status.stream.side_effect = [
            zero_stream,
            good_stream,
        ]
        with mock.patch.object(
            hdmi_server, "_get_rx_port_io", return_value=port_io
        ):
            self.assertIs(hdmi_server._read_stream_status(0), good_stream)
        self.assertEqual(hdmi_server._port_rx.link.status.stream.call_count, 2)
        self.assertEqual(port_io.set.call_count, 2)

        # Case 2: 0x0 returned and RX is genuinely unlatched -> no retry.
        port_io.reset_mock()
        hdmi_server._port_rx.link.status.stream.reset_mock()
        port_io.get.side_effect = [latched, unlatched]
        hdmi_server._port_rx.link.status.stream.side_effect = [zero_stream]
        with mock.patch.object(
            hdmi_server, "_get_rx_port_io", return_value=port_io
        ):
            self.assertIs(hdmi_server._read_stream_status(0), zero_stream)
        hdmi_server._port_rx.link.status.stream.assert_called_once_with(0)
        port_io.set.assert_called_once_with(
            hdmi_server._TSI_W_CAP_COMMAND, hdmi_server._TSI_CAP_CMD_STOP
        )

        # Case 3: Repeated 0x0 glitches stop after the retry budget.
        port_io.reset_mock()
        hdmi_server._port_rx.link.status.stream.reset_mock()
        max_calls = hdmi_server._HDMI_STREAM_ZERO_TIMING_RETRIES + 1
        port_io.get.side_effect = [latched] * max_calls
        hdmi_server._port_rx.link.status.stream.side_effect = [
            zero_stream
        ] * max_calls
        with mock.patch.object(
            hdmi_server, "_get_rx_port_io", return_value=port_io
        ):
            self.assertIs(hdmi_server._read_stream_status(0), zero_stream)
        self.assertEqual(
            hdmi_server._port_rx.link.status.stream.call_count, max_calls
        )
        self.assertEqual(port_io.set.call_count, max_calls)

    def test_run_compliance_test_unknown_group_raises_clean_error(
        self,
    ) -> None:
        """Verifies RunComplianceTest reports unknown test.group_id cleanly."""
        self._open_and_set_role()
        fake_req = mock.MagicMock()
        fake_req.id = FAKE_SERIAL
        fake_test = mock.MagicMock()
        fake_test.group_id = 999999
        fake_req.tests = [fake_test]

        with self.assertRaises(RuntimeError) as ctx:
            self.server.RunComplianceTest(fake_req, self.context)

        self.assertIn("Test group is unknown 999999", str(ctx.exception))

    @mock.patch("ucd.server.time.sleep")
    def test_poll_open_device_exhausts_polls_and_raises(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies _poll_open_device raises after exhausting all polls."""
        booting_dev = mock.MagicMock()
        booting_dev._TSIDevice__role_list = []
        self.mock_tsilib.open.side_effect = [
            RuntimeError("USB not ready"),
            booting_dev,
        ] * 5

        with self.assertRaises(RuntimeError) as ctx:
            self.server._poll_open_device(FAKE_SERIAL)

        self.assertIn(
            f"UCD {FAKE_SERIAL} not ready after 10 attempts",
            str(ctx.exception),
        )
        self.assertEqual(self.mock_tsilib.open.call_count, 10)
        self.assertEqual(mock_sleep.call_count, 9)
        self.assertIsNone(self.server._dev)

    @mock.patch("ucd.server.time.sleep")
    def test_hard_reset_and_reopen_continues_when_reset_device_io_raises(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies _hard_reset_and_reopen continues if NIOS reset raises."""
        del mock_sleep
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.mock_io.reset.side_effect = RuntimeError("NIOS reset timeout")
        self.mock_dev._TSIDevice__role_list = [
            UniTAP.dev.UCD500.USBCSourceUSBCSink
        ]

        with mock.patch.object(
            self.server, "_force_usb_reenumeration", return_value=True
        ) as mock_bounce:
            self.server._hard_reset_and_reopen(FAKE_SERIAL)

        self.mock_io.reset.assert_called_once()
        mock_bounce.assert_called_once_with(FAKE_SERIAL)
        self.assertIs(self.server._dev, self.mock_dev)

    @mock.patch("ucd.server.time.sleep")
    def test_force_usb_reenumeration_success_and_error_branches(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies _force_usb_reenumeration ioctl, OSError, and miss."""
        del mock_sleep
        with mock.patch("ucd.server.glob.glob", return_value=[]):
            self.assertFalse(self.server._force_usb_reenumeration(FAKE_SERIAL))

        file_map = {
            "/sys/bus/usb/devices/3-1/serial": f"{FAKE_SERIAL}\n",
            "/sys/bus/usb/devices/3-1/busnum": "3\n",
            "/sys/bus/usb/devices/3-1/devnum": "14\n",
        }

        def fake_open(path, *args, **kwargs):
            del args, kwargs
            if path in file_map:
                return mock.mock_open(read_data=file_map[path])()
            raise FileNotFoundError(path)

        with (
            mock.patch(
                "ucd.server.glob.glob",
                return_value=["/sys/bus/usb/devices/3-1/serial"],
            ),
            mock.patch("builtins.open", side_effect=fake_open),
            mock.patch("ucd.server.os.open", return_value=42) as mock_os_open,
            mock.patch("ucd.server.os.close") as mock_os_close,
            mock.patch(
                "ucd.server.fcntl.ioctl",
                side_effect=OSError("Permission denied"),
            ),
        ):
            self.assertFalse(self.server._force_usb_reenumeration(FAKE_SERIAL))
            mock_os_open.assert_called_once_with(
                "/dev/bus/usb/003/014", os.O_WRONLY
            )
            mock_os_close.assert_called_once_with(42)

        with (
            mock.patch(
                "ucd.server.glob.glob",
                return_value=["/sys/bus/usb/devices/3-1/serial"],
            ),
            mock.patch("builtins.open", side_effect=fake_open),
            mock.patch("ucd.server.os.open", return_value=42),
            mock.patch("ucd.server.os.close") as mock_os_close,
            mock.patch("ucd.server.fcntl.ioctl") as mock_ioctl,
        ):
            self.assertTrue(self.server._force_usb_reenumeration(FAKE_SERIAL))
            mock_ioctl.assert_called_once_with(42, 21780, 0)
            mock_os_close.assert_called_once_with(42)

    @mock.patch("ucd.server.time.sleep")
    def test_power_cycle_role_fallback_when_last_requested_role_is_none(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies PowerCycle falls back to self._role.__class__."""
        del mock_sleep
        self._open_and_set_role()
        self.server._role = weakref.proxy(self.mock_role)
        self.server._last_requested_role = None
        self.mock_dev._TSIDevice__role_list = [
            UniTAP.dev.UCD500.USBCSourceUSBCSink
        ]
        self.mock_dev.select_role.reset_mock()

        with (
            mock.patch("ucd.ucd500.UniTAP.OpfHandlerInternal"),
            mock.patch.object(
                self.server, "_force_usb_reenumeration", return_value=True
            ),
        ):
            self.server.PowerCycle(
                video_pb2.PowerCycleRequest(id=FAKE_SERIAL), self.context
            )

        self.mock_dev.select_role.assert_called_once_with(
            self.mock_role.__class__
        )

    def test_get_rx_port_io_resolution_order(self) -> None:
        """Verifies _get_rx_port_io checks None, _TSIPort__io, and _Port__io."""
        self.server._port_rx = None
        self.assertIsNone(self.server._get_rx_port_io())

        class DummyPort:
            """Dummy port object for testing IO resolution."""

        port = DummyPort()
        port_io = object()
        tsi_port_io = object()
        setattr(port, "_Port__io", port_io)
        self.server._port_rx = port
        self.assertIs(self.server._get_rx_port_io(), port_io)

        setattr(port, "_TSIPort__io", tsi_port_io)
        self.assertIs(self.server._get_rx_port_io(), tsi_port_io)

    @mock.patch("ucd.server.time.sleep")
    def test_screenshot_unlatched_timing_and_empty_buffer_or_zero_bmp_branches(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies stream bounds, unlatched timing wait, and empty checks."""
        self._open_and_set_role()
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        link_caps = self.mock_port_rx.link.capabilities.link_caps_status
        link_caps.return_value.mst = False

        with self.assertRaises(ValueError):
            self.server.ScreenshotVideoTester(
                video_pb2.ScreenshotVideoTesterRequest(
                    id=FAKE_SERIAL, id_stream=99
                ),
                self.context,
            )
        self.context.set_code.assert_called_with(
            grpc.StatusCode.INVALID_ARGUMENT
        )

        # Unlatched timing (0x0) on check 1 latches on check 2 after 0.5s wait,
        # then empty buffer raises.
        unlatched_stream = mock.MagicMock()
        unlatched_stream.video_mode.timing.hactive = 0
        unlatched_stream.video_mode.timing.vactive = 0
        unlatched_stream.video_mode.color_info.bpp = 0

        latched_stream = mock.MagicMock()
        latched_stream.video_mode.timing.hactive = 1920
        latched_stream.video_mode.timing.vactive = 1080
        latched_stream.video_mode.color_info.bpp = 24

        self.mock_port_rx.link.status.stream.side_effect = [
            unlatched_stream,
            latched_stream,
            latched_stream,
        ]
        self.mock_port_rx.video_capturer.capture_result.buffer = []

        with self.assertRaises(RuntimeError) as ctx:
            self.server.ScreenshotVideoTester(
                video_pb2.ScreenshotVideoTesterRequest(
                    id=FAKE_SERIAL, id_stream=0
                ),
                self.context,
            )
        self.assertIn("empty frame buffer", str(ctx.exception))
        mock_sleep.assert_any_call(0.5)

        # 0-byte BMP file raises RuntimeError.
        self.mock_port_rx.link.status.stream.side_effect = None
        self.mock_port_rx.link.status.stream.return_value = latched_stream
        self.mock_port_rx.video_capturer.capture_result.buffer = [object()]
        self.mock_save_frame.side_effect = lambda frame, path, file_type: None
        with self.assertRaises(RuntimeError) as ctx2:
            self.server.ScreenshotVideoTester(
                video_pb2.ScreenshotVideoTesterRequest(
                    id=FAKE_SERIAL, id_stream=0
                ),
                self.context,
            )
        self.assertIn("0 bytes", str(ctx2.exception))

    def test_ucd500_set_and_get_link_video_tester_all_branches(self) -> None:
        """Verifies Ucd500Server SetLinkVideoTester and GetLinkVideoTester."""
        self._open_and_set_role()

        class FakeCaps:
            """Fake link capabilities object."""

            def __init__(self) -> None:
                self.dp_128_132_bitrates: list[float] = []
                self.bit_rate: float | None = 8.1
                self.mst = False
                self.mst_sink_count = 1
                self.max_lane = 4
                self.ss_sbm = False
                self.fec = False
                self.tps4 = False
                self.tps3 = False
                self.dsc = False

        caps = FakeCaps()
        link_caps = self.mock_port_rx.link.capabilities
        link_caps.link_caps_status.return_value = caps
        self.mock_port_rx.link.scrambler_seed = 0

        # 1. DP 2.1 with empty dp_128_bitrates defaults to [10.0, 13.5, 20.0]
        req_dp21_default = video_pb2.SetLinkVideoTesterRequest(
            id=FAKE_SERIAL,
            video_spec=video_pb2.VIDEO_SPECIFICATION_DP_2_1,
            mst=True,
            mst_sink_count=2,
            max_lane=4,
            scrambler_seed=1,
            ss_sbm=True,
            fec=True,
            tps4=True,
            tps3=True,
            dsc=True,
        )
        self.server.SetLinkVideoTester(req_dp21_default, self.context)
        self.assertEqual(caps.dp_128_132_bitrates, [10.0, 13.5, 20.0])
        got_dp21 = self.server.GetLinkVideoTester(
            video_pb2.GetLinkVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.assertEqual(
            got_dp21.video_spec, video_pb2.VIDEO_SPECIFICATION_DP_2_1
        )
        self.assertEqual(
            list(got_dp21.dp_128_bitrates),
            [
                video_pb2.DP_128_BITRATE_10_0,
                video_pb2.DP_128_BITRATE_13_5,
                video_pb2.DP_128_BITRATE_20_0,
            ],
        )

        # 2. DP 1.4 with explicit dp_810_bitrates clears dp_128_132_bitrates
        for proto_rate, expected_rate in (
            (video_pb2.DP_810_BITRATE_8_1, 8.1),
            (video_pb2.DP_810_BITRATE_6_75, 6.75),
            (video_pb2.DP_810_BITRATE_5_4, 5.4),
            (video_pb2.DP_810_BITRATE_2_7, 2.7),
            (video_pb2.DP_810_BITRATE_1_62, 1.62),
        ):
            req_810 = video_pb2.SetLinkVideoTesterRequest(
                id=FAKE_SERIAL,
                video_spec=video_pb2.VIDEO_SPECIFICATION_DP_1_4,
                dp_810_bitrates=[proto_rate],
            )
            self.server.SetLinkVideoTester(req_810, self.context)
            self.assertEqual(caps.dp_128_132_bitrates, [])
            self.assertEqual(caps.bit_rate, expected_rate)
            got_810 = self.server.GetLinkVideoTester(
                video_pb2.GetLinkVideoTesterRequest(id=FAKE_SERIAL),
                self.context,
            )
            self.assertEqual(list(got_810.dp_810_bitrates), [proto_rate])

        # 3. Fallback bit_rate when dp_810_bitrates is empty & bit_rate is None
        req_dp14_default = video_pb2.SetLinkVideoTesterRequest(
            id=FAKE_SERIAL,
            video_spec=video_pb2.VIDEO_SPECIFICATION_DP_1_4,
        )
        self.server.SetLinkVideoTester(req_dp14_default, self.context)
        self.assertEqual(caps.bit_rate, 8.1)

        caps.bit_rate = None
        got_none_rate = self.server.GetLinkVideoTester(
            video_pb2.GetLinkVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.assertEqual(
            got_none_rate.video_spec, video_pb2.VIDEO_SPECIFICATION_DP_1_4
        )

    @mock.patch("ucd.ucd500.time.sleep")
    def test_ucd500_attach_hpd_stream_count_and_stop_event_short_circuit(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies Attach, HpdPulse, stream count, and StopEventCapture."""
        del mock_sleep
        self._open_and_set_role()

        # 1. AttachVideoTester on USBCSourceUSBCSink
        self.server.AttachVideoTester(
            video_pb2.AttachVideoTesterRequest(id=FAKE_SERIAL, attach=True),
            self.context,
        )
        self.mock_role.pdcrx.controls.attach.assert_called_once_with(True)
        self.mock_port_rx.link.set_assert_state.assert_called_once_with(True)

        # 2. AttachVideoTester on DP-Sink role (non-USBCSourceUSBCSink)
        self.mock_port_rx.link.set_assert_state.reset_mock()
        self.server._role = mock.MagicMock(
            spec=UniTAP.dev.UCD500.DPSourceUSBCSink
        )
        self.server.AttachVideoTester(
            video_pb2.AttachVideoTesterRequest(id=FAKE_SERIAL, attach=False),
            self.context,
        )
        self.mock_port_rx.link.set_assert_state.assert_called_once_with(False)

        # 3. AttachVideoTester on unsupported role without link.set_assert_state
        self.server._port_rx = object()
        with self.assertRaises(RuntimeError) as ctx:
            self.server.AttachVideoTester(
                video_pb2.AttachVideoTesterRequest(id=FAKE_SERIAL, attach=True),
                self.context,
            )
        self.assertIn("not implemented", str(ctx.exception))
        self.server._port_rx = self.mock_port_rx
        self.server._role = self.mock_role

        # 4. HpdPulseVideoTester >= 100ms vs < 100ms
        self.mock_port_rx.link.set_assert_state.reset_mock()
        self.server.HpdPulseVideoTester(
            video_pb2.HpdPulseVideoTesterRequest(
                id=FAKE_SERIAL, pulse_duration_ms=200
            ),
            self.context,
        )
        self.assertEqual(
            self.mock_port_rx.link.set_assert_state.call_args_list,
            [mock.call(False), mock.call(True)],
        )
        self.server.HpdPulseVideoTester(
            video_pb2.HpdPulseVideoTesterRequest(
                id=FAKE_SERIAL, pulse_duration_ms=50
            ),
            self.context,
        )
        self.mock_port_rx.link.hpd_pulse.assert_called_once()

        # 5. _get_number_of_video_streams when "No connection" vs MST
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "No connection"
        self.assertEqual(self.server._get_number_of_video_streams(), 0)
        dp_status.dut_connection = "Connected"
        caps = self.mock_port_rx.link.capabilities.link_caps_status.return_value
        caps.mst = True
        caps.mst_sink_count = 3
        self.assertEqual(self.server._get_number_of_video_streams(), 3)

        # 6. StopEventCapture(generate_reports=False) short-circuits
        self.mock_io.get_prepared_fw_info.reset_mock()
        resp = self.server.StopEventCapture(
            video_pb2.StopEventCaptureRequest(
                id=FAKE_SERIAL, generate_reports=False
            ),
            self.context,
        )
        self.assertEqual(resp.dptx_capture_html, b"")
        self.assertEqual(resp.dprx_capture_html, b"")
        self.mock_io.get_prepared_fw_info.assert_not_called()

    def test_ucd422_event_capture_and_run_compliance_html_cleanup(
        self,
    ) -> None:
        """Verifies Ucd422Server event capture guards & compliance cleanup."""
        hdmi_server = ucd422.Ucd422Server()
        with self.assertRaises(RuntimeError):
            hdmi_server.StartEventCapture(
                video_pb2.StartEventCaptureRequest(id=FAKE_SERIAL),
                self.context,
            )
        hdmi_server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        # Role not selected yet -> _port_rx is None -> raises RuntimeError.
        with self.assertRaises(RuntimeError):
            hdmi_server.StartEventCapture(
                video_pb2.StartEventCaptureRequest(id=FAKE_SERIAL), self.context
            )
        hdmi_server._port_rx = mock.MagicMock()
        hdmi_ec = hdmi_server._port_rx.event_capturer
        hdmi_ec.pop_all_elements_as_result_object.return_value = (
            types.SimpleNamespace(buffer=[])
        )
        start_resp = hdmi_server.StartEventCapture(
            video_pb2.StartEventCaptureRequest(id=FAKE_SERIAL), self.context
        )
        stop_resp = hdmi_server.StopEventCapture(
            video_pb2.StopEventCaptureRequest(id=FAKE_SERIAL), self.context
        )
        self.assertIsInstance(start_resp, video_pb2.StartEventCaptureResponse)
        self.assertIsInstance(stop_resp, video_pb2.StopEventCaptureResponse)
        hdmi_server._port_rx = None
        hdmi_server._event_capture_active = True
        with self.assertRaises(RuntimeError):
            hdmi_server.StopEventCapture(
                video_pb2.StopEventCaptureRequest(id=FAKE_SERIAL), self.context
            )
        self.assertFalse(hdmi_server._event_capture_active)

        # Verify RunComplianceTest cleans up both tmp_base and tmp_base.html
        self._open_and_set_role()
        self.mock_role.dut_tests = mock.MagicMock()
        created_bases: list[str] = []

        def fake_make_report(tmp_base, tested_by):
            del tested_by
            created_bases.append(tmp_base)
            with open(f"{tmp_base}.html", "wb") as f:
                f.write(b"<html>cts</html>")

        self.mock_role.dut_tests.make_report.side_effect = fake_make_report
        all_results = self.mock_role.dut_tests.get_all_tests_results
        all_results.return_value.all_test_results.return_value = []
        fake_req = mock.MagicMock()
        fake_req.id = FAKE_SERIAL
        fake_req.tests = []
        comp_resp = self.server.RunComplianceTest(fake_req, self.context)
        self.assertEqual(comp_resp.results_html, b"<html>cts</html>")
        self.assertEqual(len(created_bases), 1)
        self.assertFalse(os.path.exists(created_bases[0]))
        self.assertFalse(os.path.exists(f"{created_bases[0]}.html"))

    def test_rpc_negative_and_guard_branches(self) -> None:
        """Verifies PP-16 negative RPC and serial guard branches."""
        # 1. _check_serial_active when self._serial is None
        with self.assertRaises(RuntimeError) as ctx1:
            self.server._check_serial_active(FAKE_SERIAL)
        self.assertIn(f"Tester {FAKE_SERIAL} is not open", str(ctx1.exception))

        # 2. GetVideoTesters malformed serial string
        self.mock_tsilib.get_list_of_available_devices.return_value = [
            "0: UCD-500 malformed_no_brackets"
        ]
        with self.assertRaises(RuntimeError) as ctx2:
            self.server.GetVideoTesters(None, self.context)
        self.assertIn("Serial parsing is malformed!", str(ctx2.exception))
        self.context.set_code.assert_called_with(grpc.StatusCode.INTERNAL)

        # 3. OpenVideoTester when _open_device raises across all recovery polls
        self.mock_tsilib.open.side_effect = RuntimeError("USB open failed")
        with (
            mock.patch("ucd.server.time.sleep"),
            mock.patch.object(
                self.server, "_force_usb_reenumeration", return_value=False
            ),
            self.assertRaises(RuntimeError) as ctx3,
        ):
            self.server.OpenVideoTester(
                video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
            )
        self.assertIn("Failed to open device:", str(ctx3.exception))
        self.context.set_code.assert_called_with(grpc.StatusCode.INTERNAL)
        self.mock_tsilib.open.side_effect = None
        self.mock_tsilib.open.return_value = self.mock_dev

        # 4. Open device, then test _check_serial_active mismatch & unknown role
        self.server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        with self.assertRaises(RuntimeError) as ctx4:
            self.server._check_serial_active("WRONG_SERIAL")
        self.assertIn("Serials dont match", str(ctx4.exception))

        with self.assertRaises(RuntimeError) as ctx5:
            self.server.SetRoleVideoTester(
                video_pb2.SetRoleRequest(id=FAKE_SERIAL, role=99999),
                self.context,
            )
        self.assertIn("Role is unknown 99999", str(ctx5.exception))

        # 5. CloseVideoTester with mismatched serial while open raises
        with self.assertRaises(RuntimeError) as ctx_mismatch:
            self.server.CloseVideoTester(
                video_pb2.CloseVideoTesterRequest(id="WRONG_SERIAL"),
                self.context,
            )
        self.assertIn(
            f"Serial 'WRONG_SERIAL' is not the active device '{FAKE_SERIAL}'",
            str(ctx_mismatch.exception),
        )

        # 6. CloseVideoTester when self._dev is None succeeds idempotently
        self.server._dev = None
        close_reply = self.server.CloseVideoTester(
            video_pb2.CloseVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.assertTrue(close_reply.success)
        self.assertIsNone(self.server._serial)
        self.assertIsNone(self.server._last_requested_role)

    @mock.patch("ucd.server.time.sleep")
    def test_get_video_testers_read_only_and_targeted_usb_bounce_safety(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies GetVideoTesters is read-only and USB bounce is safe."""
        del mock_sleep
        # Case 1: When a handle is open and libTSI hides it from scan_devices,
        # GetVideoTesters stays read-only (does not close _dev or bounce USB)
        # and still includes the open self._serial in the response.
        self._open_and_set_role()
        self.mock_tsilib.close.reset_mock()
        self.mock_tsilib.get_list_of_available_devices.return_value = []
        with mock.patch.object(
            self.server, "_force_usb_reenumeration"
        ) as mock_usb_bounce:
            resp_a = self.server.GetVideoTesters(None, self.context)

        self.assertEqual(len(resp_a.testers), 1)
        self.assertEqual(resp_a.testers[0].id, FAKE_SERIAL)
        self.assertEqual(resp_a.testers[0].name, "UCD-500")
        self.assertIsNotNone(self.server._dev)
        self.mock_tsilib.close.assert_not_called()
        mock_usb_bounce.assert_not_called()

        # Case 2: When closed and 0 devices are found in libTSI and sysfs,
        # GetVideoTesters stays strictly read-only and does not trigger USB
        # re-enumeration.
        self.server.CloseVideoTester(
            video_pb2.CloseVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        self.mock_tsilib.get_list_of_available_devices.return_value = []
        with (
            mock.patch.object(
                self.server, "_force_usb_reenumeration"
            ) as mock_usb_bounce2,
            mock.patch.object(
                self.server, "_scan_sysfs_matching_serials", return_value=[]
            ),
        ):
            resp_b = self.server.GetVideoTesters(None, self.context)
        self.assertEqual(len(resp_b.testers), 0)
        mock_usb_bounce2.assert_not_called()

        # Case 2b: If libTSI returns [] while closed, GetVideoTesters stays
        # read-only (does not bounce USB) and falls back to sysfs USB serials
        # (idVendor 16a6, product UCD-500S) so Go's testerMap and
        # OpenVideoTester can still route and run targeted recovery.
        self.mock_tsilib.get_list_of_available_devices.return_value = []
        sysfs_ucd500s_files = {
            "/sys/bus/usb/devices/2-5/idVendor": "16a6\n",
            "/sys/bus/usb/devices/2-5/product": "UCD-500S\n",
            "/sys/bus/usb/devices/2-5/serial": f"{FAKE_SERIAL.lower()}\n",
        }

        def fake_open_sysfs_ucd500s(path: str, *args, **kwargs) -> Any:
            del args, kwargs
            if path in sysfs_ucd500s_files:
                return mock.mock_open(read_data=sysfs_ucd500s_files[path])()
            raise FileNotFoundError(path)

        with (
            mock.patch.object(
                self.server, "_force_usb_reenumeration"
            ) as mock_usb_bounce_sysfs,
            mock.patch(
                "ucd.server.glob.glob",
                return_value=["/sys/bus/usb/devices/2-5/idVendor"],
            ),
            mock.patch("builtins.open", side_effect=fake_open_sysfs_ucd500s),
        ):
            resp_sysfs = self.server.GetVideoTesters(None, self.context)
        self.assertEqual(len(resp_sysfs.testers), 1)
        self.assertEqual(resp_sysfs.testers[0].id, FAKE_SERIAL)
        self.assertEqual(resp_sysfs.testers[0].name, "UCD-500")
        mock_usb_bounce_sysfs.assert_not_called()

        # Case 3 (Cross-plugin safety): Untargeted _force_usb_reenumeration
        # must NOT reset a USB node when product is missing or mismatches.
        hdmi_server = ucd422.Ucd422Server()
        file_map_no_prod = {
            "/sys/bus/usb/devices/3-1/idVendor": "1992\n",
            "/sys/bus/usb/devices/3-1/busnum": "3\n",
            "/sys/bus/usb/devices/3-1/devnum": "14\n",
        }

        def fake_open_no_prod(path, *args, **kwargs):
            del args, kwargs
            if path in file_map_no_prod:
                return mock.mock_open(read_data=file_map_no_prod[path])()
            raise FileNotFoundError(path)

        with (
            mock.patch(
                "ucd.server.glob.glob",
                return_value=["/sys/bus/usb/devices/3-1/idVendor"],
            ),
            mock.patch("builtins.open", side_effect=fake_open_no_prod),
            mock.patch("ucd.server.os.open") as mock_os_open_cross,
        ):
            self.assertFalse(hdmi_server._force_usb_reenumeration(None))
            mock_os_open_cross.assert_not_called()

        # Case 4 (Shared Satlab host safety): When serial_number is set, the
        # idVendor fallback skips another UCD-500 whose serial is readable and
        # does not match ("9999AAAA"), and only resets the wedged UCD-500
        # whose serial descriptor is unreadable.
        shared_host_files = {
            "/sys/bus/usb/devices/3-1/idVendor": "1992\n",
            "/sys/bus/usb/devices/3-1/serial": "9999AAAA\n",
            "/sys/bus/usb/devices/3-1/product": "UCD-500\n",
            "/sys/bus/usb/devices/3-1/busnum": "3\n",
            "/sys/bus/usb/devices/3-1/devnum": "10\n",
            "/sys/bus/usb/devices/3-2/idVendor": "1992\n",
            "/sys/bus/usb/devices/3-2/product": "UCD-500\n",
            "/sys/bus/usb/devices/3-2/busnum": "3\n",
            "/sys/bus/usb/devices/3-2/devnum": "14\n",
        }

        def fake_open_shared(path, *args, **kwargs):
            del args, kwargs
            if path in shared_host_files:
                return mock.mock_open(read_data=shared_host_files[path])()
            raise FileNotFoundError(path)

        def fake_glob_shared(pattern: str):
            if pattern.endswith("/serial"):
                return ["/sys/bus/usb/devices/3-1/serial"]
            return [
                "/sys/bus/usb/devices/3-1/idVendor",
                "/sys/bus/usb/devices/3-2/idVendor",
            ]

        with (
            mock.patch("ucd.server.glob.glob", side_effect=fake_glob_shared),
            mock.patch("builtins.open", side_effect=fake_open_shared),
            mock.patch(
                "ucd.server.os.open", return_value=42
            ) as mock_os_open_shared,
            mock.patch("ucd.server.os.close"),
            mock.patch("ucd.server.fcntl.ioctl") as mock_ioctl_targeted,
        ):
            self.assertTrue(self.server._force_usb_reenumeration(FAKE_SERIAL))
            mock_os_open_shared.assert_called_once_with(
                "/dev/bus/usb/003/014", os.O_WRONLY
            )
            mock_ioctl_targeted.assert_called_once_with(42, 21780, 0)

    @mock.patch("ucd.server.time.sleep")
    def test_open_video_tester_self_heals_via_hard_reset(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies OpenVideoTester escalates to hard reset after boot poll."""
        del mock_sleep
        ready_dev = self.mock_dev
        ready_dev._TSIDevice__role_list = [UniTAP.dev.UCD500.USBCSourceUSBCSink]
        boot_polls = self.server._OPEN_BOOT_POLL_MAX_ATTEMPTS

        # 1. Wedged UCD (open raises throughout boot poll) -> hard reset
        self.mock_tsilib.open.side_effect = [
            RuntimeError("Initial open failed")
        ] * boot_polls + [ready_dev]
        with mock.patch.object(
            self.server, "_force_usb_reenumeration", return_value=True
        ) as mock_bounce:
            reply1 = self.server.OpenVideoTester(
                video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
            )
        self.assertTrue(reply1.success)
        self.assertEqual(self.server._serial, FAKE_SERIAL)
        mock_bounce.assert_called_once_with(FAKE_SERIAL)

        # 2. Wedged UCD (empty role list throughout boot poll) -> hard reset
        self.server.CloseVideoTester(
            video_pb2.CloseVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        booting_dev = mock.MagicMock()
        booting_dev._TSIDevice__role_list = []
        self.mock_tsilib.open.side_effect = [booting_dev] * boot_polls + [
            ready_dev
        ]
        with mock.patch.object(
            self.server, "_force_usb_reenumeration", return_value=True
        ) as mock_bounce2:
            reply2 = self.server.OpenVideoTester(
                video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
            )
        self.assertTrue(reply2.success)
        self.assertIs(self.server._dev, ready_dev)
        mock_bounce2.assert_called_once_with(FAKE_SERIAL)

        # 3. Failed reopen after closing previous session clears _serial & role
        self.server._last_requested_role = UniTAP.dev.UCD500.USBCSourceUSBCSink
        self.mock_tsilib.open.side_effect = RuntimeError("Perm failure")
        with (
            mock.patch.object(
                self.server, "_force_usb_reenumeration", return_value=False
            ),
            self.assertRaises(RuntimeError),
        ):
            self.server.OpenVideoTester(
                video_pb2.OpenVideoTesterRequest(id="OTHER_SERIAL"),
                self.context,
            )
        self.assertIsNone(self.server._serial)
        self.assertIsNone(self.server._last_requested_role)

    @mock.patch("ucd.server.time.sleep")
    def test_open_video_tester_boot_poll_avoids_usb_bounce(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies booting UCDs recover via poll without USBDEVFS_RESET."""
        booting_dev = mock.MagicMock()
        booting_dev._TSIDevice__role_list = []
        ready_dev = self.mock_dev
        ready_dev._TSIDevice__role_list = [UniTAP.dev.UCD500.USBCSourceUSBCSink]
        self.mock_tsilib.open.side_effect = [
            RuntimeError("No devices found"),
            booting_dev,
            ready_dev,
        ]
        with mock.patch.object(
            self.server, "_force_usb_reenumeration"
        ) as mock_bounce:
            reply = self.server.OpenVideoTester(
                video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
            )
        self.assertTrue(reply.success)
        self.assertEqual(self.server._serial, FAKE_SERIAL)
        self.assertIs(self.server._dev, ready_dev)
        self.mock_tsilib.close.assert_called_once_with(booting_dev)
        self.assertEqual(mock_sleep.call_count, 2)
        mock_bounce.assert_not_called()

    @mock.patch("ucd.server.time.sleep")
    def test_open_video_tester_aborts_poll_when_client_inactive(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies canceled callers abort boot polling without USB bounce."""
        self.mock_tsilib.open.side_effect = RuntimeError("No devices found")
        self.context.is_active.side_effect = itertools.chain(
            [True], itertools.repeat(False)
        )

        with (
            mock.patch.object(
                self.server, "_force_usb_reenumeration"
            ) as mock_bounce,
            self.assertRaisesRegex(RuntimeError, "Client canceled"),
        ):
            self.server.OpenVideoTester(
                video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
            )
        mock_sleep.assert_called_once()
        mock_bounce.assert_not_called()
        self.assertEqual(self.mock_tsilib.open.call_count, 1)

    @mock.patch("ucd.server.time.sleep")
    def test_screenshot_aborts_failed_precondition_when_dut_stream_inactive(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies ScreenshotVideoTester aborts with FAILED_PRECONDITION."""
        self._open_and_set_role()
        mock_sleep.reset_mock()
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        link_caps = self.mock_port_rx.link.capabilities.link_caps_status
        link_caps.return_value.mst = False

        stream = self.mock_port_rx.link.status.stream.return_value
        stream.video_mode.timing.hactive = 0
        stream.video_mode.timing.vactive = 0
        stream.video_mode.color_info.bpp = 0
        stream.video_mode.color_info.bpc = 0

        self.mock_port_rx.video_capturer.start.reset_mock()
        reply = self.server.ScreenshotVideoTester(
            video_pb2.ScreenshotVideoTesterRequest(id=FAKE_SERIAL, id_stream=0),
            self.context,
        )

        self.assertEqual(reply.screenshot, b"")
        mock_sleep.assert_called_once_with(0.5)
        self.mock_port_rx.video_capturer.start.assert_not_called()
        self.context.abort.assert_called_once()
        abort_code, abort_msg = self.context.abort.call_args[0]
        self.assertEqual(abort_code, grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn(
            "DUT is not driving valid video on stream 0"
            " (hactive=0, vactive=0, bpp=0)",
            abort_msg,
        )

        # Case 2: ValueError("Video is not available.") also aborts with
        # FAILED_PRECONDITION.
        self.context.abort.reset_mock()
        self.mock_port_rx.link.status.stream.side_effect = ValueError(
            "Video is not available."
        )
        reply_unavail = self.server.ScreenshotVideoTester(
            video_pb2.ScreenshotVideoTesterRequest(id=FAKE_SERIAL, id_stream=0),
            self.context,
        )
        self.assertEqual(reply_unavail.screenshot, b"")
        self.context.abort.assert_called_once()
        abort_code2, abort_msg2 = self.context.abort.call_args[0]
        self.assertEqual(abort_code2, grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("Video is not available.", abort_msg2)
        self.mock_port_rx.link.status.stream.side_effect = None

        # Case 3: When DP Alt Mode is disconnected (0 active streams),
        # ScreenshotVideoTester(id_stream=0) aborts with FAILED_PRECONDITION
        # ("0 active streams") rather than INVALID_ARGUMENT.
        self.context.abort.reset_mock()
        self.context.set_code.reset_mock()
        dp_status.dut_connection = "No connection"
        reply_zero_streams = self.server.ScreenshotVideoTester(
            video_pb2.ScreenshotVideoTesterRequest(id=FAKE_SERIAL, id_stream=0),
            self.context,
        )
        self.assertEqual(reply_zero_streams.screenshot, b"")
        self.context.abort.assert_called_once()
        abort_code3, abort_msg3 = self.context.abort.call_args[0]
        self.assertEqual(abort_code3, grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("0 active streams", abort_msg3)
        dp_status.dut_connection = "Connected"

    @mock.patch("ucd.server.time.sleep")
    def test_dsc_stream_zero_bpp_with_valid_bpc_passes_screenshot_and_info(
        self, mock_sleep: mock.MagicMock
    ) -> None:
        """Verifies DSC stream with bpp=0, bpc=8 passes check & StreamInfo."""
        del mock_sleep
        self._open_and_set_role()
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        link_caps = self.mock_port_rx.link.capabilities.link_caps_status
        link_caps.return_value.mst = False

        stream = self.mock_port_rx.link.status.stream.return_value
        stream.video_mode.timing.frame_rate = 60
        stream.video_mode.timing.hactive = 3840
        stream.video_mode.timing.vactive = 2160
        stream.video_mode.timing.htotal = 4400
        stream.video_mode.timing.vtotal = 2250
        stream.video_mode.timing.hstart = 384
        stream.video_mode.timing.vstart = 82
        stream.video_mode.timing.hswidth = 88
        stream.video_mode.timing.vswidth = 10
        stream.video_mode.color_info.bpp = 0
        stream.video_mode.color_info.bpc = 8
        stream.video_mode.color_info.color_format = (
            UniTAP.ColorInfo.ColorFormat.CF_DSC
        )
        stream.video_mode.color_info.colorimetry = (
            UniTAP.ColorInfo.Colorimetry.CM_NONE
        )
        stream.video_mode.color_info.dynamic_range = (
            UniTAP.ColorInfo.DynamicRange.DR_VESA
        )
        stream.crc = [0x1111, 0x2222, 0x3333]

        self.mock_port_rx.video_capturer.capture_result.buffer = [object()]

        def write_bmp(frame, path, file_type) -> None:
            del frame, file_type
            with open(path, "wb") as f:
                f.write(b"BM_DSC_OK")

        self.mock_save_frame.side_effect = write_bmp

        reply = self.server.ScreenshotVideoTester(
            video_pb2.ScreenshotVideoTesterRequest(id=FAKE_SERIAL, id_stream=0),
            self.context,
        )
        self.assertEqual(reply.screenshot, b"BM_DSC_OK")
        self.context.abort.assert_not_called()

        info_resp = self.server.GetStreamInfoVideoTester(
            video_pb2.GetStreamInfoVideoTesterRequest(id=FAKE_SERIAL),
            self.context,
        )
        self.assertEqual(len(info_resp.streams), 1)
        self.assertEqual(info_resp.streams[0].bpp, 24)

        # When MST is configured for 2 sinks (stream_num=2) but the DUT only
        # negotiated 1 stream in link.status, stream(1) raises ValueError("...
        # not available...") and GetStreamInfoVideoTester returns an inactive
        # placeholder entry for stream 1.
        link_caps.return_value.mst = True
        link_caps.return_value.mst_sink_count = 2

        def stream_side_effect(idx: int):
            if idx == 0:
                return stream
            raise ValueError(
                "Selected stream 1 is not available. Available stream"
                " number: 1"
            )

        self.mock_port_rx.link.status.stream.side_effect = stream_side_effect
        mst_info_resp = self.server.GetStreamInfoVideoTester(
            video_pb2.GetStreamInfoVideoTesterRequest(id=FAKE_SERIAL),
            self.context,
        )
        self.assertEqual(len(mst_info_resp.streams), 2)
        self.assertEqual(mst_info_resp.streams[0].hactive, 3840)
        self.assertEqual(mst_info_resp.streams[0].vactive, 2160)
        self.assertEqual(mst_info_resp.streams[0].bpp, 24)
        self.assertEqual(mst_info_resp.streams[1].hactive, 0)
        self.assertEqual(mst_info_resp.streams[1].vactive, 0)
        self.assertEqual(mst_info_resp.streams[1].bpp, 0)
        self.mock_port_rx.link.status.stream.side_effect = None

    def test_set_link_video_tester_2_lane_mode(self) -> None:
        """Verifies SetLinkVideoTester with max_lane=2 sets 2-lane mode."""
        self._open_and_set_role()
        caps = self.mock_port_rx.link.capabilities.link_caps_status.return_value
        dpam_mock = self.mock_role.pdcrx.dp_alt_mode
        pin_caps = mock.MagicMock()
        dpam_mock.ufp_caps = pin_caps

        req = video_pb2.SetLinkVideoTesterRequest(id=FAKE_SERIAL, max_lane=2)
        reply = self.server.SetLinkVideoTester(req, self.context)

        self.assertIsInstance(reply, video_pb2.SetLinkVideoTesterResponse)
        self.assertEqual(caps.max_lane, 2)
        self.mock_port_rx.link.capabilities.set.assert_called_once_with(caps)
        self.assertEqual(pin_caps.c_4_lanes, False)
        self.assertEqual(pin_caps.d_2_lanes, True)
        self.assertEqual(pin_caps.e_4_lanes, False)
        self.assertEqual(dpam_mock.ufp_caps, pin_caps)
        self.assertEqual(dpam_mock.dfp_caps, pin_caps)
        dpam_mock.multifunction_preferred.assert_called_once_with(True)
        dpam_mock.enter_2_lane.assert_called_once()

    def test_set_link_video_tester_4_lane_mode(self) -> None:
        """Verifies SetLinkVideoTester with max_lane=4 sets 4-lane mode."""
        self._open_and_set_role()
        caps = self.mock_port_rx.link.capabilities.link_caps_status.return_value
        dpam_mock = self.mock_role.pdcrx.dp_alt_mode
        pin_caps = mock.MagicMock()
        dpam_mock.ufp_caps = pin_caps

        req = video_pb2.SetLinkVideoTesterRequest(id=FAKE_SERIAL, max_lane=4)
        reply = self.server.SetLinkVideoTester(req, self.context)

        self.assertIsInstance(reply, video_pb2.SetLinkVideoTesterResponse)
        self.assertEqual(caps.max_lane, 4)
        self.mock_port_rx.link.capabilities.set.assert_called_once_with(caps)
        self.assertEqual(pin_caps.c_4_lanes, True)
        self.assertEqual(pin_caps.d_2_lanes, True)
        self.assertEqual(pin_caps.e_4_lanes, False)
        self.assertEqual(dpam_mock.ufp_caps, pin_caps)
        self.assertEqual(dpam_mock.dfp_caps, pin_caps)
        dpam_mock.multifunction_preferred.assert_called_once_with(False)
        dpam_mock.enter_4_lane.assert_called_once()

    def test_set_link_video_tester_resets_invalid_readback_caps(self) -> None:
        """Verifies a 0 max_lane/bit_rate read-back is reset to defaults."""
        self._open_and_set_role()
        caps = self.mock_port_rx.link.capabilities.link_caps_status.return_value
        caps.max_lane = 0
        caps.bit_rate = 0

        req = video_pb2.SetLinkVideoTesterRequest(
            id=FAKE_SERIAL, mst=True, mst_sink_count=3
        )
        with self.assertLogs(level="WARNING"):
            reply = self.server.SetLinkVideoTester(req, self.context)

        self.assertIsInstance(reply, video_pb2.SetLinkVideoTesterResponse)
        self.assertEqual(caps.max_lane, 4)
        self.assertEqual(caps.bit_rate, 8.1)
        self.mock_port_rx.link.capabilities.set.assert_called_once_with(caps)

    def test_set_link_video_tester_pdc_error_logs_warning_and_succeeds(
        self,
    ) -> None:
        """Verifies SetLinkVideoTester succeeds if PDC DP Alt Mode raises."""
        self._open_and_set_role()
        caps = self.mock_port_rx.link.capabilities.link_caps_status.return_value
        dpam_mock = self.mock_role.pdcrx.dp_alt_mode
        dpam_mock.enter_2_lane.side_effect = RuntimeError("PDC timeout")

        req = video_pb2.SetLinkVideoTesterRequest(id=FAKE_SERIAL, max_lane=2)
        with self.assertLogs(level="WARNING") as cm:
            reply = self.server.SetLinkVideoTester(req, self.context)

        self.assertIsInstance(reply, video_pb2.SetLinkVideoTesterResponse)
        self.assertEqual(caps.max_lane, 2)
        self.mock_port_rx.link.capabilities.set.assert_called_once_with(caps)
        self.assertTrue(
            any("Failed to configure PDC DP Alt Mode" in m for m in cm.output)
        )

    def test_force_usb_reenumeration_16a6_and_case_insensitive_serial(
        self,
    ) -> None:
        """Verifies _force_usb_reenumeration matches 16a6 and lowercase IDs."""
        ucd500s_files = {
            "/sys/bus/usb/devices/2-5/idVendor": "16a6\n",
            "/sys/bus/usb/devices/2-5/serial": "2541C665\n",
            "/sys/bus/usb/devices/2-5/product": "UCD-500S\n",
            "/sys/bus/usb/devices/2-5/busnum": "2\n",
            "/sys/bus/usb/devices/2-5/devnum": "5\n",
        }

        def fake_open_16a6(path: str, *args, **kwargs) -> Any:
            del args, kwargs
            if path in ucd500s_files:
                return mock.mock_open(read_data=ucd500s_files[path])()
            raise FileNotFoundError(path)

        with (
            mock.patch("ucd.server.time.sleep"),
            mock.patch(
                "ucd.server.glob.glob",
                return_value=["/sys/bus/usb/devices/2-5/serial"],
            ),
            mock.patch("builtins.open", side_effect=fake_open_16a6),
            mock.patch("ucd.server.os.open", return_value=77) as mock_open_16a6,
            mock.patch("ucd.server.os.close"),
            mock.patch("ucd.server.fcntl.ioctl") as mock_ioctl_16a6,
        ):
            self.assertTrue(self.server._force_usb_reenumeration("2541c665"))
            mock_open_16a6.assert_called_once_with(
                "/dev/bus/usb/002/005", os.O_WRONLY
            )
            mock_ioctl_16a6.assert_called_once_with(77, 21780, 0)

    def test_activate_role_disables_hdcp_rx(self) -> None:
        """Verifies setting a role disables HDCP 1.x/2.x and unloads keys."""
        self.mock_port_rx.hdcp.config.set.reset_mock()
        self._open_and_set_role()

        # Both 1.x and 2.x config calls must clear capable and unload keys.
        self.assertEqual(self.mock_port_rx.hdcp.config.set.call_count, 2)
        cfg_1x, cfg_2x = [
            call.args[0]
            for call in self.mock_port_rx.hdcp.config.set.call_args_list
        ]
        self.assertIsInstance(cfg_1x, ucd_server.UniTAP.HdcpRxConfig.Config1x)
        self.assertIs(cfg_1x.capable, False)
        self.assertEqual(cfg_1x.keys, ucd_server.UniTAP.HdcpSink1XKeys.Unload)
        self.assertIsInstance(cfg_2x, ucd_server.UniTAP.HdcpRxConfig.Config2x)
        self.assertIs(cfg_2x.capable, False)
        self.assertEqual(cfg_2x.keys, ucd_server.UniTAP.HdcpSink2XKeys.Unload)

    def test_disable_hdcp_rx_handles_exception_gracefully(self) -> None:
        """Verifies failure on 1.x disable logs warning and still tries 2.x."""
        self.mock_port_rx.hdcp.config.set.reset_mock()
        self.mock_port_rx.hdcp.config.set.side_effect = [
            RuntimeError("Hardware communication failed"),
            None,
        ]
        try:
            with self.assertLogs(level="INFO") as logs:
                self._open_and_set_role()
        finally:
            self.mock_port_rx.hdcp.config.set.side_effect = None
        output = "\n".join(logs.output)
        self.assertRegex(
            output, r"Failed to disable HDCP sink capability \(_?Config1x\)"
        )
        self.assertNotIn("Set HDCP sink capability", output)
        self.assertEqual(self.mock_port_rx.hdcp.config.set.call_count, 2)
        cfg_2x = self.mock_port_rx.hdcp.config.set.call_args_list[1].args[0]
        self.assertIsInstance(cfg_2x, ucd_server.UniTAP.HdcpRxConfig.Config2x)
        self.assertIs(cfg_2x.capable, False)
        self.assertEqual(cfg_2x.keys, ucd_server.UniTAP.HdcpSink2XKeys.Unload)

    def test_set_link_video_tester_hdcp_capable(self) -> None:
        """Verifies SetLinkVideoTester toggles HDCP capability and keys."""
        self._open_and_set_role()
        cases = (
            (
                True,
                ucd_server.UniTAP.HdcpSink1XKeys.Production,
                ucd_server.UniTAP.HdcpSink2XKeys.Production,
            ),
            (
                False,
                ucd_server.UniTAP.HdcpSink1XKeys.Unload,
                ucd_server.UniTAP.HdcpSink2XKeys.Unload,
            ),
        )
        for capable, expected_1x_keys, expected_2x_keys in cases:
            self.mock_port_rx.hdcp.config.set.reset_mock()
            req = video_pb2.SetLinkVideoTesterRequest(
                id=FAKE_SERIAL, hdcp_capable=capable
            )
            self.server.SetLinkVideoTester(req, self.context)
            configs = [
                call.args[0]
                for call in self.mock_port_rx.hdcp.config.set.call_args_list
            ]
            self.assertEqual(len(configs), 2)
            cfg_1x, cfg_2x = configs
            self.assertIsInstance(
                cfg_1x, ucd_server.UniTAP.HdcpRxConfig.Config1x
            )
            self.assertIs(cfg_1x.capable, capable)
            self.assertEqual(cfg_1x.keys, expected_1x_keys)
            self.assertIsInstance(
                cfg_2x, ucd_server.UniTAP.HdcpRxConfig.Config2x
            )
            self.assertIs(cfg_2x.capable, capable)
            self.assertEqual(cfg_2x.keys, expected_2x_keys)

    def test_set_link_video_tester_hdcp_enable_failure_raises(self) -> None:
        """Verifies a failed HDCP enable surfaces instead of passing silently."""
        self._open_and_set_role()
        self.mock_port_rx.hdcp.config.set.side_effect = RuntimeError("USB")
        req = video_pb2.SetLinkVideoTesterRequest(
            id=FAKE_SERIAL, hdcp_capable=True
        )
        with self.assertRaises(RuntimeError):
            self.server.SetLinkVideoTester(req, self.context)
        self.mock_port_rx.hdcp.config.set.side_effect = None

    def _fake_hdcp_read_back(self, cfg_1x_state, cfg_2x_state):
        """Fakes config.get: a state is None, a ValueError, or (capable, keys).

        "echo" returns the last config written for that version.
        """
        unitap = ucd_server.UniTAP

        def get(cfg_cls):
            state = (
                cfg_1x_state
                if cfg_cls is unitap.HdcpRxConfig.Config1x
                else cfg_2x_state
            )
            if state == "echo":
                return self._last_hdcp_config(cfg_cls)
            if isinstance(state, Exception):
                raise state
            if state is None:
                return None
            cfg = cfg_cls()
            cfg.capable, cfg.keys = state
            return cfg

        self.mock_port_rx.hdcp.config.get.side_effect = get

    def test_hdcp_enable_read_back_mismatch_raises_and_disables(self) -> None:
        """Verifies enable raises, then unloads both, on any bad read-back."""
        keys_1x = ucd_server.UniTAP.HdcpSink1XKeys
        keys_2x = ucd_server.UniTAP.HdcpSink2XKeys
        # A failure after an enable write rolls back: two disable writes.
        rolled_back_at_2x = [True, True, False, False]
        rolled_back_at_1x = [True, False, False]
        cases = (
            # (name, 1.x read-back, 2.x read-back, error, capable per write)
            (
                "2x not capable",
                "echo",
                (0, keys_2x.Production),
                "Config2x",
                rolled_back_at_2x,
            ),
            (
                "2x wrong keys",
                "echo",
                (1, keys_2x.Unload),
                "Config2x",
                rolled_back_at_2x,
            ),
            (
                "1x keys unreadable",
                ValueError("0 is not a valid HdcpSink1XKeys"),
                "echo",
                "Config1x",
                rolled_back_at_1x,
            ),
            (
                "1x wrong keys",
                (1, keys_1x.Test),
                "echo",
                "Config1x",
                rolled_back_at_1x,
            ),
            ("no HDCP hardware", None, None, "no HDCP sink", [True, True]),
        )
        self._open_and_set_role()
        req = video_pb2.SetLinkVideoTesterRequest(
            id=FAKE_SERIAL, hdcp_capable=True
        )
        try:
            for name, state_1x, state_2x, error, writes_capable in cases:
                with self.subTest(name):
                    self.mock_port_rx.hdcp.config.set.reset_mock()
                    self._fake_hdcp_read_back(state_1x, state_2x)
                    with self.assertRaisesRegex(RuntimeError, error):
                        self.server.SetLinkVideoTester(req, self.context)
                    calls = self.mock_port_rx.hdcp.config.set.call_args_list
                    self.assertEqual(
                        [call.args[0].capable for call in calls],
                        writes_capable,
                    )
        finally:
            self.mock_port_rx.hdcp.config.get.side_effect = (
                self._last_hdcp_config
            )

    def test_hdcp_enable_succeeds_on_2x_only_tester(self) -> None:
        """Verifies enable skips a version without HDCP hardware."""
        self._open_and_set_role()
        self._fake_hdcp_read_back(None, "echo")
        try:
            self.server._set_hdcp_rx_capable(True)
        finally:
            self.mock_port_rx.hdcp.config.get.side_effect = (
                self._last_hdcp_config
            )

    def test_hdcp_disable_skips_read_back(self) -> None:
        """Verifies disable doesn't trust UniTAP's unreliable read-back."""
        self._open_and_set_role()
        self.mock_port_rx.hdcp.config.get.reset_mock()
        self.server._set_hdcp_rx_capable(False)
        self.mock_port_rx.hdcp.config.get.assert_not_called()

    def test_hdcp_enable_without_rx_port_raises(self) -> None:
        """Verifies enabling HDCP raises when the RX port is not set."""
        self._open_and_set_role()
        self.server._port_rx = None
        with self.assertRaises(RuntimeError):
            self.server._set_hdcp_rx_capable(True)
        self.server._set_hdcp_rx_capable(False)

    def test_set_link_video_tester_without_hdcp_field_keeps_hdcp(self) -> None:
        """Verifies SetLinkVideoTester leaves HDCP alone when unset."""
        self._open_and_set_role()
        self.mock_port_rx.hdcp.config.set.reset_mock()
        req = video_pb2.SetLinkVideoTesterRequest(id=FAKE_SERIAL, max_lane=4)
        self.server.SetLinkVideoTester(req, self.context)
        self.mock_port_rx.hdcp.config.set.assert_not_called()

    def test_rsetattr(self) -> None:
        """Verifies rsetattr on plain, top-level, routine, mock, and missing."""
        called: list[int] = []

        def set_bpc(val: int) -> None:
            called.append(val)

        obj = types.SimpleNamespace(
            top=0,
            nested=types.SimpleNamespace(val=1, set_bpc=set_bpc),
        )
        ucd_server.rsetattr(obj, "top", 42)
        self.assertEqual(obj.top, 42)

        ucd_server.rsetattr(obj, "nested.val", 99)
        self.assertEqual(obj.nested.val, 99)

        ucd_server.rsetattr(obj, "nested.set_bpc", 12)
        self.assertEqual(called, [12])

        mock_obj = mock.MagicMock()
        ucd_server.rsetattr(mock_obj, "general.timeout", 5000)
        self.assertEqual(mock_obj.general.timeout, 5000)

        with self.assertRaises(AttributeError):
            ucd_server.rsetattr(obj, "nested.missing_attr", 1)

    def test_run_compliance_test_dp21_intel_and_dp14_params(
        self,
    ) -> None:
        """Verifies DP 2.1 Intel and DP 1.4 compliance parameter overrides."""
        self._open_and_set_role()
        self.mock_role.dut_tests = mock.MagicMock()

        def make_video_modes() -> types.SimpleNamespace:
            modes = types.SimpleNamespace(rgb_bpc=16)

            def select_all_rgb_colorimetry(bpc: int) -> None:
                modes.rgb_bpc = bpc

            modes.select_all_rgb_colorimetry = select_all_rgb_colorimetry
            return modes

        def make_dp_params(param_class: Any) -> types.SimpleNamespace:
            flags = types.SimpleNamespace(
                voltage_swing_supported=False,
                pre_emphasis_supported=False,
                fixed_timing_dut_supported=True,
                spread_spectrum_supported=True,
                change_vf_without_lt_supported=False,
                e_ddc_protocol_supported=False,
                dut_is_type_c_device=False,
                fec_supported=False,
                fec_disable_sequence_supported=True,
                audio_without_video_supported=False,
                dsc_supported=False,
                dsc_block_prediction_supported=True,
            )
            test_automation = types.SimpleNamespace(
                test_audio_pattern=True,
                test_video_pattern=True,
                test_edid_read=True,
                test_link_training=True,
            )
            if param_class is UniTAP.Dp14SourceDUTTestParam:
                flags.lane_count_reduction_without_lt_supported = True
                test_automation.event_indication = None
            params = types.SimpleNamespace(
                general=types.SimpleNamespace(
                    timeout=0,
                    hpd_pulse_duration=0,
                    dut_link_rates=types.SimpleNamespace(
                        support_10Gbps=True,
                        support_13_5Gbps=True,
                        support_20Gbps=True,
                    ),
                    test_automation=test_automation,
                    dut_caps=types.SimpleNamespace(
                        max_lanes=0,
                        max_link_rate=0.0,
                        dut_caps_flags=flags,
                    ),
                ),
                adaptive_sync=types.SimpleNamespace(
                    as_caps=types.SimpleNamespace(support_adaptive_sync=True)
                ),
            )
            if param_class is UniTAP.Dp21SourceDUTTestParam:
                params.video_modes = make_video_modes()
                params.dsc_video_modes = make_video_modes()
            return params

        self.mock_role.dut_tests.get_default_parameters.side_effect = (
            make_dp_params
        )

        def fake_make_report(tmp_base: str, tested_by: str) -> None:
            del tested_by
            with open(f"{tmp_base}.html", "wb") as f:
                f.write(b"<html>cts</html>")

        self.mock_role.dut_tests.make_report.side_effect = fake_make_report
        all_results = self.mock_role.dut_tests.get_all_tests_results
        all_results.return_value.all_test_results.return_value = []

        def run_case(
            group_id: int, platform: str, model: str
        ) -> types.SimpleNamespace:
            self.mock_role.dut_tests.run.reset_mock()
            req = video_pb2.RunComplianceTestRequest(
                id=FAKE_SERIAL,
                platform=platform,
                model=model,
                tests=[
                    video_pb2.ComplianceTestVideoTester(
                        group_id=group_id, test_id=0
                    )
                ],
            )
            self.server.RunComplianceTest(req, self.context)
            return self.mock_role.dut_tests.run.call_args.args[2]

        dp21_groups = (
            video_pb2.GROUP_DISPLAYPORT_2_1_LINK_LAYER_SOURCE_DUT_CTS,
            video_pb2.GROUP_DISPLAYPORT_2_1_DSC_CTS_SOURCE_DUT,
            video_pb2.GROUP_DISPLAYPORT_2_1_DISPLAYID_CTS_SOURCE_TEST,
        )
        for group_id in dp21_groups:
            ruby_params = run_case(group_id, "fatcat", "ruby")
            ruby_rates = ruby_params.general.dut_link_rates
            ruby_flags = ruby_params.general.dut_caps.dut_caps_flags
            self.assertTrue(ruby_rates.support_10Gbps, group_id)
            self.assertFalse(ruby_rates.support_13_5Gbps, group_id)
            self.assertTrue(ruby_rates.support_20Gbps, group_id)
            self.assertTrue(ruby_flags.dsc_supported, group_id)
            self.assertFalse(
                hasattr(
                    ruby_flags,
                    "lane_count_reduction_without_lt_supported",
                ),
                group_id,
            )
            self.assertFalse(
                ruby_params.general.test_automation.test_edid_read,
                group_id,
            )
            self.assertFalse(
                ruby_params.adaptive_sync.as_caps.support_adaptive_sync,
                group_id,
            )
            self.assertEqual(ruby_params.video_modes.rgb_bpc, 12, group_id)
            self.assertEqual(ruby_params.dsc_video_modes.rgb_bpc, 12, group_id)

            for board, model in (
                ("fatcat", "ocelot"),
                ("ocelot", "ocelot"),
                ("brya", "redrix"),
                ("nissa", "craaskbowl"),
            ):
                ctx = (group_id, board, model)
                params = run_case(group_id, board, model)
                rates = params.general.dut_link_rates
                flags = params.general.dut_caps.dut_caps_flags
                self.assertFalse(rates.support_10Gbps, ctx)
                self.assertFalse(rates.support_13_5Gbps, ctx)
                self.assertFalse(rates.support_20Gbps, ctx)
                self.assertTrue(flags.dsc_supported, ctx)
                self.assertFalse(
                    hasattr(
                        flags,
                        "lane_count_reduction_without_lt_supported",
                    ),
                    ctx,
                )
                self.assertFalse(
                    params.general.test_automation.test_edid_read, ctx
                )
                self.assertFalse(
                    params.adaptive_sync.as_caps.support_adaptive_sync, ctx
                )
                self.assertEqual(params.video_modes.rgb_bpc, 12, ctx)
                self.assertEqual(params.dsc_video_modes.rgb_bpc, 12, ctx)

        dp14_groups = (
            video_pb2.GROUP_DISPLAYPORT_1_4_LINK_LAYER_CTS,
            video_pb2.GROUP_DISPLAYPORT_1_4_DSC_LINK_LAYER_CTS,
            video_pb2.GROUP_DISPLAYPORT_1_4_DISPLAYID_CTS_SOURCE_TEST,
        )
        for group_id in dp14_groups:
            for board, model in (
                ("brya", "redrix"),
                ("fatcat", "ruby"),
                ("nissa", "craaskbowl"),
                ("ocelot", "ocelot"),
            ):
                ctx = (group_id, board, model)
                intel_dp14 = run_case(group_id, board, model)
                intel_flags = intel_dp14.general.dut_caps.dut_caps_flags
                self.assertFalse(
                    intel_flags.lane_count_reduction_without_lt_supported, ctx
                )
                self.assertTrue(intel_flags.dsc_supported, ctx)
                self.assertFalse(
                    intel_dp14.general.test_automation.test_edid_read, ctx
                )
                self.assertFalse(
                    intel_dp14.adaptive_sync.as_caps.support_adaptive_sync, ctx
                )

        dp14_ll = video_pb2.GROUP_DISPLAYPORT_1_4_LINK_LAYER_CTS
        bluey_params = run_case(dp14_ll, "bluey", "quartz")
        bluey_flags = bluey_params.general.dut_caps.dut_caps_flags
        self.assertTrue(bluey_flags.dsc_supported)
        self.assertFalse(bluey_flags.dsc_block_prediction_supported)
        self.assertFalse(bluey_params.general.test_automation.test_edid_read)
        self.assertFalse(
            bluey_params.adaptive_sync.as_caps.support_adaptive_sync
        )

        mtk_params = run_case(dp14_ll, "tanjiro", "sapphire")
        self.assertTrue(
            mtk_params.general.dut_caps.dut_caps_flags.dut_is_type_c_device
        )
        self.assertFalse(mtk_params.general.test_automation.test_edid_read)
        self.assertFalse(mtk_params.adaptive_sync.as_caps.support_adaptive_sync)

    @mock.patch("ucd.ucd500.time.sleep")
    @mock.patch("ucd.ucd500.time.monotonic")
    def test_run_compliance_test_reasserts_hpd_when_low(
        self,
        mock_monotonic: mock.MagicMock,
        mock_sleep: mock.MagicMock,
    ) -> None:
        """Verifies RunComplianceTest restores HPD and waits for ILA."""
        self._open_and_set_role()
        self.mock_role.dut_tests = mock.MagicMock()

        def fake_make_report(tmp_base: str, tested_by: str) -> None:
            del tested_by
            with open(f"{tmp_base}.html", "wb") as f:
                f.write(b"<html>cts</html>")

        self.mock_role.dut_tests.make_report.side_effect = fake_make_report
        all_results = self.mock_role.dut_tests.get_all_tests_results
        all_results.return_value.all_test_results.return_value = []

        link = self.server._port_rx.link
        link.set_assert_state.reset_mock()

        # Subtest 0 starts with ILA up and drops it; before subtest 1, HPD
        # is re-asserted and recovery waits for both ILA and active video.
        events = []
        self.mock_role.dut_tests.run.side_effect = (
            lambda _grp, tid, _params: events.append(("run", tid))
        )
        link.set_assert_state.side_effect = lambda state: events.append(
            ("hpd", state)
        )
        type(link.status).ila = mock.PropertyMock(
            side_effect=[True, False, False, True, True]
        )
        link.status.stream.return_value = types.SimpleNamespace(
            video_mode=types.SimpleNamespace(
                timing=types.SimpleNamespace(hactive=0)
            )
        )
        stream_modes = [
            types.SimpleNamespace(
                video_mode=types.SimpleNamespace(
                    timing=types.SimpleNamespace(hactive=0)
                )
            ),
            types.SimpleNamespace(
                video_mode=types.SimpleNamespace(
                    timing=types.SimpleNamespace(hactive=3840)
                )
            ),
        ]
        link.status.stream.side_effect = lambda _idx: stream_modes.pop(0)
        mock_monotonic.side_effect = [10.0, 10.0, 10.1]

        req = video_pb2.RunComplianceTestRequest(
            id=FAKE_SERIAL,
            platform="bluey",
            model="quartz",
            tests=[
                video_pb2.ComplianceTestVideoTester(
                    group_id=video_pb2.GROUP_DISPLAYPORT_1_4_LINK_LAYER_CTS,
                    test_id=2,
                ),
                video_pb2.ComplianceTestVideoTester(
                    group_id=video_pb2.GROUP_DISPLAYPORT_1_4_LINK_LAYER_CTS,
                    test_id=3,
                ),
            ],
        )
        self.server.RunComplianceTest(req, self.context)

        self.assertEqual(events, [("run", 2), ("hpd", True), ("run", 3)])
        self.assertEqual(mock_sleep.call_count, 2)

        # Single-subtest RPC (idx == 0) also recovers if link was left down.
        events.clear()
        mock_sleep.reset_mock()
        type(link.status).ila = mock.PropertyMock(side_effect=[False, True])
        link.status.stream.side_effect = None
        link.status.stream.return_value = types.SimpleNamespace(
            video_mode=types.SimpleNamespace(
                timing=types.SimpleNamespace(hactive=3840)
            )
        )
        mock_monotonic.side_effect = [15.0]
        single_req = video_pb2.RunComplianceTestRequest(
            id=FAKE_SERIAL,
            platform="bluey",
            model="quartz",
            tests=[req.tests[1]],
        )
        self.server.RunComplianceTest(single_req, self.context)
        self.assertEqual(events, [("hpd", True), ("run", 3)])
        mock_sleep.assert_not_called()

        # When ILA stays up, skip re-assert and sleep.
        link.set_assert_state.reset_mock()
        mock_sleep.reset_mock()
        type(link.status).ila = mock.PropertyMock(return_value=True)
        self.server.RunComplianceTest(req, self.context)
        link.set_assert_state.assert_not_called()
        mock_sleep.assert_not_called()

        # If link never recovers before the 5.0s deadline, proceed anyway.
        link.set_assert_state.reset_mock()
        mock_sleep.reset_mock()
        self.mock_role.dut_tests.run.reset_mock()
        type(link.status).ila = mock.PropertyMock(return_value=False)
        mock_monotonic.side_effect = [20.0, 22.0, 25.0]
        self.server.RunComplianceTest(single_req, self.context)
        link.set_assert_state.assert_called_once_with(True)
        mock_sleep.assert_called_once_with(
            self.server._COMPLIANCE_HPD_POLL_INTERVAL_SEC
        )
        self.assertEqual(self.mock_role.dut_tests.run.call_count, 1)

        # Ucd422Server (HDMI hdrx port shape) uses the base no-op hook.
        hdmi_server = ucd422.Ucd422Server()
        hdmi_server._serial = FAKE_SERIAL
        hdmi_server._dev = mock.MagicMock()
        hdmi_server._role = mock.MagicMock()
        hdmi_server._role.dut_tests = self.mock_role.dut_tests
        hdmi_server._port_rx = types.SimpleNamespace(
            link=types.SimpleNamespace(status=types.SimpleNamespace())
        )
        self.mock_role.dut_tests.run.reset_mock()
        hdmi_server.RunComplianceTest(req, self.context)
        self.assertEqual(self.mock_role.dut_tests.run.call_count, 2)

    def test_preload_netlink_libusb_runs_before_tsilib(self) -> None:
        """Verifies UcdServer preloads netlink libusb globally before TsiLib."""
        events: list[str] = []
        with (
            mock.patch("ucd.server.os.path.exists", return_value=True) as ex,
            mock.patch(
                "ucd.server.ctypes.CDLL",
                side_effect=lambda *_, **__: events.append("cdll"),
            ) as cdll,
            mock.patch(
                "ucd.server.UniTAP.TsiLib",
                side_effect=lambda: events.append("tsilib"),
            ) as tsi,
        ):
            ucd500.Ucd500Server()
            ex.assert_called_once_with(ucd_server._NETLINK_LIBUSB_PATH)
            cdll.assert_called_once_with(
                ucd_server._NETLINK_LIBUSB_PATH,
                mode=ucd_server.ctypes.RTLD_GLOBAL,
            )
            self.assertEqual(events, ["cdll", "tsilib"])

            ex.return_value = False
            cdll.reset_mock()
            ucd422.Ucd422Server()
            cdll.assert_not_called()

            ex.return_value = True
            cdll.side_effect = OSError("bad elf")
            tsi.reset_mock()
            with self.assertLogs(level="WARNING") as logs:
                ucd500.Ucd500Server()
            tsi.assert_called_once()
            self.assertTrue(any("bad elf" in m for m in logs.output))

    @staticmethod
    def _make_event_packet(ptype: int) -> types.SimpleNamespace:
        buf = bytearray(24)
        buf[20] = ptype & 0xFF
        return types.SimpleNamespace(data=buf)

    def test_summarize_events_counts_and_notable_briefs(self) -> None:
        """Verifies _summarize_events counts, parser briefs, and 20-cap."""
        events = [
            types.SimpleNamespace(data=b"short"),
            self._make_event_packet(3),  # HPD
            self._make_event_packet(11),  # DP_MSA_CHG
            self._make_event_packet(12),  # DP_VBID_CHG
            self._make_event_packet(15),  # DP_LINK_PAT
            self._make_event_packet(5),  # DP_AUX
            self._make_event_packet(2),  # I2C
            self._make_event_packet(13),  # I2C_PLAIN_TEXT (HDMI EDID/I2C)
            self._make_event_packet(99),  # OTHER
        ]
        # Add 20 more HPD events so notable_event_briefs hits the 20-item cap.
        events.extend(self._make_event_packet(3) for _ in range(20))

        fake_parser = mock.MagicMock()
        fake_parser.__enter__.return_value = fake_parser
        # Real libTSI always fills content; only I2C plain text may use it.
        fake_parser.parse.return_value = (
            0,
            {"type": "HPD", "brief": "HPD Low", "content": "Device ID = 00\n"},
        )
        with mock.patch.object(
            UniTAP.libs.lib_tsi.tsi,
            "TSIEventParser",
            return_value=fake_parser,
        ):
            summary = self.server._summarize_events(events)

        self.assertEqual(summary.total_events, 28)
        self.assertEqual(summary.hpd_events, 21)
        self.assertEqual(summary.dp_msa_change_events, 1)
        self.assertEqual(summary.dp_vbid_change_events, 1)
        self.assertEqual(summary.dp_link_pattern_events, 1)
        self.assertEqual(summary.dp_aux_events, 1)
        self.assertEqual(summary.hdmi_i2c_events, 2)
        self.assertEqual(summary.other_events, 1)
        self.assertEqual(len(summary.notable_event_briefs), 20)
        self.assertEqual(summary.notable_event_briefs[0], "HPD: HPD Low")
        # HPD/DP fill all 20 slots, so no I2C type is parsed.
        full_types = {c.args[0][20] for c in fake_parser.parse.call_args_list}
        self.assertFalse(full_types & {2, 13})

        # Verify I2C briefs; I2C_PLAIN_TEXT uses the libTSI content line.
        i2c_parser = mock.MagicMock()
        i2c_parser.__enter__.return_value = i2c_parser
        i2c_parser.parse.side_effect = [
            (
                0,
                {
                    "type": "I2C",
                    "brief": "EDID read",
                    "content": "Timestamp: 0\nDevice ID: 0\n",
                },
            ),
            (
                0,
                {
                    "type": "INFO",
                    "brief": "I2C Plain text",
                    "content": "Message:\nSCDC write\n",
                },
            ),
        ]
        with mock.patch.object(
            UniTAP.libs.lib_tsi.tsi,
            "TSIEventParser",
            return_value=i2c_parser,
        ):
            i2c_summary = self.server._summarize_events(
                [self._make_event_packet(2), self._make_event_packet(13)]
            )
        self.assertEqual(i2c_summary.hdmi_i2c_events, 2)
        self.assertEqual(
            list(i2c_summary.notable_event_briefs),
            ["I2C: EDID read", "INFO: SCDC write"],
        )

        # Multi-line CRLF content and wrapped I2C hex dumps keep only the
        # stripped first line; empty content (libTSI emits "Message:\n\n")
        # falls back to the brief.
        i2c_parser.parse.side_effect = [
            (
                0,
                {
                    "type": "I2C",
                    "brief": "[ACK] 00 FF \n00 00 \n",
                    "content": "Timestamp: 0\n",
                },
            ),
            (
                0,
                {
                    "type": "INFO",
                    "brief": "I2C Plain text",
                    "content": "Message:\n Line 1  \r\nLine 2\r\n",
                },
            ),
            (
                0,
                {
                    "type": "INFO",
                    "brief": "I2C Plain text",
                    "content": "Message:\n\n",
                },
            ),
            # Non-I2C briefs are left whole.
            (0, {"type": "HPD", "brief": "HPD Low\nIRQ", "content": ""}),
            # An empty I2C brief keeps the type instead of type=<N>.
            (0, {"type": "I2C", "brief": "", "content": ""}),
        ]
        with mock.patch.object(
            UniTAP.libs.lib_tsi.tsi,
            "TSIEventParser",
            return_value=i2c_parser,
        ):
            text_summary = self.server._summarize_events(
                [self._make_event_packet(2)]
                + [self._make_event_packet(13), self._make_event_packet(13)]
                + [self._make_event_packet(3), self._make_event_packet(2)]
            )
        self.assertEqual(
            list(text_summary.notable_event_briefs),
            [
                "I2C: [ACK] 00 FF",
                "INFO: Line 1",
                "INFO: I2C Plain text",
                "HPD: HPD Low\nIRQ",
                "I2C",
            ],
        )

        # I2C bursts never crowd out HPD briefs, which keep buffer order.
        fake_parser.parse.side_effect = None
        fake_parser.parse.reset_mock()
        with mock.patch.object(
            UniTAP.libs.lib_tsi.tsi,
            "TSIEventParser",
            return_value=fake_parser,
        ):
            crowded = self.server._summarize_events(
                [self._make_event_packet(3)]
                + [self._make_event_packet(t) for t in [2, 13] * 13][:25]
                + [self._make_event_packet(3)]
            )
        self.assertEqual(len(crowded.notable_event_briefs), 20)
        parsed_types = [c.args[0][20] for c in fake_parser.parse.call_args_list]
        self.assertEqual(parsed_types, [3] + [2, 13] * 9 + [3])

        # A parser that fails to construct falls back to type=<N>.
        with mock.patch.object(
            UniTAP.libs.lib_tsi.tsi,
            "TSIEventParser",
            side_effect=RuntimeError("init boom"),
        ):
            init_fail = self.server._summarize_events(
                [self._make_event_packet(11)]
            )
        self.assertEqual(list(init_fail.notable_event_briefs), ["type=11"])

        # Verify parser failure falls back to type=<N> cleanly.
        fake_parser.parse.side_effect = RuntimeError("parse boom")
        with mock.patch.object(
            UniTAP.libs.lib_tsi.tsi,
            "TSIEventParser",
            return_value=fake_parser,
        ):
            fallback_summary = self.server._summarize_events(
                [self._make_event_packet(11)]
            )
        self.assertEqual(
            list(fallback_summary.notable_event_briefs), ["type=11"]
        )

        # A negative TSI_RESULT from the parser also falls back.
        fake_parser.parse.side_effect = None
        fake_parser.parse.return_value = (-1, {"type": "HPD", "brief": "bad"})
        with mock.patch.object(
            UniTAP.libs.lib_tsi.tsi,
            "TSIEventParser",
            return_value=fake_parser,
        ):
            bad_summary = self.server._summarize_events(
                [self._make_event_packet(11)]
            )
        self.assertEqual(list(bad_summary.notable_event_briefs), ["type=11"])

    def test_ucd500_start_event_capture_bitmasks_and_link_pat_workaround(
        self,
    ) -> None:
        """Verifies DP change bits (MSA/VBID) and 0x50021034 workaround."""
        self._open_and_set_role()

        class _FakeFilter:
            def __init__(self) -> None:
                self.config = 0
                self.sdp_args = None
                self.additional_filter = [
                    types.SimpleNamespace(ci_control=1 << 5, value=[0, 0, 0])
                ]

            def config_hpd_events(self, enable: bool) -> None:
                if enable:
                    self.config |= 1 << 0

            def config_aux_events(self, enable: bool) -> None:
                if enable:
                    self.config |= 1 << 2

            def config_sdp_events(self, enable: bool, *sdp_types) -> None:
                self.sdp_args = (enable, *sdp_types)

            def config_link_pattern_events(self, enable: bool) -> None:
                raise AssertionError("Overridden by the 0x20 workaround")

            def config_aux_bw_events(self, enable: bool) -> None:
                pass

            def config_msa_events(self, enable: bool) -> None:
                raise AssertionError("Must not call config_msa_events")

            def config_vb_id_events(self, enable: bool) -> None:
                raise AssertionError("Must not call config_vb_id_events")

        rx_filter = _FakeFilter()
        # Simulate stale HW bits being cleared.
        rx_filter.config = (1 << 6) | (1 << 7)
        tx_filter = mock.MagicMock()

        def _event_filter(cls):
            return tx_filter if cls is UniTAP.EventFilterDpTx else rx_filter

        self.mock_port_rx.event_capturer.event_filter.side_effect = (
            _event_filter
        )
        self.mock_port_tx.event_capturer.event_filter.side_effect = (
            _event_filter
        )

        req = video_pb2.StartEventCaptureRequest(
            id=FAKE_SERIAL,
            dprx_config=video_pb2.DpRxEventCaptureConfig(
                hpd_events=True,
                msa_events=True,
                vb_id_events=True,
                link_pattern_events=True,
                aux_events=True,
                sdp_events=True,
            ),
        )
        with mock.patch.object(ucd500.UniTAP, "EventSDP", ["vsc", "drm"]):
            self.server.StartEventCapture(req, self.context)
        # Every SDP type is passed so the SDP select mask is non-zero.
        self.assertEqual(rx_filter.sdp_args, (True, "vsc", "drm"))

        # MSA_CHANGE (1<<3), VBID_CHANGE (1<<4), LINK_PAT (1<<5), HPD (1<<0),
        # AUX (1<<2) must be set; MSA_HW (1<<7) & VBID_HW (1<<6) cleared.
        self.assertEqual(
            rx_filter.config,
            (1 << 0) | (1 << 2) | (1 << 3) | (1 << 4) | (1 << 5),
        )
        self.assertEqual(rx_filter.additional_filter[0].ci_control, 0x50021034)
        self.assertEqual(
            rx_filter.additional_filter[0].value,
            [0x000000FF, 0x000000FF, 0x00000000],
        )

        # Restart on the same, already patched filter (UniTAP returns the same
        # instance) with the change and link pattern events off.
        self.server.StartEventCapture(
            video_pb2.StartEventCaptureRequest(
                id=FAKE_SERIAL,
                dprx_config=video_pb2.DpRxEventCaptureConfig(hpd_events=True),
            ),
            self.context,
        )
        self.assertEqual(rx_filter.config & ((1 << 3) | (1 << 4) | (1 << 5)), 0)
        self.assertEqual(rx_filter.additional_filter[0].ci_control, 0x50021034)
        self.assertEqual(rx_filter.additional_filter[0].value, [0, 0, 0])

        # Also verify direct port_io.set fallback when additional_filter has no
        # link pattern entry.
        rx_filter.additional_filter = []
        self.mock_port_rx._Port__io.set.reset_mock()
        self.server.StartEventCapture(req, self.context)
        self.mock_port_rx._Port__io.set.assert_called_with(
            0x50021034,
            [0x000000FF, 0x000000FF, 0x00000000],
            mock.ANY,
            data_count=3,
        )

        # A restart that fails after stop() leaves capture marked inactive,
        # and a failed RX start stops the TX capture it already started.
        self.assertTrue(self.server._event_capture_active)
        self.mock_port_rx.event_capturer.start.side_effect = RuntimeError("x")
        self.mock_port_tx.event_capturer.stop.reset_mock()
        with self.assertRaises(RuntimeError):
            self.server.StartEventCapture(req, self.context)
        self.assertFalse(self.server._event_capture_active)
        self.assertEqual(self.mock_port_tx.event_capturer.stop.call_count, 2)
        self.mock_port_rx.event_capturer.start.side_effect = None

    def test_ucd500_drain_and_stop_event_capture_summary(self) -> None:
        """Verifies Ucd500Server DrainEventCapture and StopEventCapture."""
        self._open_and_set_role()

        # When capture is inactive, DrainEventCapture aborts.
        with mock.patch.object(
            self.context,
            "abort",
            side_effect=grpc.RpcError("FAILED_PRECONDITION"),
        ) as mock_abort:
            with self.assertRaises(grpc.RpcError):
                self.server.DrainEventCapture(
                    video_pb2.DrainEventCaptureRequest(id=FAKE_SERIAL),
                    self.context,
                )
        mock_abort.assert_called_once_with(
            grpc.StatusCode.FAILED_PRECONDITION, mock.ANY
        )

        self.server.StartEventCapture(
            video_pb2.StartEventCaptureRequest(id=FAKE_SERIAL), self.context
        )
        tx_ec = self.mock_port_tx.event_capturer
        rx_ec = self.mock_port_rx.event_capturer
        tx_ec.pop_all_elements_as_result_object.return_value = (
            types.SimpleNamespace(buffer=[self._make_event_packet(5)])
        )
        rx_ec.pop_all_elements_as_result_object.return_value = (
            types.SimpleNamespace(
                buffer=[self._make_event_packet(3), self._make_event_packet(11)]
            )
        )
        tx_ec.stop.reset_mock()
        rx_ec.stop.reset_mock()

        with self.assertLogs(level="WARNING") as drain_logs:
            drain_resp = self.server.DrainEventCapture(
                video_pb2.DrainEventCaptureRequest(id=FAKE_SERIAL), self.context
            )
        # MagicMock capturers lack an int event count, so the uncapped
        # fallback runs and must say so.
        self.assertTrue(any("internals" in m for m in drain_logs.output))
        self.assertEqual(drain_resp.summary.total_events, 3)
        self.assertEqual(drain_resp.summary.hpd_events, 1)
        self.assertEqual(drain_resp.summary.dp_msa_change_events, 1)
        self.assertEqual(drain_resp.summary.dp_aux_events, 1)
        # Drain must NOT stop capturers or clear _event_capture_active.
        tx_ec.stop.assert_not_called()
        rx_ec.stop.assert_not_called()
        self.assertTrue(self.server._event_capture_active)

        stop_resp = self.server.StopEventCapture(
            video_pb2.StopEventCaptureRequest(
                id=FAKE_SERIAL, generate_reports=False
            ),
            self.context,
        )
        self.assertEqual(stop_resp.summary.total_events, 3)
        self.assertFalse(self.server._event_capture_active)

    def test_ucd422_event_capture_filters_drain_and_stop(self) -> None:
        """Verifies Ucd422Server HDMI event filters, drain, and stop."""
        hdmi_server = ucd422.Ucd422Server()
        hdmi_server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        hdmi_server._port_rx = mock.MagicMock()
        port_io = mock.MagicMock()
        hdmi_server._port_rx._Port__io = port_io
        ev_filter = mock.MagicMock()
        hdmi_server._port_rx.event_capturer.event_filter.return_value = (
            ev_filter
        )

        # When capture is inactive, DrainEventCapture aborts.
        with mock.patch.object(
            self.context,
            "abort",
            side_effect=grpc.RpcError("FAILED_PRECONDITION"),
        ) as mock_abort:
            with self.assertRaises(grpc.RpcError):
                hdmi_server.DrainEventCapture(
                    video_pb2.DrainEventCaptureRequest(id=FAKE_SERIAL),
                    self.context,
                )
        mock_abort.assert_called_once_with(
            grpc.StatusCode.FAILED_PRECONDITION, mock.ANY
        )

        # Default (no hdrx_config): HPD + I2C enabled, INFO + CEC disabled.
        # Every SCDC/HDCP/InfoFrame type is selected so the masks are non-zero.
        unitap_types = mock.patch.multiple(
            ucd422.UniTAP,
            EventI2CSCDC=["scdc"],
            EventI2CHDCP=["hdcp"],
            EventInfoFrame=["avi"],
        )
        with unitap_types:
            hdmi_server.StartEventCapture(
                video_pb2.StartEventCaptureRequest(id=FAKE_SERIAL),
                self.context,
            )
        ev_filter.config_hpd_events.assert_called_with(True)
        ev_filter.config_i2c_events.assert_called_with(
            True, True, True, True, "scdc", "hdcp"
        )
        ev_filter.config_packets_events.assert_called_with(False, "avi")
        ev_filter.config_cec_events.assert_called_with(False)
        self.assertTrue(hdmi_server._event_capture_active)

        # Explicit hdrx_config overrides defaults.
        with unitap_types:
            hdmi_server.StartEventCapture(
                video_pb2.StartEventCaptureRequest(
                    id=FAKE_SERIAL,
                    hdrx_config=video_pb2.HdRxEventCaptureConfig(
                        hpd_events=True,
                        i2c_events=False,
                        info_frame_events=True,
                        cec_events=True,
                    ),
                ),
                self.context,
            )
        ev_filter.config_i2c_events.assert_called_with(
            False, False, False, False, "scdc", "hdcp"
        )
        ev_filter.config_packets_events.assert_called_with(True, "avi")
        ev_filter.config_cec_events.assert_called_with(True)

        # A restart that fails after stop() leaves capture marked inactive.
        hdmi_server._port_rx.event_capturer.start.side_effect = RuntimeError(
            "x"
        )
        with self.assertRaises(RuntimeError):
            hdmi_server.StartEventCapture(
                video_pb2.StartEventCaptureRequest(id=FAKE_SERIAL),
                self.context,
            )
        self.assertFalse(hdmi_server._event_capture_active)
        hdmi_server._port_rx.event_capturer.start.side_effect = None
        hdmi_server.StartEventCapture(
            video_pb2.StartEventCaptureRequest(id=FAKE_SERIAL), self.context
        )

        # DrainEventCapture & StopEventCapture with HTML report.
        hdmi_ec = hdmi_server._port_rx.event_capturer

        # Without reports, the summary is still returned and no HTML is made.
        no_report_res = types.SimpleNamespace(
            buffer=[self._make_event_packet(3)],
            save_to_file_all_events=mock.Mock(),
        )
        hdmi_ec.pop_all_elements_as_result_object.return_value = no_report_res
        no_report = hdmi_server.StopEventCapture(
            video_pb2.StopEventCaptureRequest(id=FAKE_SERIAL), self.context
        )
        self.assertEqual(no_report.summary.total_events, 1)
        self.assertEqual(no_report.hdrx_capture_html, b"")
        no_report_res.save_to_file_all_events.assert_not_called()
        hdmi_server._event_capture_active = True

        def _write_hdmi_html(file_format, path: str) -> None:
            del file_format
            with open(path, "wb") as f_html:
                f_html.write(b"<html>hdmi</html>")

        hdmi_ec = hdmi_server._port_rx.event_capturer
        hdmi_ec.pop_all_elements_as_result_object.return_value = (
            types.SimpleNamespace(
                buffer=[
                    self._make_event_packet(3),
                    self._make_event_packet(2),
                ],
                save_to_file_all_events=_write_hdmi_html,
            )
        )
        drain_resp = hdmi_server.DrainEventCapture(
            video_pb2.DrainEventCaptureRequest(id=FAKE_SERIAL), self.context
        )
        self.assertEqual(drain_resp.summary.hpd_events, 1)
        self.assertEqual(drain_resp.summary.hdmi_i2c_events, 1)

        hdmi_server._dev._TSIDevice__io.get_prepared_fw_info.return_value = (
            "UCD-422|SN|1.0|FE|16"
        )
        with self.assertLogs(level="INFO") as stop_logs:
            stop_resp = hdmi_server.StopEventCapture(
                video_pb2.StopEventCaptureRequest(
                    id=FAKE_SERIAL, generate_reports=True
                ),
                self.context,
            )
        self.assertEqual(stop_resp.hdrx_capture_html, b"<html>hdmi</html>")
        self.assertEqual(stop_resp.summary.total_events, 2)
        self.assertFalse(hdmi_server._event_capture_active)
        self.assertTrue(
            any("2 HDMI RX events" in msg for msg in stop_logs.output)
        )
        self.assertFalse(
            any("<html>hdmi</html>" in msg for msg in stop_logs.output)
        )

    def test_drain_event_capture_bounded_snapshot_and_shared_capturer(
        self,
    ) -> None:
        """Verifies bounded snapshot drain, cap warning, and dedupe."""
        self._open_and_set_role()
        self.server._event_capture_active = True

        def _fake_evcap(ptypes, count=None):
            # Models TSI_EVCAP_COUNT_R (0x366) and TSI_EVCAP_DATA_R (0x365).
            pending = [bytes(self._make_event_packet(p).data) for p in ptypes]

            def _get(reg, dtype, size=1):
                if reg == 0x366:
                    return (4, len(pending) if count is None else count)
                self.assertEqual(reg, 0x365)
                if dtype is None:
                    return (len(pending[0]),)
                data = pending.pop(0) if count is None else pending[0]
                self.assertEqual(size, len(data))
                # Real DeviceIO (TSIX) returns a raw c_ubyte array.
                raw = (ctypes.c_ubyte * size).from_buffer_copy(data)
                return (size, raw, size)

            return _get

        def _reads(capturer, reg):
            return [
                c for c in capturer.device.get.call_args_list if c[0][0] == reg
            ]

        # Shared underlying Capturer (as on real UCD-500): one count snapshot.
        shared_capturer = mock.MagicMock()
        shared_capturer.device.get.side_effect = _fake_evcap([3, 11, 5])
        tx_ec = self.mock_port_tx.event_capturer
        rx_ec = self.mock_port_rx.event_capturer
        tx_ec._EventCapturer__capturer = shared_capturer
        rx_ec._EventCapturer__capturer = shared_capturer
        tx_ec.pop_all_elements_as_result_object.reset_mock()
        rx_ec.pop_all_elements_as_result_object.reset_mock()

        resp = self.server.DrainEventCapture(
            video_pb2.DrainEventCaptureRequest(id=FAKE_SERIAL), self.context
        )
        self.assertEqual(resp.summary.total_events, 3)
        self.assertEqual(resp.summary.hpd_events, 1)
        self.assertEqual(len(_reads(shared_capturer, 0x366)), 1)
        tx_ec.pop_all_elements_as_result_object.assert_not_called()
        rx_ec.pop_all_elements_as_result_object.assert_not_called()

        # Zero available events returns empty without reading event data.
        shared_capturer.reset_mock()
        shared_capturer.device.get.side_effect = _fake_evcap([])
        empty_resp = self.server.DrainEventCapture(
            video_pb2.DrainEventCaptureRequest(id=FAKE_SERIAL), self.context
        )
        self.assertEqual(empty_resp.summary.total_events, 0)
        self.assertEqual(_reads(shared_capturer, 0x365), [])

        # A data read that returns 0 bytes is not counted and stops the drain.
        shared_capturer.reset_mock()
        shared_capturer.device.get.side_effect = lambda reg, dtype, size=1: (
            (4, 2)
            if reg == 0x366
            else (24,) if dtype is None else (0, (ctypes.c_ubyte * 24)())
        )
        zero_resp = self.server.DrainEventCapture(
            video_pb2.DrainEventCaptureRequest(id=FAKE_SERIAL), self.context
        )
        self.assertEqual(zero_resp.summary.total_events, 0)
        self.assertEqual(len(_reads(shared_capturer, 0x365)), 2)

        def _evcap_reads(size_res, data_res):
            return lambda reg, dtype, size=1: (
                (4, 1)
                if reg == 0x366
                else size_res if dtype is None else data_res
            )

        # A short read keeps only the rc bytes actually read.
        full = (ctypes.c_ubyte * 24).from_buffer_copy(
            bytes(self._make_event_packet(3).data)
        )
        shared_capturer.device.get.side_effect = _evcap_reads(
            (24,), (12, full, 24)
        )
        resp = self.server.DrainEventCapture(
            video_pb2.DrainEventCaptureRequest(id=FAKE_SERIAL), self.context
        )
        self.assertEqual(resp.summary.total_events, 0)

        # A 0 size peek stops without a payload read; a 1-byte payload comes
        # back as an int and is not counted (shorter than a header).
        shared_capturer.reset_mock()
        shared_capturer.device.get.side_effect = _evcap_reads((0,), None)
        resp = self.server.DrainEventCapture(
            video_pb2.DrainEventCaptureRequest(id=FAKE_SERIAL), self.context
        )
        self.assertEqual(resp.summary.total_events, 0)
        self.assertEqual(len(_reads(shared_capturer, 0x365)), 1)
        shared_capturer.device.get.side_effect = _evcap_reads((1,), (1, 0xAB))
        resp = self.server.DrainEventCapture(
            video_pb2.DrainEventCaptureRequest(id=FAKE_SERIAL), self.context
        )
        self.assertEqual(resp.summary.total_events, 0)
        drained = self.server._drain_event_capturers((rx_ec,))
        self.assertEqual([e.data for e in drained], [b"\xab"])

        # Negative TSI_RESULT codes (USB/TSI failure) raise instead of
        # reporting a clean link or zero-filled packets.
        for bad in (
            lambda reg, dtype, size=1: (-31, 0),
            _evcap_reads((-50,), None),
            _evcap_reads((24,), (-50, (ctypes.c_ubyte * 24)(), 24)),
        ):
            shared_capturer.device.get.side_effect = bad
            with self.assertRaises(RuntimeError):
                self.server.DrainEventCapture(
                    video_pb2.DrainEventCaptureRequest(id=FAKE_SERIAL),
                    self.context,
                )

        # UCD-422 caps pending count > _MAX_DRAIN_EVENTS and logs a warning.
        hdmi_server = ucd422.Ucd422Server()
        hdmi_server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        hdmi_server._port_rx = mock.MagicMock()
        hdmi_server._event_capture_active = True
        hdmi_capturer = mock.MagicMock()
        cap_limit = ucd_server.UcdServer._MAX_DRAIN_EVENTS
        hdmi_capturer.device.get.side_effect = _fake_evcap(
            [2], count=cap_limit + 50
        )
        hdmi_ec = hdmi_server._port_rx.event_capturer
        hdmi_ec._EventCapturer__capturer = hdmi_capturer
        with self.assertLogs(level="WARNING") as warn_logs:
            capped_resp = hdmi_server.DrainEventCapture(
                video_pb2.DrainEventCaptureRequest(id=FAKE_SERIAL),
                self.context,
            )
        self.assertEqual(capped_resp.summary.hdmi_i2c_events, cap_limit)
        self.assertEqual(len(_reads(hdmi_capturer, 0x365)), 2 * cap_limit)
        self.assertTrue(any("capped batch" in m for m in warn_logs.output))
        hdmi_ec.pop_all_elements_as_result_object.assert_not_called()

        # A rejected TSI_EVCAP_CTRL stop (dead tester, or a failed stop that
        # keeps events streaming) raises before the unbounded UniTAP read.
        for srv, ec, capturer in (
            (self.server, rx_ec, shared_capturer),
            (hdmi_server, hdmi_ec, hdmi_capturer),
        ):
            for rc in (-60, -31):
                capturer.device.set.reset_mock()
                capturer.device.set.return_value = rc
                ec.pop_all_elements_as_result_object.reset_mock()
                with self.assertRaises(RuntimeError):
                    srv.StopEventCapture(
                        video_pb2.StopEventCaptureRequest(id=FAKE_SERIAL),
                        self.context,
                    )
                capturer.device.set.assert_called_once_with(0x367, 0)
                ec.pop_all_elements_as_result_object.assert_not_called()

        # After a good stop, the remaining events are read whole with checked
        # reads: a USB failure before or mid-read raises instead of returning
        # an empty or truncated summary, and the events land in the
        # capturer's ResultEventObject (used for the HTML report).
        packet = bytes(self._make_event_packet(3).data)

        def _stopped_reads(count, fail_at):
            reads = iter(range(1000))

            def _get(reg, dtype, size=1):
                del size
                if reg == 0x366:
                    return count
                if dtype is None:
                    return (-60,) if next(reads) == fail_at else (24,)
                return (24, (ctypes.c_ubyte * 24).from_buffer_copy(packet), 24)

            return _get

        tx_ec._EventCapturer__capturer = shared_capturer
        for srv, ecs, capturer in (
            (self.server, (tx_ec, rx_ec), shared_capturer),
            (hdmi_server, (hdmi_ec,), hdmi_capturer),
        ):
            capturer.device.set.return_value = 4
            for count, fail_at in (((-60, 0), None), ((4, 2), 1)):
                capturer.device.get.side_effect = _stopped_reads(count, fail_at)
                with self.assertRaises(RuntimeError):
                    srv.StopEventCapture(
                        video_pb2.StopEventCaptureRequest(id=FAKE_SERIAL),
                        self.context,
                    )
            for ec in ecs:
                ec.capture_result = types.SimpleNamespace(buffer=[])
                ec.pop_all_elements_as_result_object.reset_mock()
            capturer.device.get.side_effect = _stopped_reads((4, 2), None)
            capturer.device.set.reset_mock()
            ok = srv.StopEventCapture(
                video_pb2.StopEventCaptureRequest(id=FAKE_SERIAL), self.context
            )
            self.assertEqual(ok.summary.total_events, 2)
            # A Capturer shared by TX and RX is stopped and read once, into
            # the first.
            capturer.device.set.assert_called_once_with(0x367, 0)
            self.assertEqual(len(ecs[0].capture_result.buffer), 2)
            for ec in ecs:
                ec.pop_all_elements_as_result_object.assert_not_called()

        # A failed HTML save must not leak its parsed events into the next
        # report: each stop fills a fresh ResultEventObject that shares the
        # capturer's fw_info dict, so the live FW version still lands.
        save_fails = {"next": True}

        class _FakeResultEventObject:
            """Like ResultEventObject: parses once, clears only on success."""

            def __init__(self, fw_info):
                self.buffer = []
                self.parsed = []
                self.fw_info = fw_info

            def save_to_file_all_events(self, file_format, path):
                del file_format
                if not self.parsed:
                    self.parsed = list(self.buffer)
                if save_fails["next"]:
                    save_fails["next"] = False
                    raise OSError("disk full")
                version = self.fw_info["ucd_fw_version"]
                with open(path, "wb") as f_html:
                    f_html.write(f"{len(self.parsed)} {version}".encode())
                self.parsed.clear()

        fw_info = {"ucd_fw_version": "old"}
        hdmi_ec._EventCapturer__fw_info = fw_info
        hdmi_ec.capture_result = _FakeResultEventObject(fw_info)
        hdmi_server._dev._TSIDevice__io.get_prepared_fw_info.return_value = (
            "UCD-422|SN|2.0|FE|16"
        )
        report_req = video_pb2.StopEventCaptureRequest(
            id=FAKE_SERIAL, generate_reports=True
        )
        hdmi_capturer.device.get.side_effect = _stopped_reads((4, 2), None)
        with self.assertRaises(OSError):
            hdmi_server.StopEventCapture(report_req, self.context)
        hdmi_capturer.device.get.side_effect = _stopped_reads((4, 1), None)
        report = hdmi_server.StopEventCapture(report_req, self.context)
        self.assertEqual(report.summary.total_events, 1)
        self.assertEqual(report.hdrx_capture_html, b"1 2.0")
        self.assertEqual(hdmi_ec.capture_result.buffer, [])

    def test_start_event_capture_verifies_tester_started(self) -> None:
        """Verifies StartEventCapture raises if the tester did not start."""
        self._open_and_set_role()
        hdmi_server = ucd422.Ucd422Server()
        hdmi_server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        hdmi_server._port_rx = mock.MagicMock()
        tx_ec = self.mock_port_tx.event_capturer
        rx_ec = self.mock_port_rx.event_capturer
        hdmi_ec = hdmi_server._port_rx.event_capturer

        # A rejected UCD-500 link pattern select raises before start().
        port_io = self.mock_port_rx._Port__io
        port_io.set.side_effect = lambda reg, *args, **kwargs: (
            -60 if reg == 0x50021034 else 0
        )
        with self.assertRaises(RuntimeError):
            self.server.StartEventCapture(
                video_pb2.StartEventCaptureRequest(
                    id=FAKE_SERIAL,
                    dprx_config=video_pb2.DpRxEventCaptureConfig(
                        link_pattern_events=True
                    ),
                ),
                self.context,
            )
        port_io.set.assert_any_call(
            0x50021034, mock.ANY, mock.ANY, data_count=3
        )
        tx_ec.start.assert_not_called()
        rx_ec.start.assert_not_called()
        self.assertFalse(self.server._event_capture_active)
        port_io.set.side_effect = None

        # UniTAP's configure_capturer() drops its filter write results, so
        # the same writes are repeated, checked, through each port's PortIO.
        def _filter(items, control_ci):
            ev_filter = mock.MagicMock()
            ev_filter.additional_filter = [
                types.SimpleNamespace(ci_control=ci, value=value)
                for ci, value in items
            ]
            ev_filter._control_ci = control_ci
            ev_filter.config = 0x5
            return ev_filter

        tx_filter = _filter([], 0x50022022)
        rx_filter = _filter([(0x50021027, [1, 2])], 0x50021022)
        for ec in (tx_ec, rx_ec):
            ec.event_filter.side_effect = lambda cls: (
                tx_filter if cls is UniTAP.EventFilterDpTx else rx_filter
            )
        hdmi_ec.event_filter.return_value = _filter(
            [(0x50023021, [3, 4, 5]), (0x5002301E, 7)], 0x50023023
        )
        tx_io = self.mock_port_tx._Port__io
        hdmi_io = mock.MagicMock()
        hdmi_server._port_rx._Port__io = hdmi_io
        unitap_types = mock.patch.multiple(
            ucd422.UniTAP, EventI2CSCDC=[], EventI2CHDCP=[], EventInfoFrame=[]
        )
        req = video_pb2.StartEventCaptureRequest(id=FAKE_SERIAL)
        for srv, ecs, ios, bad_ci, expected in (
            (
                self.server,
                (tx_ec, rx_ec),
                (tx_io, port_io),
                (0x50022022, 0x50021027, 0x50021022),
                (
                    (tx_io, 0x50022022, 0x5, 1),
                    (port_io, 0x50021027, [1, 2], 2),
                    (port_io, 0x50021022, mock.ANY, 1),
                ),
            ),
            (
                hdmi_server,
                (hdmi_ec,),
                (hdmi_io,),
                (0x50023021, 0x5002301E, 0x50023023),
                (
                    (hdmi_io, 0x50023021, [3, 4, 5], 3),
                    (hdmi_io, 0x5002301E, 7, 1),
                    (hdmi_io, 0x50023023, 0x5, 1),
                ),
            ),
        ):
            for ci in bad_ci:
                for io in ios:
                    io.set.side_effect = lambda reg, *args, bad=ci, **kw: (
                        -33 if reg == bad else 0
                    )
                for ec in ecs:
                    ec.start.reset_mock()
                with unitap_types, self.assertRaises(RuntimeError):
                    srv.StartEventCapture(req, self.context)
                self.assertFalse(srv._event_capture_active)
                for ec in ecs:
                    ec.start.assert_not_called()
            for io in ios:
                io.set.side_effect = None
                io.set.reset_mock()
            with unitap_types:
                srv.StartEventCapture(req, self.context)
            self.assertTrue(srv._event_capture_active)
            for io, ci, value, count in expected:
                io.set.assert_any_call(
                    ci, value, ctypes.c_uint32, data_count=count
                )

        # UniTAP's start() drops TSI errors, so TSI_EVCAP_CTRL (0x367) and
        # TSI_CAP_CONFIG (0x302) are read back, once per shared Capturer.
        shared_capturer = mock.MagicMock()
        tx_ec._EventCapturer__capturer = shared_capturer
        rx_ec._EventCapturer__capturer = shared_capturer
        hdmi_capturer = mock.MagicMock()
        hdmi_ec._EventCapturer__capturer = hdmi_capturer
        running, event_on = (4, 1), (4, 1 << 5)
        for srv, ecs, capturer in (
            (self.server, (tx_ec, rx_ec), shared_capturer),
            (hdmi_server, (hdmi_ec,), hdmi_capturer),
        ):
            for ctrl, config in (
                ((-60, 1), event_on),
                ((4, 0), event_on),
                (running, (-60, 1 << 5)),
                (running, (4, 0)),
            ):
                capturer.device.get.side_effect = (
                    lambda reg, dtype, c=ctrl, g=config: (
                        c if reg == 0x367 else g
                    )
                )
                for ec in ecs:
                    ec.stop.reset_mock()
                with unitap_types, self.assertRaises(RuntimeError):
                    srv.StartEventCapture(req, self.context)
                self.assertFalse(srv._event_capture_active)
                for ec in ecs:
                    # The restart's stop() plus the best-effort cleanup stop.
                    self.assertEqual(ec.stop.call_count, 2)
            capturer.device.get.reset_mock()
            # libTSI rejects TSI_W_CAP_COMMAND start (-39) for event-only
            # capture, so UniTAP's CaptureStatus.Unknown must not fail it.
            capturer.status = -1
            capturer.device.get.side_effect = lambda reg, dtype: (
                running if reg == 0x367 else event_on
            )
            with unitap_types:
                srv.StartEventCapture(req, self.context)
            self.assertTrue(srv._event_capture_active)
            self.assertEqual(
                [c.args[0] for c in capturer.device.get.call_args_list],
                [0x367, 0x302],
            )

    def test_ucd500_event_capture_needs_role_and_stop_reads_all(self) -> None:
        """Verifies role guards and that stop reads past the drain cap."""
        # Start/Stop before SetRoleVideoTester raise instead of AttributeError.
        no_role_server = ucd500.Ucd500Server()
        no_role_server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        no_role_server._event_capture_active = True
        for rpc, req in (
            (
                no_role_server.StartEventCapture,
                video_pb2.StartEventCaptureRequest(id=FAKE_SERIAL),
            ),
            (
                no_role_server.StopEventCapture,
                video_pb2.StopEventCaptureRequest(id=FAKE_SERIAL),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "select a role"):
                rpc(req, self.context)
        self.assertFalse(no_role_server._event_capture_active)

        # With a 1-event drain cap and 2 pending events, a drain reads 1
        # but StopEventCapture reads all of them.
        self._open_and_set_role()
        packet = bytes(self._make_event_packet(3).data)
        shared_capturer = mock.MagicMock()
        shared_capturer.device.set.return_value = 0
        shared_capturer.device.get.side_effect = lambda reg, dtype, size=1: (
            (4, 2)
            if reg == 0x366
            else (
                (len(packet),)
                if dtype is None
                else (
                    size,
                    (ctypes.c_ubyte * size).from_buffer_copy(packet),
                    size,
                )
            )
        )
        for ec in (
            self.mock_port_tx.event_capturer,
            self.mock_port_rx.event_capturer,
        ):
            ec._EventCapturer__capturer = shared_capturer
            ec.capture_result = types.SimpleNamespace(buffer=[])
        self.server._event_capture_active = True
        with mock.patch.object(ucd_server.UcdServer, "_MAX_DRAIN_EVENTS", 1):
            with self.assertLogs(level="WARNING") as drain_logs:
                drained = self.server.DrainEventCapture(
                    video_pb2.DrainEventCaptureRequest(id=FAKE_SERIAL),
                    self.context,
                )
            self.assertEqual(drained.summary.total_events, 1)
            self.assertTrue(any("capped batch" in m for m in drain_logs.output))
            with self.assertLogs(level="INFO") as stop_logs:
                stopped = self.server.StopEventCapture(
                    video_pb2.StopEventCaptureRequest(id=FAKE_SERIAL),
                    self.context,
                )
        self.assertEqual(stopped.summary.total_events, 2)
        self.assertFalse(any("capped batch" in m for m in stop_logs.output))

    def test_capture_frame_crcs_chunking_cleanup_and_guards(self) -> None:
        """Verifies 240-frame CRC chunking, MST stream select, and cleanup."""
        self._open_and_set_role()
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        caps = self.mock_port_rx.link.capabilities.link_caps_status.return_value
        caps.mst = True
        caps.mst_sink_count = 2

        port_io = self.mock_port_rx._Port__io

        def _fake_get(reg, dtype, count=1):
            del dtype
            if reg in (0x2CD, 0x2B0, 0x50021048):
                return _ucd500_rx_reply(reg, streams=2)
            self.assertEqual(reg, 0x10380)
            frames = count // 3
            raw = []
            for idx in range(frames):
                raw.extend([idx & 0xFFFF, (idx + 1) & 0xFFFF, 0xAAAA])
            return (frames * 6, raw, count)

        port_io.get.side_effect = _fake_get

        with self.assertLogs(level="INFO") as crc_logs:
            resp = self.server.CaptureFrameCrcs(
                video_pb2.CaptureFrameCrcsRequest(
                    id=FAKE_SERIAL, id_stream=1, frame_count=600
                ),
                self.context,
            )
        self.assertEqual(len(resp.crcs), 600)
        self.assertEqual(list(resp.batch_start_indices), [0, 240, 480])
        self.assertEqual(resp.crcs[0].r, 0)
        self.assertEqual(resp.crcs[0].g, 1)
        self.assertEqual(resp.crcs[0].b, 0xAAAA)
        # Concise count log only; must not dump CRC proto payload to INFO logs.
        self.assertTrue(
            any("600 frames in 3 batches" in m for m in crc_logs.output)
        )
        self.assertFalse(any("43690" in m for m in crc_logs.output))
        # Verify 600 frames chunked into 240 + 240 + 120 after 0x2CD DSC check.
        crc_reads = [
            c for c in port_io.get.call_args_list if c.args[0] == 0x10380
        ]
        self.assertEqual(
            [c.args[2] // 3 for c in crc_reads],
            [240, 240, 120],
        )
        # Verify MST stream select and TSI_W_CAP_COMMAND=2 STOP.
        self.assertEqual(
            port_io.set.call_args_list,
            [
                mock.call(0x2C3, 1, mock.ANY),
                mock.call(0x301, 2),
            ],
        )

        # Verify cleanup still runs when CRC read raises mid-capture.
        port_io.set.reset_mock()

        def _fake_get_err(reg, dtype, count=1):
            del dtype, count
            if reg in (0x2CD, 0x2B0, 0x50021048):
                return _ucd500_rx_reply(reg, streams=2)
            raise RuntimeError("USB timeout")

        port_io.get.side_effect = _fake_get_err
        with self.assertRaises(RuntimeError):
            self.server.CaptureFrameCrcs(
                video_pb2.CaptureFrameCrcsRequest(
                    id=FAKE_SERIAL, id_stream=0, frame_count=10
                ),
                self.context,
            )
        self.assertEqual(
            port_io.set.call_args_list,
            [
                mock.call(0x2C3, 0, mock.ANY),
                mock.call(0x301, 2),
            ],
        )

        self.context.abort.side_effect = grpc.RpcError("aborted")

        # UCD-422 unlatched HDMI timing fast-fails with FAILED_PRECONDITION
        # and never re-pulses HPD (a passive CRC capture must not hotplug).
        hdmi_server = ucd422.Ucd422Server()
        hdmi_server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        hdmi_server._port_rx = mock.MagicMock()
        hdmi_server._port_rx.link.status.hpd_status = True
        hdmi_server._port_rx.link.status.channel_lock = [True] * 3 + [False]
        hdmi_server._rx_relatch_armed = True
        hdmi_server._rx_relatch_since = time.monotonic() - 10
        hdmi_server._rx_relatch_seen = time.monotonic()
        hdmi_port_io = mock.MagicMock()
        hdmi_port_io.get.return_value = (13, [0] * 13, 3)
        hdmi_server._port_rx._Port__io = hdmi_port_io
        with mock.patch("ucd.ucd422.time.sleep"):
            with self.assertRaises(grpc.RpcError):
                hdmi_server.CaptureFrameCrcs(
                    video_pb2.CaptureFrameCrcsRequest(
                        id=FAKE_SERIAL, id_stream=0, frame_count=60
                    ),
                    self.context,
                )
        hdmi_server._port_rx.link.status.set_assert_state.assert_not_called()

        # Calling CaptureFrameCrcs before SetRoleVideoTester (_port_rx is None)
        # must abort with FAILED_PRECONDITION rather than AttributeError.
        for cls in (ucd500.Ucd500Server, ucd422.Ucd422Server):
            no_role_server = cls()
            no_role_server.OpenVideoTester(
                video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
            )
            self.context.abort.reset_mock()
            with self.assertRaises(grpc.RpcError):
                no_role_server.CaptureFrameCrcs(
                    video_pb2.CaptureFrameCrcsRequest(
                        id=FAKE_SERIAL, id_stream=0, frame_count=10
                    ),
                    self.context,
                )
            self.context.abort.assert_called_once_with(
                grpc.StatusCode.FAILED_PRECONDITION, mock.ANY
            )

    def test_ucd500_capture_frame_crcs_rejects_active_dsc(self) -> None:
        """Verifies Ucd500Server aborts CaptureFrameCrcs when DSC is active."""
        self._open_and_set_role()
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        caps = self.mock_port_rx.link.capabilities.link_caps_status.return_value
        caps.mst = False

        port_io = self.mock_port_rx._Port__io

        def _fake_get(reg, dtype, count=1):
            del dtype, count
            if reg == 0x2CD:
                return (4, 0x57)  # bit 1 == 1 => DSC active
            # Link, MSA and CRC reads succeed, so only the DSC guard aborts.
            return _ucd500_rx_reply(reg) or (6, [1, 2, 3], 3)

        port_io.get.side_effect = _fake_get
        self.context.abort.side_effect = grpc.RpcError("FAILED_PRECONDITION")

        with self.assertRaises(grpc.RpcError):
            self.server.CaptureFrameCrcs(
                video_pb2.CaptureFrameCrcsRequest(
                    id=FAKE_SERIAL, id_stream=0, frame_count=60
                ),
                self.context,
            )

        self.context.abort.assert_called_once()
        self.assertEqual(
            self.context.abort.call_args.args[0],
            grpc.StatusCode.FAILED_PRECONDITION,
        )
        self.assertIn("DSC", self.context.abort.call_args.args[1])
        # Only the DSC status is read; no link (0x2B0) or CRC (0x10380) read.
        self.assertEqual(
            [call.args[0] for call in port_io.get.call_args_list], [0x2CD]
        )

    def test_capture_frame_crcs_error_paths(self) -> None:
        """Verifies CaptureFrameCrcs status codes, TSI errors, short reads."""
        self._open_and_set_role()
        dp_status = self.mock_role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
        dp_status.dut_connection = "Connected"
        caps = self.mock_port_rx.link.capabilities.link_caps_status.return_value
        caps.mst = False  # One active stream.
        port_io = self.mock_port_rx._Port__io
        port_io.set.return_value = 0
        self.context.abort.side_effect = grpc.RpcError("aborted")

        def _capture(
            crc_res=(6, [1, 2, 3], 3),
            dsc_res=(4, 0x55),
            link_res=_ucd500_rx_reply(0x2B0),
            msa_res=_ucd500_rx_reply(0x50021048),
            **kwargs,
        ):
            replies = {0x2CD: dsc_res, 0x2B0: link_res, 0x50021048: msa_res}
            port_io.get.reset_mock()
            port_io.get.side_effect = lambda reg, dtype, count=1: (
                replies.get(reg, crc_res)
            )
            self.context.abort.reset_mock()
            req = {"id": FAKE_SERIAL, "id_stream": 0, "frame_count": 1}
            req.update(kwargs)
            return self.server.CaptureFrameCrcs(
                video_pb2.CaptureFrameCrcsRequest(**req), self.context
            )

        def _abort_code(**kwargs):
            with self.assertRaises(grpc.RpcError):
                _capture(**kwargs)
            return self.context.abort.call_args.args[0]

        invalid = grpc.StatusCode.INVALID_ARGUMENT
        precondition = grpc.StatusCode.FAILED_PRECONDITION
        self.assertEqual(_abort_code(frame_count=0), invalid)
        self.assertEqual(_abort_code(frame_count=3601), invalid)
        self.assertEqual(_abort_code(id_stream=-1), invalid)
        self.assertEqual(_abort_code(id_stream=1), invalid)

        dp_status.dut_connection = "No connection"  # Zero active streams.
        self.assertEqual(_abort_code(), precondition)
        dp_status.dut_connection = "Connected"

        # TSI device errors are infra failures (UNKNOWN), not an inactive DUT
        # stream, even when UniTAP's status wrappers report no connection.
        dp_status.dut_connection = "No connection"
        with self.assertRaises(RuntimeError):
            _capture(dsc_res=(-60, 0))
        self.context.abort.assert_not_called()
        dp_status.dut_connection = "Connected"

        # ...and must not read CRCs or skip the DSC hang guard.
        with self.assertRaises(RuntimeError):
            _capture(dsc_res=(-33, 0))
        self.context.abort.assert_not_called()
        self.assertNotIn(
            0x10380, [c.args[0] for c in port_io.get.call_args_list]
        )

        # No trained DP link or no active MSA on the stream (link down,
        # display off, unallocated MST stream) aborts before stream select
        # and CRC reads, which would block until timeout.
        port_io.set.reset_mock()
        for no_video in (
            {"link_res": _ucd500_rx_reply(0x2B0, ila=False)},
            {"msa_res": _ucd500_rx_reply(0x50021048, streams=0)},
            {"msa_res": _ucd500_rx_reply(0x50021048, h_active=0)},
            {"msa_res": _ucd500_rx_reply(0x50021048, v_active=0)},
        ):
            self.assertEqual(_abort_code(**no_video), precondition)
            self.assertNotIn(
                0x10380, [c.args[0] for c in port_io.get.call_args_list]
            )
        caps.mst, caps.mst_sink_count = True, 2
        self.assertEqual(_abort_code(id_stream=1), precondition)
        # rc (one 64-byte DpMsa) bounds the streams, not the buffer contents.
        two_msa = _ucd500_rx_reply(0x50021048, streams=2)[1]
        self.assertEqual(
            _abort_code(id_stream=1, msa_res=(64, two_msa, 32)), precondition
        )
        caps.mst = False
        port_io.set.assert_not_called()

        # Link and MSA TSI errors are infra failures, not an inactive stream.
        for tsi_error in (
            {"link_res": (-60, 0)},
            {"msa_res": (-60, [0] * 128, -30)},
        ):
            with self.assertRaises(RuntimeError):
                _capture(**tsi_error)
            self.context.abort.assert_not_called()
            self.assertNotIn(
                0x10380, [c.args[0] for c in port_io.get.call_args_list]
            )

        # A failed stream select raises before any CRC read.
        port_io.set.return_value = -60
        port_io.set.reset_mock()
        with self.assertRaises(RuntimeError):
            _capture()
        self.context.abort.assert_not_called()
        self.assertNotIn(
            0x10380, [c.args[0] for c in port_io.get.call_args_list]
        )
        port_io.set.assert_called_once_with(0x2C3, 0, mock.ANY)
        port_io.set.return_value = 0

        # Bad CRC reads raise instead of returning partial or empty data.
        for bad_res in (
            None,
            (6,),
            (-5, [0, 0, 0]),
            ("6", [1, 2, 3]),
            # Real PortIO.get pads raw to 3 * batch; rc counts bytes read.
            (0, [0, 0, 0], 0),
            (4, [1, 2, 3], 2),
        ):
            with self.assertRaises(RuntimeError):
                _capture(crc_res=bad_res)

        # Short FIFO reads continue and record where each batch starts.
        reads = iter([(12, [1, 2, 3] * 2 + [0] * 9, 6), (18, [4, 5, 6] * 3, 9)])
        port_io.get.reset_mock()
        port_io.get.side_effect = lambda reg, dtype, count=1: (
            _ucd500_rx_reply(reg) or next(reads)
        )
        resp = self.server.CaptureFrameCrcs(
            video_pb2.CaptureFrameCrcsRequest(
                id=FAKE_SERIAL, id_stream=0, frame_count=5
            ),
            self.context,
        )
        self.assertEqual([c.r for c in resp.crcs], [1, 1, 4, 4, 4])
        self.assertEqual(list(resp.batch_start_indices), [0, 2])
        # The DSC status (0x2CD) is read once per CaptureFrameCrcs.
        self.assertEqual(
            [c.args[0] for c in port_io.get.call_args_list].count(0x2CD), 1
        )

        # A canceled client stops the capture after the current batch.
        self.context.is_active.side_effect = [True, False]
        with self.assertRaises(RuntimeError):
            _capture(crc_res=(1440, [0] * 720, 720), frame_count=480)
        self.assertEqual(
            [c.args[0] for c in port_io.get.call_args_list].count(0x10380), 1
        )
        self.context.is_active.side_effect = None

        # UCD-422 reads CRCs once HDMI timing is latched.
        hdmi_server = ucd422.Ucd422Server()
        hdmi_server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        hdmi_server._port_rx = mock.MagicMock()
        hdmi_server._port_rx.link.status.hpd_status = True
        hdmi_port_io = mock.MagicMock()
        hdmi_port_io.get.side_effect = lambda reg, dtype, count=1: (
            (52, [2200, 1125, 1920, 1080] + [0] * 9, 13)
            if reg == hdmi_server._TSI_HDRX_VIDEO_MODE_R
            else (6, [7, 8, 9], 3)
        )
        hdmi_server._port_rx._Port__io = hdmi_port_io
        hdmi_resp = hdmi_server.CaptureFrameCrcs(
            video_pb2.CaptureFrameCrcsRequest(
                id=FAKE_SERIAL, id_stream=0, frame_count=1
            ),
            self.context,
        )
        self.assertEqual(
            (hdmi_resp.crcs[0].r, hdmi_resp.crcs[0].g, hdmi_resp.crcs[0].b),
            (7, 8, 9),
        )
        # HDMI timing (0x817) is read once per CaptureFrameCrcs.
        self.assertEqual(
            [c.args[0] for c in hdmi_port_io.get.call_args_list].count(
                hdmi_server._TSI_HDRX_VIDEO_MODE_R
            ),
            1,
        )

        # A UCD-422 TSI read failure is an infra error, not inactive video,
        # even though UniTAP's hpd_status then reads as False.
        hdmi_server._port_rx.link.status.hpd_status = False
        hdmi_port_io.get.reset_mock()
        hdmi_port_io.get.side_effect = lambda reg, dtype, count=1: (
            -60,
            [0] * 13,
            13,
        )
        self.context.abort.reset_mock()
        with mock.patch("ucd.ucd422.time.sleep"):
            with self.assertRaises(RuntimeError):
                hdmi_server.CaptureFrameCrcs(
                    video_pb2.CaptureFrameCrcsRequest(
                        id=FAKE_SERIAL, id_stream=0, frame_count=1
                    ),
                    self.context,
                )
        self.context.abort.assert_not_called()
        self.assertNotIn(
            0x10380, [c.args[0] for c in hdmi_port_io.get.call_args_list]
        )

        # Unlatched timing is re-read after a wait; a TSI failure on that
        # re-read is also an infra error, not FAILED_PRECONDITION.
        hdmi_server._port_rx.link.status.hpd_status = True
        mode_reads = iter([(52, [0] * 13, 13), (-60, [0] * 13, 13)])
        hdmi_port_io.get.reset_mock()
        hdmi_port_io.get.side_effect = lambda reg, dtype, count=1: next(
            mode_reads
        )
        self.context.abort.reset_mock()
        with mock.patch("ucd.ucd422.time.sleep") as mock_sleep:
            with self.assertRaises(RuntimeError):
                hdmi_server.CaptureFrameCrcs(
                    video_pb2.CaptureFrameCrcsRequest(
                        id=FAKE_SERIAL, id_stream=0, frame_count=1
                    ),
                    self.context,
                )
        mock_sleep.assert_called_once()
        self.context.abort.assert_not_called()
        self.assertEqual(hdmi_port_io.get.call_count, 2)

    def test_stop_event_capture_writes_fw_header_when_empty(self) -> None:
        """Empty StopEventCapture reports still write the FW HTML header."""
        self._open_and_set_role()
        tx_ec = self.mock_port_tx.event_capturer
        rx_ec = self.mock_port_rx.event_capturer
        tx_res = tx_ec.pop_all_elements_as_result_object.return_value
        rx_res = rx_ec.pop_all_elements_as_result_object.return_value
        tx_res.buffer = []
        rx_res.buffer = []
        fw_keys = (
            "bundle_version",
            "app_version",
            "frontend_version",
            "memory_size",
            "ucd_device",
        )
        # Same six keys UniTAP's EventCapturer always fills.
        tx_res._ResultEventObject__fw_info = dict.fromkeys(fw_keys, "x") | {
            "ucd_fw_version": "stale"
        }
        rx_res._ResultEventObject__fw_info = dict.fromkeys(fw_keys, "x") | {
            "ucd_fw_version": "stale"
        }
        self.mock_port_tx.event_capturer._EventCapturer__fw_info = (
            tx_res._ResultEventObject__fw_info
        )
        self.mock_port_rx.event_capturer._EventCapturer__fw_info = (
            rx_res._ResultEventObject__fw_info
        )
        self.mock_io.get_prepared_fw_info.return_value = WEDGED_PD_FW_INFO

        # Simulate UniTAP writing nothing on empty buffer.
        tx_res.save_to_file_all_events.side_effect = None
        rx_res.save_to_file_all_events.side_effect = None

        def _fake_save_html(
            path: str, events: list, fw_info: dict, long_type_string: bool
        ) -> None:
            del long_type_string
            # Real save_to_html_file str.replace()s all six keys.
            self.assertCountEqual(fw_info, (*fw_keys, "ucd_fw_version"))
            self.assertTrue(all(isinstance(v, str) for v in fw_info.values()))
            self.assertEqual(events, [])
            with open(path, "w", encoding="utf-8") as f:
                f.write(
                    f"<html>UCD FW Version: {fw_info['ucd_fw_version']}</html>"
                )

        with mock.patch.object(
            UniTAP.dev.ports.modules.capturer.event.event_utils,
            "save_to_html_file",
            side_effect=_fake_save_html,
        ) as mock_save_html:
            resp = self.server.StopEventCapture(
                video_pb2.StopEventCaptureRequest(
                    id=FAKE_SERIAL, generate_reports=True
                ),
                self.context,
            )
        mock_save_html.assert_called_once()
        self.assertIn(b"PDRX: 0.0.0, PDTX: 0.0.0", resp.dptx_capture_html)
        self.assertEqual(resp.dprx_capture_html, b"")
        rx_res.save_to_file_all_events.assert_not_called()

        # When save_to_file_all_events already wrote HTML, fallback is skipped
        # and an empty RX buffer still stays empty.
        def _write_non_empty(file_format, path: str) -> None:
            del file_format
            with open(path, "wb") as f:
                f.write(b"<html>non-empty</html>")

        tx_res.buffer = [self._make_event_packet(3)]
        tx_res.save_to_file_all_events.side_effect = _write_non_empty
        rx_res.save_to_file_all_events.side_effect = _write_non_empty
        with mock.patch.object(
            UniTAP.dev.ports.modules.capturer.event.event_utils,
            "save_to_html_file",
            side_effect=_fake_save_html,
        ) as mock_save_html:
            non_empty = self.server.StopEventCapture(
                video_pb2.StopEventCaptureRequest(
                    id=FAKE_SERIAL, generate_reports=True
                ),
                self.context,
            )
        mock_save_html.assert_not_called()
        self.assertEqual(non_empty.dptx_capture_html, b"<html>non-empty</html>")
        self.assertEqual(non_empty.dprx_capture_html, b"")

        # Same empty-buffer fallback on Ucd422Server.
        hdmi_server = ucd422.Ucd422Server()
        hdmi_server.OpenVideoTester(
            video_pb2.OpenVideoTesterRequest(id=FAKE_SERIAL), self.context
        )
        hdmi_server._port_rx = mock.MagicMock()
        hdmi_server._dev._TSIDevice__io.get_prepared_fw_info.return_value = (
            "UCD-422|SN|UF: 0.0.0, HDRX: 0.0.0|FE|16"
        )
        # Real results share the EventCapturer's fw_info dict.
        hdmi_fw = dict.fromkeys(fw_keys, "x") | {"ucd_fw_version": "old"}
        hdmi_rx_res = types.SimpleNamespace(
            buffer=[],
            save_to_file_all_events=mock.Mock(),
            _ResultEventObject__fw_info=hdmi_fw,
        )
        hdmi_ec = hdmi_server._port_rx.event_capturer
        hdmi_ec._EventCapturer__fw_info = hdmi_fw
        hdmi_ec.pop_all_elements_as_result_object.return_value = hdmi_rx_res
        with mock.patch.object(
            UniTAP.dev.ports.modules.capturer.event.event_utils,
            "save_to_html_file",
            side_effect=_fake_save_html,
        ) as mock_save_html:
            hdmi_resp = hdmi_server.StopEventCapture(
                video_pb2.StopEventCaptureRequest(
                    id=FAKE_SERIAL, generate_reports=True
                ),
                self.context,
            )
        mock_save_html.assert_called_once()
        self.assertIn(b"UF: 0.0.0, HDRX: 0.0.0", hdmi_resp.hdrx_capture_html)

        # Leftover bytes at path must not pass for a fresh empty report.
        with mock.patch.object(
            UniTAP.dev.ports.modules.capturer.event.event_utils,
            "save_to_html_file",
            side_effect=_fake_save_html,
        ) as mock_save_html:
            with ucd_server.temp_file_path(suffix=".html") as stale_path:
                with open(stale_path, "wb") as f:
                    f.write(b"<html>stale</html>")
                ucd_server.UcdServer._save_event_report_html(
                    hdmi_rx_res, stale_path
                )
                with open(stale_path, "rb") as f:
                    self.assertNotIn(b"stale", f.read())
        mock_save_html.assert_called_once()

        # A non-empty buffer whose report was not written must not be
        # replaced by a fabricated 0-event report.
        lost_res = types.SimpleNamespace(
            buffer=[self._make_event_packet(3)],
            save_to_file_all_events=mock.Mock(),
            _ResultEventObject__fw_info=hdmi_fw,
        )
        with mock.patch.object(
            UniTAP.dev.ports.modules.capturer.event.event_utils,
            "save_to_html_file",
        ) as mock_save_html:
            with ucd_server.temp_file_path(suffix=".html") as lost_path:
                with self.assertRaises(RuntimeError):
                    ucd_server.UcdServer._save_event_report_html(
                        lost_res, lost_path
                    )
        mock_save_html.assert_not_called()


if __name__ == "__main__":
    unittest.main()
