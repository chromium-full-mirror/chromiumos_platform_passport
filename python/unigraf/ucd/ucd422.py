# Copyright 2025 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Provides a gRPC server to control Unigraf UCD-422 video testing hardware.

This module implements the VideoTesterService gRPC service, allowing clients
to discover, open, close, and configure Unigraf UCD-422 series video testers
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
from ucd import translate
import UniTAP

from utils import log_functionality


# pylint: enable=import-error


def _infer_hdmi_mode_from_edid(edid: bytes):
    """Infers HdmiModeRx (1.4, 2.0, or 2.1) from CTA-861 HF-VSDB."""
    for offset in range(128, len(edid) - 127, 128):
        block = edid[offset : offset + 128]
        if block[0] != 0x02:
            continue
        dtd_offset = min(block[2], 127)
        pos = 4
        while pos < dtd_offset:
            header = block[pos]
            tag = (header >> 5) & 0x07
            length = header & 0x1F
            end = pos + 1 + length
            if end > dtd_offset:
                break
            if length >= 4:
                payload = block[pos + 1 : end]
                # HF-VSDB (OUI 0xC45DD8, little-endian) or HF-SCDB (extended
                # tag 0x79) share the SCDS layout, Max_FRL_Rate in payload[6].
                if (tag == 0x03 and payload[:3] == b"\xd8\x5d\xc4") or (
                    tag == 0x07 and payload[0] == 0x79
                ):
                    max_frl_rate = (
                        (payload[6] >> 4) & 0x0F if len(payload) >= 7 else 0
                    )
                    if max_frl_rate > 0:
                        return UniTAP.HdmiModeRx.HDMI_2_1
                    return UniTAP.HdmiModeRx.HDMI_2_0
            pos = end
    return UniTAP.HdmiModeRx.HDMI_1_4


