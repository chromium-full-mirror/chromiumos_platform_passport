# Copyright 2025 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Provides a gRPC server to control Unigraf UCD-500 video testing hardware.

This module implements the VideoTesterService gRPC service, allowing clients
to discover, open, close, and configure Unigraf UCD-500 series video testers
using the UniTAP library.
"""

import ctypes
import logging
import time

# pylint: disable=import-error
from chromiumos.test.lab.api.passport import (
    video_tester_service_pb2 as video_pb2,
)
import grpc
from ucd import server
import UniTAP

from utils import log_functionality


# pylint: enable=import-error


class Ucd500Server(server.UcdServer):
    """Implements the gRPC service for Unigraf UCD-500 video testers.

    This class provides DisplayPort 1.4/2.1 and USB-C DP Alt Mode link,
    event capture, and role configuration methods for UCD-500 devices.
    """

    # 16 GiB capture DDR. A wedged capturer reports 1048576 KiB while the DP RX
    # still sees live video, and every screenshot returns an empty buffer.
    _MIN_CAPTURE_MEMORY_KIB = 16 * 1024 * 1024
    _COMPLIANCE_HPD_LINK_TIMEOUT_SEC = 5.0
    _COMPLIANCE_HPD_POLL_INTERVAL_SEC = 0.1
    _TSI_DPRX_DSC_STATUS_R = 0x2CD
    _TSI_DPRX_DSC_ACTIVE_BIT = 1 << 1
    _TSI_DPRX_STREAM_SELECT = 0x2C3
    _TSI_DPRX_LINK_STATUS_FLAGS_R = 0x2B0
    _TSI_DPRX_LINK_ILA_BIT = 1 << 16
    _TSI_DPRX_MSA_INFO_R = 0x50021048
    # UniTAP's DpMsa is 64 bytes (32 uint16); h/v_active are words 6 and 7.
    _DP_MSA_WORDS = 32
    _DP_MSA_MAX_STREAMS = 4
    _TSI_DPRX_LINK_LOG_SEL = 0x50021034
    _TSI_DPRX_LOG_CTRL_MSA_CHANGE = 1 << 3
    _TSI_DPRX_LOG_CTRL_VBID_CHANGE = 1 << 4
    _TSI_DPRX_LOG_CTRL_LINK_PAT = 1 << 5
    _TSI_DPRX_LOG_CTRL_VBID_HW = 1 << 6
    _TSI_DPRX_LOG_CTRL_MSA_HW = 1 << 7
    # TPS1-4 Begin/End (word0 bits 0-7) + Idle/Active/Sleep/Standby Begin/End
    # (word1 bits 0-7).
    _LINK_PAT_TRAINING_LOSS_MASK = [0x000000FF, 0x000000FF, 0x00000000]

    @log_functionality.logger
    def __init__(self):
        super().__init__("UCD-500")
        logging.info("VideoTesterServiceServicer init done")

    @server.synchronized
    @log_functionality.logger
    def SetLinkVideoTester(self, request, context):
        """Sets advanced link parameters for a given video tester."""
        self._check_serial_active(request.id)
        caps = self._role.dprx.link.capabilities.link_caps_status()
        # DPRX can read back 0 here (e.g. after a DUT reboot), which UniTAP's
        # set() rejects. Restore the UCD-500 DP 1.4 defaults instead.
        if caps.max_lane not in (1, 2, 4):
            logging.warning(
                "Resetting read-back max_lane=%s to 4", caps.max_lane
            )
            caps.max_lane = 4
        if caps.bit_rate not in (1.62, 2.7, 5.4, 6.75, 8.1):
            logging.warning(
                "Resetting read-back bit_rate=%s to 8.1", caps.bit_rate
            )
            caps.bit_rate = 8.1

        if request.HasField("video_spec"):
            rates = []
            if video_pb2.DP_128_BITRATE_10_0 in request.dp_128_bitrates:
                rates.append(10.0)
            if video_pb2.DP_128_BITRATE_13_5 in request.dp_128_bitrates:
                rates.append(13.5)
            if video_pb2.DP_128_BITRATE_20_0 in request.dp_128_bitrates:
                rates.append(20.0)

            if not rates:
                rates = [10.0, 13.5, 20.0]

            if request.video_spec in [
                video_pb2.VIDEO_SPECIFICATION_DP_2_0,
                video_pb2.VIDEO_SPECIFICATION_DP_2_1,
            ]:
                caps.dp_128_132_bitrates = rates
            else:
                # Disable dp 2+. Ignore all rates if they were set.
                caps.dp_128_132_bitrates = []

            if request.dp_810_bitrates:
                if video_pb2.DP_810_BITRATE_8_1 in request.dp_810_bitrates:
                    caps.bit_rate = 8.1
                elif video_pb2.DP_810_BITRATE_6_75 in request.dp_810_bitrates:
                    caps.bit_rate = 6.75
                elif video_pb2.DP_810_BITRATE_5_4 in request.dp_810_bitrates:
                    caps.bit_rate = 5.4
                elif video_pb2.DP_810_BITRATE_2_7 in request.dp_810_bitrates:
                    caps.bit_rate = 2.7
                elif video_pb2.DP_810_BITRATE_1_62 in request.dp_810_bitrates:
                    caps.bit_rate = 1.62
            elif request.video_spec not in [
                video_pb2.VIDEO_SPECIFICATION_DP_2_0,
                video_pb2.VIDEO_SPECIFICATION_DP_2_1,
            ]:
                dp_1_2 = getattr(video_pb2, "VIDEO_SPECIFICATION_DP_1_2", -1)
                dp_1_1 = getattr(video_pb2, "VIDEO_SPECIFICATION_DP_1_1", -1)
                if request.video_spec == dp_1_2:
                    caps.bit_rate = 5.4
                elif request.video_spec == dp_1_1:
                    caps.bit_rate = 2.7
                else:
                    caps.bit_rate = 8.1

        if request.HasField("mst"):
            caps.mst = request.mst

        if request.HasField("mst_sink_count"):
            caps.mst_sink_count = request.mst_sink_count

        if request.HasField("max_lane"):
            caps.max_lane = request.max_lane

        if request.HasField("scrambler_seed"):
            self._role.dprx.link.scrambler_seed = request.scrambler_seed

        if request.HasField("ss_sbm"):
            caps.ss_sbm = request.ss_sbm

        if request.HasField("fec"):
            caps.fec = request.fec

        if request.HasField("tps4"):
            caps.tps4 = request.tps4

        if request.HasField("tps3"):
            caps.tps3 = request.tps3

        if request.HasField("dsc"):
            caps.dsc = request.dsc

        self._role.dprx.link.capabilities.set(caps)

        if request.HasField("max_lane"):
            self._configure_pdc_dp_alt_mode_lanes(request.max_lane)

        if request.HasField("hdcp_capable"):
            self._set_hdcp_rx_capable(request.hdcp_capable)

        return video_pb2.SetLinkVideoTesterResponse()

    def _configure_pdc_dp_alt_mode_lanes(self, max_lane: int) -> None:
        """Configures the USB-C PDC DP Alt Mode pin assignment for 2 or 4 lanes.

        When max_lane is 2, configures Type-C Pin Assignment D (2 DP lanes +
        2 USB3 SuperSpeed lanes) with Multi-Function Preferred enabled. When
        max_lane is 4, configures Pin Assignment C (4 DP lanes) with
        Multi-Function Preferred disabled.
        """
        if (
            max_lane not in (2, 4)
            or not isinstance(self._role, UniTAP.dev.UCD500.USBCSourceUSBCSink)
            or self._role.pdcrx is None
        ):
            return

        is_two_lane = max_lane == 2
        try:
            dpam = self._role.pdcrx.dp_alt_mode
            pin_caps = dpam.ufp_caps
            pin_caps.c_4_lanes = not is_two_lane
            pin_caps.d_2_lanes = True
            pin_caps.e_4_lanes = False
            # UniTAP's DPAMCaps.value() shifts dfp_assign into both the
            # DFP and UFP bitfields, so both properties must be set.
            dpam.ufp_caps = pin_caps
            dpam.dfp_caps = pin_caps
            dpam.multifunction_preferred(is_two_lane)
            if is_two_lane:
                dpam.enter_2_lane()
            else:
                dpam.enter_4_lane()
        except Exception as e:  # pylint: disable=broad-exception-caught
            logging.warning(
                "Failed to configure PDC DP Alt Mode for %d lanes: %s",
                max_lane,
                e,
            )

    @server.synchronized
    @log_functionality.logger
    def GetLinkVideoTester(self, request, context):
        """Gets the current advanced link parameters for a video tester."""
        self._check_serial_active(request.id)
        caps = self._role.dprx.link.capabilities.link_caps_status()

        link_info = video_pb2.GetLinkVideoTesterResponse()
        link_info.mst = caps.mst
        link_info.mst_sink_count = caps.mst_sink_count
        link_info.max_lane = caps.max_lane
        link_info.scrambler_seed = self._role.dprx.link.scrambler_seed
        link_info.ss_sbm = caps.ss_sbm
        link_info.fec = caps.fec
        link_info.tps4 = caps.tps4
        link_info.tps3 = caps.tps3

        if caps.dp_128_132_bitrates:
            link_info.video_spec = video_pb2.VIDEO_SPECIFICATION_DP_2_1
            if 10.0 in caps.dp_128_132_bitrates:
                link_info.dp_128_bitrates.append(video_pb2.DP_128_BITRATE_10_0)
            if 13.5 in caps.dp_128_132_bitrates:
                link_info.dp_128_bitrates.append(video_pb2.DP_128_BITRATE_13_5)
            if 20.0 in caps.dp_128_132_bitrates:
                link_info.dp_128_bitrates.append(video_pb2.DP_128_BITRATE_20_0)
        else:
            dp_1_4 = video_pb2.VIDEO_SPECIFICATION_DP_1_4
            dp_1_2 = getattr(video_pb2, "VIDEO_SPECIFICATION_DP_1_2", dp_1_4)
            dp_1_1 = getattr(video_pb2, "VIDEO_SPECIFICATION_DP_1_1", dp_1_4)
            if getattr(caps, "bit_rate", None) is not None:
                if caps.bit_rate >= 8.1:
                    link_info.video_spec = dp_1_4
                    link_info.dp_810_bitrates.append(
                        video_pb2.DP_810_BITRATE_8_1
                    )
                elif caps.bit_rate >= 6.75:
                    link_info.video_spec = dp_1_4
                    link_info.dp_810_bitrates.append(
                        video_pb2.DP_810_BITRATE_6_75
                    )
                elif caps.bit_rate >= 5.4:
                    link_info.video_spec = dp_1_2
                    link_info.dp_810_bitrates.append(
                        video_pb2.DP_810_BITRATE_5_4
                    )
                elif caps.bit_rate >= 2.7:
                    link_info.video_spec = dp_1_1
                    link_info.dp_810_bitrates.append(
                        video_pb2.DP_810_BITRATE_2_7
                    )
                elif caps.bit_rate >= 1.62:
                    link_info.video_spec = dp_1_1
                    link_info.dp_810_bitrates.append(
                        video_pb2.DP_810_BITRATE_1_62
                    )
            else:
                link_info.video_spec = dp_1_4

        link_info.dsc = caps.dsc

        return link_info

    @server.synchronized
    @log_functionality.logger
    def AttachVideoTester(self, request, context):
        """Simulates attaching or detaching a display or sink."""
        self._check_serial_active(request.id)

        if isinstance(self._role, UniTAP.dev.UCD500.USBCSourceUSBCSink):
            self._role.pdcrx.controls.attach(request.attach)
            self._role.dprx.link.set_assert_state(request.attach)
        elif hasattr(self._port_rx, "link") and hasattr(
            self._port_rx.link, "set_assert_state"
        ):
            self._port_rx.link.set_assert_state(request.attach)
        else:
            raise RuntimeError(
                f"Attach operation for role {self._role} is not implemented."
            )

        return video_pb2.AttachVideoTesterResponse()

    @server.synchronized
    @log_functionality.logger
    def HpdPulseVideoTester(self, request, context):
        """Sends an HPD (Hot Plug Detect) pulse to a video tester."""
        self._check_serial_active(request.id)

        has_duration = (
            request.HasField("pulse_duration_ms")
            and request.pulse_duration_ms > 0
        )
        duration_ms = request.pulse_duration_ms if has_duration else 500
        if (
            duration_ms >= 100
            and hasattr(self._port_rx, "link")
            and hasattr(self._port_rx.link, "set_assert_state")
        ):
            self._port_rx.link.set_assert_state(False)
            time.sleep(duration_ms / 1000.0)
            self._port_rx.link.set_assert_state(True)
        else:
            self._port_rx.link.hpd_pulse()

        return video_pb2.HpdPulseVideoTesterResponse()

    def _ensure_dp_hpd_high(self) -> None:
        """Re-asserts DP RX HPD and waits for active video if the link is down.

        UCD-500 firmware (N.3.9.40.0) pulls HPD low after each DP CTS subtest
        (while TSI_DPRX_HPD_STATUS_R still reads True, so check status.ila),
        and IRQ_HPD subtests such as 4.2.1.4 fire a short pulse without first
        asserting HPD high, turning it into a long HPD reconnect
        (b/592168321, b/592190047).
        """
        link = getattr(self._port_rx, "link", None)
        status = getattr(link, "status", None)
        if (
            link is None
            or status is None
            or not hasattr(link, "set_assert_state")
        ):
            return
        ila = getattr(status, "ila", None)
        if ila is None or ila:
            return
        logging.info(
            "DP RX link is down before compliance subtest; "
            "re-asserting HPD and waiting for active link."
        )
        link.set_assert_state(True)
        deadline = time.monotonic() + self._COMPLIANCE_HPD_LINK_TIMEOUT_SEC
        while True:
            if getattr(status, "ila", False) and self._has_active_video(status):
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(self._COMPLIANCE_HPD_POLL_INTERVAL_SEC)
        logging.warning(
            "DP RX link did not become active within %.1fs after HPD "
            "re-assert.",
            self._COMPLIANCE_HPD_LINK_TIMEOUT_SEC,
        )

    @staticmethod
    def _has_active_video(status) -> bool:
        """Returns True once stream 0 reports active video (or if N/A)."""
        stream_fn = getattr(status, "stream", None)
        if not callable(stream_fn):
            return True
        try:
            video_mode = getattr(stream_fn(0), "video_mode", None)
            timing = getattr(video_mode, "timing", None)
            hactive = getattr(timing, "hactive", None)
            return hactive is None or hactive > 0
        except Exception:  # pylint: disable=broad-except
            return False

    @log_functionality.logger
    def _get_number_of_video_streams(self):
        # When using USB-C DPAM, caps.mst_sink_count will not be zero
        # if we are in a detached state.
        if isinstance(self._role, UniTAP.dev.UCD500.USBCSourceUSBCSink):
            dut_dmap = self._role.pdcrx.dp_alt_mode.status.dut_dp_alt_mode
            dpam_status = dut_dmap.dut_connection
            if dpam_status == "No connection":
                return 0

        caps = self._port_rx.link.capabilities.link_caps_status()

        return caps.mst_sink_count if caps.mst else 1

    @server.synchronized
    @log_functionality.logger
    def StartEventCapture(self, request, context):
        """Starts the event capture with the specified filters."""
        self._check_serial_active(request.id)
        if self._port_tx is None or self._port_rx is None:
            raise RuntimeError(
                "DP ports are not initialized; select a role first."
            )

        event_config_tx = self._port_tx.event_capturer.event_filter(
            UniTAP.EventFilterDpTx
        )
        event_config_rx = self._port_rx.event_capturer.event_filter(
            UniTAP.EventFilterDpRx
        )

        event_config_rx.config_hpd_events(request.dprx_config.hpd_events)
        event_config_rx.config_aux_events(request.dprx_config.aux_events)
        # Without explicit types UniTAP writes an all-zero SDP select mask, so
        # the tester logs no SDPs.
        event_config_rx.config_sdp_events(
            request.dprx_config.sdp_events, *UniTAP.EventSDP
        )
        event_config_rx.config_aux_bw_events(request.dprx_config.aux_bw_events)

        # Use firmware change bits (MSA_CHANGE / VBID_CHANGE) rather than empty
        # HW sub-masks (MSA_HW / VBID_HW); never enable AnyVBlank.
        cfg = (
            event_config_rx.config
            if isinstance(event_config_rx.config, int)
            else 0
        )
        cfg &= ~(
            self._TSI_DPRX_LOG_CTRL_MSA_HW | self._TSI_DPRX_LOG_CTRL_VBID_HW
        )
        if request.dprx_config.msa_events:
            cfg |= self._TSI_DPRX_LOG_CTRL_MSA_CHANGE
        else:
            cfg &= ~self._TSI_DPRX_LOG_CTRL_MSA_CHANGE
        if request.dprx_config.vb_id_events:
            cfg |= self._TSI_DPRX_LOG_CTRL_VBID_CHANGE
        else:
            cfg &= ~self._TSI_DPRX_LOG_CTRL_VBID_CHANGE

        # Workaround for b/593489759: UniTAP AdditionalLinkPatternEventFilter
        # sets ci_control = TSI_DPRX_LOG_CTRL_VALUE_LINK_PAT (0x20) instead of
        # TSI_DPRX_LINK_LOG_SEL (0x50021034).
        patched_link_pat_filter = False
        additional_filters = getattr(event_config_rx, "additional_filter", None)
        if isinstance(additional_filters, list):
            for item in additional_filters:
                if (
                    getattr(item, "ci_control", None)
                    == self._TSI_DPRX_LOG_CTRL_LINK_PAT
                    or getattr(item, "ci_control", None)
                    == self._TSI_DPRX_LINK_LOG_SEL
                ):
                    item.ci_control = self._TSI_DPRX_LINK_LOG_SEL
                    item.value = (
                        list(self._LINK_PAT_TRAINING_LOSS_MASK)
                        if request.dprx_config.link_pattern_events
                        else [0, 0, 0]
                    )
                    patched_link_pat_filter = True

        if request.dprx_config.link_pattern_events:
            cfg |= self._TSI_DPRX_LOG_CTRL_LINK_PAT
        else:
            cfg &= ~self._TSI_DPRX_LOG_CTRL_LINK_PAT
        event_config_rx.config = cfg

        event_config_tx.config_hpd_events(request.dptx_config.hpd_events)
        event_config_tx.config_aux_events(request.dptx_config.aux_events)

        # Stop any capture in case they are still running; stay inactive until
        # start() succeeds, so a failed restart is visible.
        self._event_capture_active = False
        self._port_tx.event_capturer.stop()
        self._port_rx.event_capturer.stop()

        self._configure_event_capturer_checked(
            self._port_tx.event_capturer,
            event_config_tx,
            self._get_port_io(self._port_tx),
        )
        self._configure_event_capturer_checked(
            self._port_rx.event_capturer,
            event_config_rx,
            self._get_rx_port_io(),
        )

        if (
            request.dprx_config.link_pattern_events
            and not patched_link_pat_filter
        ):
            port_io = self._get_rx_port_io()
            if port_io is not None:
                rc = port_io.set(
                    self._TSI_DPRX_LINK_LOG_SEL,
                    list(self._LINK_PAT_TRAINING_LOSS_MASK),
                    ctypes.c_uint32,
                    data_count=len(self._LINK_PAT_TRAINING_LOSS_MASK),
                )
                if self._is_tsi_error(rc):
                    raise RuntimeError(
                        f"TSI_DPRX_LINK_LOG_SEL write failed ({rc})"
                    )

        self._port_tx.event_capturer.start()
        try:
            self._port_rx.event_capturer.start()
        except Exception:
            try:
                self._port_tx.event_capturer.stop()
            except Exception as e:  # pylint: disable=broad-except
                logging.warning("Failed to stop DP TX event capture: %s", e)
            raise
        self._verify_event_capture_started(
            (self._port_tx.event_capturer, self._port_rx.event_capturer)
        )
        self._event_capture_active = True

        return video_pb2.StartEventCaptureResponse()

    @server.synchronized
    @log_functionality.logger
    def DrainEventCapture(self, request, context):
        """Drains a bounded snapshot of buffered events without stopping.

        Reads at most 4,096 events per call (TX and RX share one Capturer);
        the rest stay in the tester buffer for the next drain or
        StopEventCapture. Aborts with FAILED_PRECONDITION if capture is not
        active or no role is set.
        """
        self._check_serial_active(request.id)
        if (
            not self._event_capture_active
            or self._port_tx is None
            or self._port_rx is None
        ):
            msg = "Event capture is not active"
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, msg)
            raise RuntimeError(msg)
        events = self._drain_event_capturers(
            (self._port_tx.event_capturer, self._port_rx.event_capturer)
        )
        return video_pb2.DrainEventCaptureResponse(
            summary=self._summarize_events(events)
        )

    @server.synchronized
    def StopEventCapture(self, request, context):
        """Stops the event capture and optionally gets the capture files."""
        self._check_serial_active(request.id)
        logging.info("Running StopEventCapture")

        self._event_capture_active = False
        if self._port_tx is None or self._port_rx is None:
            raise RuntimeError(
                "DP ports are not initialized; select a role first."
            )
        results = self._stop_and_pop_event_results(
            (self._port_tx.event_capturer, self._port_rx.event_capturer)
        )
        capture_result_tx = results[0]
        capture_result_rx = results[1]

        logging.info(
            "StopEventCapture results are %d %d",
            len(capture_result_tx.buffer),
            len(capture_result_rx.buffer),
        )

        summary = self._summarize_events(
            list(capture_result_tx.buffer) + list(capture_result_rx.buffer)
        )

        # Generate reports only if requested.
        if not request.generate_reports:
            return video_pb2.StopEventCaptureResponse(summary=summary)

        fw_parts = self._get_fw_info().split("|")
        if len(fw_parts) >= 3:
            for port in (self._port_tx, self._port_rx):
                self._update_event_capturer_fw_version(port, fw_parts[2])

        with server.temp_file_path(suffix=".html") as tx_path:
            self._save_event_report_html(capture_result_tx, tx_path)
            with open(tx_path, "rb") as f_tx:
                logging.info("Files were found")
                dptx_html = f_tx.read()

        # UCD-500 TX and RX share one Capturer, so capture_result_rx is empty
        # on real hardware; skip writing a duplicate header-only dprx report.
        dprx_html = b""
        if capture_result_rx.buffer:
            with server.temp_file_path(suffix=".html") as rx_path:
                self._save_event_report_html(capture_result_rx, rx_path)
                with open(rx_path, "rb") as f_rx:
                    dprx_html = f_rx.read()

        return video_pb2.StopEventCaptureResponse(
            dptx_capture_html=dptx_html,
            dprx_capture_html=dprx_html,
            summary=summary,
        )

    def _check_crc_rx_health(self, port_io) -> int:
        """Reads TSI_DPRX_DSC_STATUS_R, raising on errors; returns it."""
        # PortIO.get/set return negative TSI_RESULT codes instead of raising.
        rc, dsc_status = port_io.get(
            self._TSI_DPRX_DSC_STATUS_R, ctypes.c_uint32
        )[:2]
        if rc < 0:
            raise RuntimeError(f"TSI_DPRX_DSC_STATUS_R read failed ({rc})")
        return dsc_status

    def _prepare_crc_stream(
        self, stream_id: int, port_io, rx_health: int | None = None
    ) -> None:
        """Checks DSC, DP link and MSA, then selects the DP RX stream.

        rx_health is the TSI_DPRX_DSC_STATUS_R value _check_crc_rx_health()
        returned. Raises ValueError if DSC is active, the link is not trained
        (ILA) or stream_id has no active MSA, since TSI_VIDCAP_SIGNAL_CRC_R
        then blocks until timeout. Raises RuntimeError on TSI errors.
        """
        # TODO(b/594332091): Remove once UCD-500 firmware/libTSI fixes
        # TSI_VIDCAP_SIGNAL_CRC_R (0x10380) hanging under DSC.
        if (rx_health or 0) & self._TSI_DPRX_DSC_ACTIVE_BIT:
            raise ValueError(
                "DSC is active on DP RX; TSI_VIDCAP_SIGNAL_CRC_R hangs under"
                " DSC on UCD-500 (disable DSC via"
                " SetLinkVideoTester(dsc=False) first)"
            )
        res = port_io.get(self._TSI_DPRX_LINK_STATUS_FLAGS_R, ctypes.c_uint32)
        if not self._is_tsi_reply(res) or res[0] < 0:
            raise RuntimeError(
                f"TSI_DPRX_LINK_STATUS_FLAGS_R read failed: {res!r}"
            )
        if not res[1] & self._TSI_DPRX_LINK_ILA_BIT:
            raise ValueError("DP RX link is not trained (ILA not set)")
        res = port_io.get(
            self._TSI_DPRX_MSA_INFO_R,
            ctypes.c_uint16,
            self._DP_MSA_WORDS * self._DP_MSA_MAX_STREAMS,
        )
        if not self._is_tsi_reply(res) or res[0] < 0:
            raise RuntimeError(f"TSI_DPRX_MSA_INFO_R read failed: {res!r}")
        # rc is bytes read, one DpMsa per active stream (UniTAP's own
        # video check treats 0 as no video).
        msa = res[1]
        msa_count = min(res[0] // 2, len(msa)) // self._DP_MSA_WORDS
        if stream_id >= msa_count:
            raise ValueError(
                f"No MSA on DP RX stream {stream_id} ({msa_count} active)"
            )
        base = stream_id * self._DP_MSA_WORDS
        h_active, v_active = msa[base + 6], msa[base + 7]
        if h_active <= 0 or v_active <= 0:
            raise ValueError(
                f"DP RX stream {stream_id} MSA is {h_active}x{v_active}"
            )
        rc = port_io.set(
            self._TSI_DPRX_STREAM_SELECT, stream_id, ctypes.c_uint32
        )
        if self._is_tsi_error(rc):
            raise RuntimeError(f"TSI_DPRX_STREAM_SELECT failed ({rc})")

    def _role_set_quirks(self, role_to_set):
        self._select_role(role_to_set)
        self._port_rx = self._role.dprx
        self._port_tx = self._role.dptx
        self._dev.opf_handler = UniTAP.OpfHandlerInternal(
            port_tx=self._port_tx,
            port_rx=self._port_rx,
        )
        logging.info("Role was selected successfully.")

        if isinstance(self._role, UniTAP.dev.UCD500.USBCSourceUSBCSink):
            logging.info("Set USB-PD to UFP.")
            self._role.pdcrx.capabilities.set_initial_role(
                UniTAP.pdc.PdcDeviceRole.UFP
            )
            # Disable PR swap to avoid triggering PDC bugs; force sink role.
            self._role.pdcrx.capabilities.enable_pr_swap(False)
            self._role.pdcrx.capabilities.cc_pull_up(
                UniTAP.pdc.CCPullUp.Current_3A
            )

            self._role.pdcrx.controls.reconnect()
            time.sleep(5)

            fw_info = self._get_fw_info()
            corrupted = self._get_corrupted_fw_components(fw_info, self._role)
            if corrupted:
                logging.warning(
                    "UCD %s reported corrupted firmware %s after USB-PD"
                    " quirks; resetting corrupted PD controller in place.",
                    self._serial,
                    fw_info,
                )
                self._recover_corrupted_fw_in_place(fw_info, corrupted)
                fw_info = self._get_fw_info()
                corrupted = self._get_corrupted_fw_components(
                    fw_info, self._role
                )
                if corrupted and not self._is_benign_ux_only_corruption(
                    fw_info, self._role
                ):
                    raise RuntimeError(
                        "Corrupted UCD firmware version after USB-PD quirks:"
                        f" {fw_info}"
                    )
