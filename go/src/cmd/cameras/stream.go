// Copyright 2026 The ChromiumOS Authors
// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

package cameras

import (
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"time"

	"github.com/spf13/cobra"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/durationpb"

	"go.chromium.org/chromiumos/config/go/test/lab/api/passport"
)

type streamCmd struct {
	portArg                     int
	camera, outDir              string
	duration                    time.Duration
	exposure, width, height, wb int32
}

// Stream returns the cobra command for streaming live JPEG frames.
func Stream() *cobra.Command {
	c := &streamCmd{}
	cmd := &cobra.Command{
		Use:   "stream",
		Short: "Command to stream live JPEG frames from a camera found by the PassPort service",
		RunE:  c.run,
		Args:  cobra.NoArgs,
	}
	f := cmd.Flags()
	f.IntVar(&c.portArg, "port", 8300, "The port to start the service listening on.")
	f.StringVar(&c.camera, "camera", "", "The camera to stream video from.")
	cmd.MarkFlagRequired("camera")
	f.DurationVar(&c.duration, "duration", 0, "Maximum stream duration, e.g. 2h. 0 uses the server maximum.")
	f.Int32Var(&c.exposure, "exposure", 0, "Exposure time in microseconds.")
	f.Int32Var(&c.width, "width", 0, "Video width in pixels.")
	f.Int32Var(&c.height, "height", 0, "Video height in pixels.")
	f.Int32Var(&c.wb, "white-balance", 0, "White balance temperature in Kelvin.")
	f.StringVar(&c.outDir, "out-dir", "", "Optional directory to write each frame to as <index>.jpg.")
	return cmd
}

func (c *streamCmd) run(cmd *cobra.Command, _ []string) error {
	conn, err := grpc.Dial(fmt.Sprintf("0.0.0.0:%d", c.portArg), grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		return fmt.Errorf("failed to connect to service: %w", err)
	}
	defer conn.Close()
	req := &passport.StreamVideoRequest{
		DeviceId:                c.camera,
		ExposureMicroseconds:    c.exposure,
		Width:                   c.width,
		Height:                  c.height,
		WhiteBalanceTemperature: c.wb,
	}
	if c.duration != 0 {
		req.MaxDuration = durationpb.New(c.duration)
	}
	slog.Info("Streaming camera", "camera", c.camera, "duration", c.duration)
	stream, err := passport.NewCameraServiceClient(conn).StreamVideo(cmd.Context(), req)
	if err != nil {
		return fmt.Errorf("failed to start video stream: %w", err)
	}
	var received uint64
	defer func() {
		if received > 0 {
			slog.Info("Stream ended", "frames_received", received)
		}
	}()
	for {
		resp, err := stream.Recv()
		if err == io.EOF || (status.Code(err) == codes.Canceled && cmd.Context().Err() != nil) {
			return nil
		}
		if err != nil {
			return fmt.Errorf("error receiving video stream: %w", err)
		}
		idx := received
		received++
		if c.outDir != "" {
			if idx == 0 {
				if err := os.MkdirAll(c.outDir, 0755); err != nil {
					return fmt.Errorf("failed to create output directory %q: %w", c.outDir, err)
				}
			}
			path := filepath.Join(c.outDir, fmt.Sprintf("%d.jpg", idx))
			if err := os.WriteFile(path, resp.GetFrame(), 0644); err != nil {
				return fmt.Errorf("failed to write frame %q: %w", path, err)
			}
		}
	}
}