class Ucd422Server(server.UcdServer):
    """Implements the gRPC service for Unigraf UCD-422 video testers.

    This class provides methods to discover, open, close, and configure
    Unigraf UCD-422 series video testing devices. It uses the UniTAP library
    to interact with the hardware.
    """

    _TSI_HDRX_VIDEO_MODE_R = 0x817
    # Workaround for b/597755186: UniTAP StatusRx.channel_lock in HDMI_2_1
    # reads only FRL bits (13..16), missing TMDS fallback bits (4..6).
    _TSI_HDRX_LINK_STATUS_R = 0x810
    _HDMI_TMDS_LANE_LOCK_MASK = 0x70
    _HDMI_VIDEO_MODE_DWORD_COUNT = 13
    _HDMI_TIMING_RELATCH_WAIT_SEC = 0.25
    _HDMI_STREAM_ZERO_TIMING_RETRIES = 2
    _HDMI_MODE_CHANGE_SETTLE_SEC = 2.5
    # Workaround for b/586509400, see _log_and_recover_unlatched_rx().
    _RX_RELATCH_AFTER_SEC = 5.0
    # A longer gap since the HPD assert or previous stuck read (e.g. suspend)
    # restarts the window.
    _RX_RELATCH_MAX_POLL_GAP_SEC = 2 * _RX_RELATCH_AFTER_SEC
    # 1 s low left the RX stuck (b/592301384); match HpdPulseVideoTester's 3 s.
    _RX_RELATCH_HPD_LOW_SEC = 3.0

    @log_functionality.logger
    def __init__(self):
        super().__init__("UCD-422")
        self._pending_hdmi_mode = None
        self._rx_relatch_armed = False
        self._rx_relatch_since = None
        self._rx_relatch_seen = None

    @server.synchronized
    @log_functionality.logger
    def SetLinkVideoTester(self, request, context):
        """Sets advanced link parameters for a given video tester."""
        self._check_serial_active(request.id)

        if request.HasField("video_spec"):
            self._port_rx.link.status.hdmi_mode = (
                translate.GRPC_VIDEO_SPEC_TO_SDK[request.video_spec]
            )
            self._pending_hdmi_mode = None
            # The mode write cycles HPD in FW asynchronously, so arm and start
            # the window on the first stuck read instead of now.
            self._rx_relatch_armed = True
            self._rx_relatch_since = None

        if request.video_spec == video_pb2.VIDEO_SPECIFICATION_HDMI_2_1:
            if request.HasField("frl_mode"):
                self._port_rx.link.frl.frl_mode = (
                    translate.GRPC_FRL_MODE_TO_SDK[request.frl_mode]
                )

            frl_caps = UniTAP.FrlCaps()
            if request.HasField("frl_start"):
                frl_caps.frl_start = request.frl_start

            if request.HasField("frl_ready"):
                frl_caps.flt_ready = request.frl_ready

            if request.HasField("frl_max"):
                frl_caps.frl_max = request.frl_max

            if request.HasField("frl_no_timeout"):
                frl_caps.flt_no_timeout = request.frl_no_timeout

            if request.HasField("frl_check_ltp"):
                frl_caps.check_patterns = request.frl_check_ltp

            self._port_rx.link.frl.frl_caps = frl_caps
            self._port_rx.link.frl.re_train()

        return video_pb2.SetLinkVideoTesterResponse()

    @server.synchronized
    @log_functionality.logger
    def GetLinkVideoTester(self, request, context):
        """Gets the current advanced link parameters for a video tester."""
        self._check_serial_active(request.id)

        logging.info("GetLinkVideoTester")
        link_info = video_pb2.GetLinkVideoTesterResponse()
        link_info.video_spec = translate.SDK_VIDEO_SPEC_TO_RGPC[
            self._port_rx.link.status.hdmi_mode
        ]

        if link_info.video_spec == video_pb2.VIDEO_SPECIFICATION_HDMI_2_1:
            logging.info("Video spec is HDMI 2.1")

            link_info.frl_mode = translate.SDK_FRL_MODE_TO_GRPC[
                self._port_rx.link.frl.frl_mode
            ]
            frl_caps = self._port_rx.link.frl.frl_caps
            link_info.frl_start = frl_caps.frl_start
            link_info.frl_ready = frl_caps.flt_ready
            link_info.frl_max = frl_caps.frl_max
            link_info.frl_no_timeout = frl_caps.flt_no_timeout
            link_info.frl_check_ltp = frl_caps.check_patterns
        else:
            logging.info("Video spec is HDMI 1.4/2.1")
            tdms_stat = self._port_rx.link.tmds
            link_info.tdms_clock_rate = tdms_stat.clock_rate * 1024
            link_info.tdms_report_locks = tdms_stat.input_stream_lock

        # TODO(danielgeorgem@google.com): Add the information about the video
        # lanes.
        return link_info

    def _apply_pending_hdmi_mode(
        self, settle_after_change: bool = True
    ) -> None:
        """Applies queued HDMI RX mode right before asserting HPD.

        Writing TSI_HDRX_BEHAVIOR on UCD-422 triggers a ~2s firmware HPD reset
        cycle, so deferring it until Attach(True) or HpdPulse avoids spurious
        re-connects after LoadEdid + Attach(False).
        """
        target_mode = self._pending_hdmi_mode
        if target_mode is None or self._port_rx is None:
            return
        self._pending_hdmi_mode = None
        try:
            if self._port_rx.link.status.hdmi_mode == target_mode:
                return
            logging.info(
                "Setting UCD-422 HDMI RX mode to %s before HPD assert",
                target_mode,
            )
            if settle_after_change:
                self._port_rx.link.status.set_assert_state(False)
            self._port_rx.link.status.hdmi_mode = target_mode
            if settle_after_change:
                time.sleep(self._HDMI_MODE_CHANGE_SETTLE_SEC)
        except Exception as e:  # pylint: disable=broad-except
            logging.warning(
                "Failed to set UCD-422 HDMI RX mode to %s: %s",
                target_mode,
                e,
            )

    @server.synchronized
    @log_functionality.logger
    def AttachVideoTester(self, request, context):
        """Simulates attaching or detaching a display or sink."""
        self._check_serial_active(request.id)

        if request.attach:
            self._apply_pending_hdmi_mode(settle_after_change=True)
        self._port_rx.link.status.set_assert_state(request.attach)
        now = time.monotonic()
        self._rx_relatch_armed = request.attach
        self._rx_relatch_since = now if request.attach else None
        self._rx_relatch_seen = now

        return video_pb2.AttachVideoTesterResponse()

    @server.synchronized
    @log_functionality.logger
    def HpdPulseVideoTester(self, request, context):
        """Sends an HPD (Hot Plug Detect) pulse to a video tester."""
        self._check_serial_active(request.id)

        self._port_rx.link.status.set_assert_state(False)
        self._apply_pending_hdmi_mode(settle_after_change=False)
        time.sleep(3)
        self._port_rx.link.status.set_assert_state(True)
        self._rx_relatch_armed = True
        self._rx_relatch_since = self._rx_relatch_seen = time.monotonic()

        return video_pb2.HpdPulseVideoTesterResponse()

    @server.synchronized
    @log_functionality.logger
    def StartEventCapture(self, request, context):
        """Starts the HDMI RX event capture with the specified filters.

        Without hdrx_config, captures HPD and I2C events only. Stops any
        active event capture before reconfiguring the filters.
        """
        del context
        self._check_serial_active(request.id)
        if self._port_rx is None:
            raise RuntimeError(
                "HDMI RX port is not initialized; select a role first."
            )

        event_config_rx = self._port_rx.event_capturer.event_filter(
            UniTAP.EventFilterHdRx
        )
        # Default to HPD + I2C (never enable INFO by default; it spams
        # ~300+ AVI/Audio InfoFrames/sec on steady-state HDMI).
        cfg = (
            request.hdrx_config
            if request.HasField("hdrx_config")
            else video_pb2.HdRxEventCaptureConfig(
                hpd_events=True, i2c_events=True
            )
        )

        event_config_rx.config_hpd_events(cfg.hpd_events)
        # Without explicit types UniTAP writes all-zero SCDC/HDCP/InfoFrame
        # select masks, so the tester logs none of them.
        event_config_rx.config_i2c_events(
            cfg.i2c_events,
            cfg.i2c_events,
            cfg.i2c_events,
            cfg.i2c_events,
            *UniTAP.EventI2CSCDC,
            *UniTAP.EventI2CHDCP,
        )
        event_config_rx.config_packets_events(
            cfg.info_frame_events, *UniTAP.EventInfoFrame
        )
        event_config_rx.config_cec_events(cfg.cec_events)

        # Stay inactive until start() succeeds, so a failed restart is visible.
        self._event_capture_active = False
        self._port_rx.event_capturer.stop()
        self._configure_event_capturer_checked(
            self._port_rx.event_capturer,
            event_config_rx,
            self._get_rx_port_io(),
        )
        self._port_rx.event_capturer.start()
        self._verify_event_capture_started((self._port_rx.event_capturer,))
        self._event_capture_active = True

        return video_pb2.StartEventCaptureResponse()

    @server.synchronized
    @log_functionality.logger
    def DrainEventCapture(self, request, context):
        """Drains a bounded snapshot of buffered HDMI RX events.

        Reads at most 4,096 events per call; the rest stay in the tester
        buffer for the next drain or StopEventCapture. Aborts with
        FAILED_PRECONDITION if capture is not active or no role is set.
        """
        self._check_serial_active(request.id)
        if not self._event_capture_active or self._port_rx is None:
            msg = "HDMI RX event capture is not active"
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, msg)
            raise RuntimeError(msg)
        events = self._drain_event_capturers((self._port_rx.event_capturer,))
        return video_pb2.DrainEventCaptureResponse(
            summary=self._summarize_events(events)
        )

    @server.synchronized
    def StopEventCapture(self, request, context):
        """Stops HDMI RX event capture and returns summary and optional HTML."""
        del context
        self._check_serial_active(request.id)
        logging.info("Running StopEventCapture")
        self._event_capture_active = False
        if self._port_rx is None:
            raise RuntimeError(
                "HDMI RX port is not initialized; select a role first."
            )

        capture_result_rx = self._stop_and_pop_event_results(
            (self._port_rx.event_capturer,)
        )[0]
        logging.info(
            "StopEventCapture results: %d HDMI RX events",
            len(capture_result_rx.buffer),
        )
        summary = self._summarize_events(capture_result_rx.buffer)

        if not request.generate_reports:
            return video_pb2.StopEventCaptureResponse(summary=summary)

        fw_parts = self._get_fw_info().split("|")
        if len(fw_parts) >= 3:
            self._update_event_capturer_fw_version(self._port_rx, fw_parts[2])

        with server.temp_file_path(suffix=".html") as rx_path:
            capture_result_rx.save_to_file_all_events(
                file_format=UniTAP.EventFileFormat.HTML, path=rx_path
            )
            with open(rx_path, "rb") as f_rx:
                hdrx_html = f_rx.read()

        return video_pb2.StopEventCaptureResponse(
            hdrx_capture_html=hdrx_html,
            summary=summary,
        )

    @server.synchronized
    @log_functionality.logger
    def LoadEdidVideoTester(self, request, context):
        """Loads EDID data and queues matching UCD-422 HDMI RX mode."""
        resp = super().LoadEdidVideoTester(request, context)
        if resp.success and self._port_rx is not None:
            self._pending_hdmi_mode = _infer_hdmi_mode_from_edid(request.edid)
        return resp

    def _role_set_quirks(self, role_to_set):
        self._select_role(role_to_set)
        logging.info("Role was selected successfully.")
        self._port_rx = self._role.hdrx
        self._pending_hdmi_mode = None
        self._rx_relatch_armed = False
        self._rx_relatch_since = None

    def _has_latched_hdmi_timing(
        self, port_io, raise_on_tsi_error: bool = False
    ) -> bool:
        """Checks TSI_HDRX_VIDEO_MODE_R for non-zero active timing.

        Unlatched 0x0 timing still returns rc > 0; rc < 0 is a USB/TSI
        failure, raised as RuntimeError if raise_on_tsi_error.
        """
        if port_io is None:
            return True
        res = port_io.get(
            self._TSI_HDRX_VIDEO_MODE_R,
            ctypes.c_uint32,
            self._HDMI_VIDEO_MODE_DWORD_COUNT,
        )
        if not self._is_tsi_reply(res):
            return True
        if res[0] < 0:
            if raise_on_tsi_error:
                raise RuntimeError(
                    f"TSI_HDRX_VIDEO_MODE_R read failed ({res[0]})"
                )
            return False
        dwords = res[1]
        if not isinstance(dwords, (list, tuple)) or len(dwords) < 4:
            return True
        # HdmiVideoMode layout: [h_total, v_total, h_active, v_active, ...]
        return dwords[2] > 0 and dwords[3] > 0

    def _log_and_recover_unlatched_rx(self, recover_hpd: bool, port_io) -> None:
        """Logs RX link state on 0x0 timing and re-pulses HPD if stuck.

        WORKAROUND (remove once b/586509400 is fixed in UCD-422 FW):
        in ~5% of HPD asserts (and after source re-training without an HPD
        assert, e.g. on resume) the RX locks all TMDS lanes with zero errors
        (the source is driving valid video) but TSI_HDRX_VIDEO_MODE_R never
        latches until the next HPD cycle. If that persists for
        _RX_RELATCH_AFTER_SEC after an HPD assert, or after the first locked
        stuck read since timing last latched (or after a gap longer than
        _RX_RELATCH_MAX_POLL_GAP_SEC since the HPD assert or previous stuck
        read, e.g. suspend), pulse HPD once so the source re-trains. Lanes
        unlocked or HPD low means no valid source signal, so we do not pulse
        then, the stuck episode ends, and real source/DUT failures still
        surface. In HDMI_2_1 mode, falls back to raw TMDS lock bits (4..6)
        for b/597755186.
        """
        try:
            status = self._port_rx.link.status
            hpd = status.hpd_status
            hdmi_mode = status.hdmi_mode
            lanes = status.channel_lock
            logging.warning(
                "UCD-422 RX timing 0x0: hpd=%s mode=%s lane_lock=%s err=%s",
                hpd,
                hdmi_mode,
                lanes,
                status.error_counters,
            )
            lanes_locked = len(lanes) >= 3 and all(lanes[:3])
            if (
                hpd
                and not lanes_locked
                and hdmi_mode == UniTAP.HdmiModeRx.HDMI_2_1
            ):
                lanes_locked = self._has_locked_tmds_lanes(port_io)
            stuck = False
            if not (hpd and lanes_locked):
                self._rx_relatch_since = None  # No source signal: episode over.
            elif self._rx_relatch_armed:
                now = time.monotonic()
                if (
                    self._rx_relatch_since is None
                    or now - self._rx_relatch_seen
                    > self._RX_RELATCH_MAX_POLL_GAP_SEC
                ):
                    self._rx_relatch_since = now  # First (or unwatched) read.
                self._rx_relatch_seen = now
                stuck = (
                    now - self._rx_relatch_since >= self._RX_RELATCH_AFTER_SEC
                )
        except Exception as e:  # pylint: disable=broad-except
            logging.warning("Failed to read UCD-422 RX link state: %s", e)
            return
        if not stuck or not recover_hpd:
            return
        logging.warning(
            "UCD-422 RX TMDS locked but timing not latched; re-pulsing "
            "HPD once (workaround for b/586509400)"
        )
        self._rx_relatch_armed = False  # One pulse per stuck episode.
        self._rx_relatch_since = None
        # Callers expect only ValueError("not available") from here.
        try:
            try:
                status.set_assert_state(False)
                time.sleep(self._RX_RELATCH_HPD_LOW_SEC)
            finally:
                status.set_assert_state(True)  # Never leave HPD low.
        except Exception as e:  # pylint: disable=broad-except
            logging.warning("UCD-422 HPD re-pulse failed: %s", e)

    def _has_locked_tmds_lanes(self, port_io) -> bool:
        """True if raw TSI_HDRX_LINK_STATUS_R has TMDS lanes 0-2 locked.

        Logs the raw 0x810 reply on every fallback read for triage. Returns
        False if the TSI read fails or returns a non-int (b/597755186).
        """
        res = port_io.get(self._TSI_HDRX_LINK_STATUS_R, ctypes.c_uint32)
        mask = self._HDMI_TMDS_LANE_LOCK_MASK
        valid = (
            self._is_tsi_reply(res)
            and res[0] >= 0
            and isinstance(res[1], int)
            and not isinstance(res[1], bool)
        )
        locked = valid and res[1] & mask == mask
        raw_str = f"{res[1]:#x}" if valid else repr(res)
        logging.warning(
            "UCD-422 HDMI_2_1 raw 0x810 link_status=%s tmds_locked=%s",
            raw_str,
            locked,
        )
        return locked

    def _has_zero_stream_timing(self, stream) -> bool:
        """Returns True if the stream reports non-positive active timing."""
        timing = getattr(getattr(stream, "video_mode", None), "timing", None)
        return self._is_non_positive_number(
            getattr(timing, "hactive", None), 1
        ) or self._is_non_positive_number(getattr(timing, "vactive", None), 1)

    def _read_stream_status_once(self, stream_id: int, port_io):
        """Calls StatusRx.stream(), then stops the live capture it starts."""
        try:
            return super()._read_stream_status(stream_id)
        finally:
            try:
                if port_io is not None:
                    port_io.set(self._TSI_W_CAP_COMMAND, self._TSI_CAP_CMD_STOP)
            except Exception as e:  # pylint: disable=broad-except
                logging.warning(
                    "Failed to stop live capture after stream status: %s", e
                )

    def _check_crc_rx_health(self, port_io) -> bool:
        """Returns whether HDMI timing is latched, raising on TSI errors."""
        return self._has_latched_hdmi_timing(port_io, raise_on_tsi_error=True)

    def _prepare_crc_stream(
        self,
        stream_id: int,
        port_io,
        rx_health: bool | None = None,
        recover_hpd: bool = False,
    ) -> None:
        """Guards against unlatched HDMI timing that would stall CRC reads.

        CaptureFrameCrcs is passive, so only _read_stream_status may re-pulse
        HPD; a pulse there would inject a hotplug into the measurement. The
        CRC path also raises TSI read failures as RuntimeError (infra error)
        instead of reporting them as unavailable video.
        """
        del stream_id
        strict = not recover_hpd
        latched = (
            self._has_latched_hdmi_timing(port_io, strict)
            if rx_health is None
            else rx_health
        )
        if not latched:
            time.sleep(self._HDMI_TIMING_RELATCH_WAIT_SEC)
            if not self._has_latched_hdmi_timing(port_io, strict):
                self._log_and_recover_unlatched_rx(recover_hpd, port_io)
                raise ValueError("Video is not available.")
        # Latched: re-arm for the next stuck episode; resume re-trains TMDS
        # without an HPD assert (b/597615517).
        self._rx_relatch_armed = True
        self._rx_relatch_since = None

    def _read_stream_status(self, stream_id: int):
        # StatusRx.__check_video() checks `result > 0` on TSI_HDRX_VIDEO_MODE_R,
        # which libTSI sets to 13 even when h_active/v_active are 0. Calling
        # StatusRx.stream() on 0x0 then reads TSI_VIDCAP_SIGNAL_CRC_R, starting
        # live capture on an unlatched stream and stalling 10s in bulk timeouts.
        port_io = self._get_rx_port_io()
        self._prepare_crc_stream(stream_id, port_io, recover_hpd=True)
        # Workaround for b/586509400 / b/592299690: on 4K60,
        # TSI_HDRX_VIDEO_MODE_R can briefly drop to 0x0 during
        # StatusRx.stream()'s 1 s sleep while TMDS stays locked with zero
        # errors, then re-latch during the CRC read. Re-read only when timing
        # is already latched again so real signal drops still surface.
        for attempt in range(1, self._HDMI_STREAM_ZERO_TIMING_RETRIES + 1):
            stream = self._read_stream_status_once(stream_id, port_io)
            if (
                port_io is None
                or not self._has_zero_stream_timing(stream)
                or not self._has_latched_hdmi_timing(port_io)
            ):
                return stream
            logging.warning(
                "UCD-422 StatusRx.stream(%d) returned 0x0 timing while RX"
                " timing is latched again (crc=%s); retrying (%d/%d)",
                stream_id,
                getattr(stream, "crc", None),
                attempt,
                self._HDMI_STREAM_ZERO_TIMING_RETRIES,
            )
        return self._read_stream_status_once(stream_id, port_io)

    def _start_live_capture(self, capturer, *, stream_number: int) -> None:
        # UniTAP 3.12 dropped stream_number from the HDMI capturer's start();
        # HDMI RX has a single stream.
        del stream_number
        capturer.start(frames_count=0)

    @log_functionality.logger
    def _get_number_of_video_streams(self):
        if self._port_rx.link.status.hpd_status:
            return 1
        self._rx_relatch_since = None  # HPD low ends the stuck episode.
        return 0
