// Copyright 2024 The ChromiumOS Authors
// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

package server

import (
	"context"
	"fmt"
	"sync"
	"testing"
	"time"

	"go.chromium.org/chromiumos/config/go/test/lab/api/passport"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/durationpb"
)

type mockCaptureVideoServer struct {
	grpc.ServerStream
	ctx context.Context
}

func (m *mockCaptureVideoServer) Send(*passport.CaptureVideoResponse) error {
	return nil
}

func (m *mockCaptureVideoServer) Context() context.Context {
	if m.ctx != nil {
		return m.ctx
	}
	return context.Background()
}

func (m *mockCaptureVideoServer) SetHeader(metadata.MD) error {
	return nil
}

func (m *mockCaptureVideoServer) SendHeader(metadata.MD) error {
	return nil
}

func (m *mockCaptureVideoServer) SetTrailer(metadata.MD) {
}

func (m *mockCaptureVideoServer) SendMsg(interface{}) error {
	return nil
}

func (m *mockCaptureVideoServer) RecvMsg(interface{}) error {
	return nil
}

type mockStreamVideoServer struct {
	passport.CameraService_StreamVideoServer
	ctx context.Context
}

func (m *mockStreamVideoServer) Context() context.Context {
	if m.ctx != nil {
		return m.ctx
	}
	return context.Background()
}

type getCamerasFunc func(ctx context.Context, req *passport.GetCamerasRequest) (*passport.GetCamerasResponse, error)
type getAvgPixelFunc func(ctx context.Context, req *passport.GetAveragePixelRequest) (*passport.GetAveragePixelResponse, error)
type analyzeImageHSVFunc func(ctx context.Context, req *passport.AnalyzeHSVRequest) (*passport.AnalyzeHSVResponse, error)
type captureVideoFunc func(req *passport.CaptureVideoRequest, stream passport.CameraService_CaptureVideoServer) error
type streamVideoFunc func(*passport.StreamVideoRequest, passport.CameraService_StreamVideoServer) error

// mockCameraPlugin is mock camera plugin.
type mockCameraPlugin struct {
	passport.UnimplementedCameraServiceServer
	getCameras      getCamerasFunc
	getAvgPixel     getAvgPixelFunc
	analyzeImageHSV analyzeImageHSVFunc
	captureVideo    captureVideoFunc
	streamVideo     streamVideoFunc
}

func (m *mockCameraPlugin) GetCameras(ctx context.Context, req *passport.GetCamerasRequest) (*passport.GetCamerasResponse, error) {
	if m.getCameras != nil {
		return m.getCameras(ctx, req)
	}
	return &passport.GetCamerasResponse{}, nil
}

func (m *mockCameraPlugin) GetAveragePixel(ctx context.Context, req *passport.GetAveragePixelRequest) (*passport.GetAveragePixelResponse, error) {
	if m.getAvgPixel != nil {
		return m.getAvgPixel(ctx, req)
	}
	return &passport.GetAveragePixelResponse{}, nil
}

func (m *mockCameraPlugin) AnalyzeImageHSV(ctx context.Context, req *passport.AnalyzeHSVRequest) (*passport.AnalyzeHSVResponse, error) {
	if m.analyzeImageHSV != nil {
		return m.analyzeImageHSV(ctx, req)
	}
	return &passport.AnalyzeHSVResponse{}, nil
}

func (m *mockCameraPlugin) CaptureVideo(req *passport.CaptureVideoRequest, stream passport.CameraService_CaptureVideoServer) error {
	if m.captureVideo != nil {
		return m.captureVideo(req, stream)
	}
	return nil
}

func (m *mockCameraPlugin) StreamVideo(req *passport.StreamVideoRequest, stream passport.CameraService_StreamVideoServer) error {
	if m.streamVideo != nil {
		return m.streamVideo(req, stream)
	}
	return nil
}

func (m *mockCameraPlugin) Name() string {
	return "mock_camera_plugin"
}

func replyWithCameras(cameras ...string) getCamerasFunc {
	resp := &passport.GetCamerasResponse{}
	for _, c := range cameras {
		resp.Cameras = append(resp.Cameras, &passport.Camera{Id: c})
	}

	return func(context.Context, *passport.GetCamerasRequest) (*passport.GetCamerasResponse, error) {
		return resp, nil
	}
}

// TestGetCameras tests GetCameras API on cameraServiceServicer.
func TestGetCamera(t *testing.T) {
	tests := []struct {
		name     string
		plugins  []CameraPlugin
		expected []string
		wantErr  bool
	}{
		{
			name: "Empty",
		},
		{
			name: "HappyPath",
			plugins: []CameraPlugin{
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera1", "camera2", "camera3"),
				},
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera4"),
				},
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera5"),
				},
				&mockCameraPlugin{},
			},
			expected: []string{"camera1", "camera2", "camera3", "camera4", "camera5"},
		},
		{
			name: "NoCameras",
			plugins: []CameraPlugin{
				&mockCameraPlugin{},
				&mockCameraPlugin{},
			},
			expected: nil,
		},
		{
			name: "DuplicateName",
			plugins: []CameraPlugin{
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera1"),
				},
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera1"),
				},
			},
			wantErr: true,
		},
		{
			name: "EmptyName",
			plugins: []CameraPlugin{
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera1", ""),
				},
			},
			wantErr: true,
		},
		{
			name: "PluginError",
			plugins: []CameraPlugin{
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera1"),
				},
				&mockCameraPlugin{
					getCameras: func(context.Context, *passport.GetCamerasRequest) (*passport.GetCamerasResponse, error) {
						return nil, fmt.Errorf("Test Error")
					},
				},
			},
			wantErr: true,
		},
	}

	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			expectedCameras := make(map[string]bool)
			service := &cameraServiceServer{
				cameraMap: make(map[string]CameraPlugin),
				plugins:   test.plugins,
			}
			for _, c := range test.expected {
				expectedCameras[c] = true
			}

			resp, err := service.GetCameras(context.Background(), &passport.GetCamerasRequest{})
			for _, c := range resp.GetCameras() {
				if !expectedCameras[c.GetId()] {
					t.Errorf("unexpected camera: %q, want %v, got %v", c.GetId(), test.expected, resp.GetCameras())
				}
				delete(expectedCameras, c.GetId())
			}
			if (err != nil) != test.wantErr {
				t.Errorf("error = %v, wantErr %v", err, test.wantErr)
			}
		})
	}
}

// TestGetAveragePixel tests GetAveragePixel API on cameraServiceServicer.
func TestGetAveragePixel(t *testing.T) {
	tests := []struct {
		name    string
		plugins []CameraPlugin
		request *passport.GetAveragePixelRequest
		wantErr bool
	}{
		{
			name: "Empty",
			request: &passport.GetAveragePixelRequest{
				DeviceId: "camera4",
			},
			wantErr: true,
		},
		{
			name: "HappyPath",
			plugins: []CameraPlugin{
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera1", "camera2", "camera3"),
				},
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera4"),
				},
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera5"),
				},
				&mockCameraPlugin{},
			},
			request: &passport.GetAveragePixelRequest{
				DeviceId: "camera4",
			},
		},
		{
			name: "UnknownCamera",
			plugins: []CameraPlugin{
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera1", "camera2", "camera3"),
				},
			},
			request: &passport.GetAveragePixelRequest{
				DeviceId: "camera4",
			},
			wantErr: true,
		},
		{
			name: "PluginError",
			plugins: []CameraPlugin{
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera1"),
				},
				&mockCameraPlugin{
					getAvgPixel: func(context.Context, *passport.GetAveragePixelRequest) (*passport.GetAveragePixelResponse, error) {
						return nil, fmt.Errorf("Test Error")
					},
				},
			},
			wantErr: true,
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			service := &cameraServiceServer{
				cameraMap: make(map[string]CameraPlugin),
				plugins:   test.plugins,
			}
			_, err := service.GetAveragePixel(context.Background(), test.request)
			if (err != nil) != test.wantErr {
				t.Errorf("error = %v, wantErr %v", err, test.wantErr)
			}
		})
	}
}

func TestAnalyzeImageHSV(t *testing.T) {
	tests := []struct {
		name    string
		plugins []CameraPlugin
		request *passport.AnalyzeHSVRequest
		wantErr bool
	}{
		{
			name: "Empty",
			request: &passport.AnalyzeHSVRequest{
				DeviceId: "camera4",
			},
			wantErr: true,
		},
		{
			name: "HappyPath",
			plugins: []CameraPlugin{
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera1", "camera2", "camera3"),
				},
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera4"),
				},
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera5"),
				},
				&mockCameraPlugin{},
			},
			request: &passport.AnalyzeHSVRequest{
				DeviceId: "camera4",
			},
		},
		{
			name: "UnknownCamera",
			plugins: []CameraPlugin{
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera1", "camera2", "camera3"),
				},
			},
			request: &passport.AnalyzeHSVRequest{
				DeviceId: "camera4",
			},
			wantErr: true,
		},
		{
			name: "PluginError",
			plugins: []CameraPlugin{
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera1"),
				},
				&mockCameraPlugin{
					analyzeImageHSV: func(context.Context, *passport.AnalyzeHSVRequest) (*passport.AnalyzeHSVResponse, error) {
						return nil, fmt.Errorf("Test Error")
					},
				},
			},
			wantErr: true,
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			service := &cameraServiceServer{
				cameraMap: make(map[string]CameraPlugin),
				plugins:   test.plugins,
			}
			_, err := service.AnalyzeImageHSV(context.Background(), test.request)
			if (err != nil) != test.wantErr {
				t.Errorf("error = %v, wantErr %v", err, test.wantErr)
			}
		})
	}
}

func TestCaptureVideo(t *testing.T) {
	tests := []struct {
		name    string
		plugins []CameraPlugin
		request *passport.CaptureVideoRequest
		wantErr bool
	}{
		{
			name: "NoDeviceIds",
			request: &passport.CaptureVideoRequest{
				DeviceIds: []string{},
			},
			wantErr: true,
		},
		{
			name: "Empty",
			request: &passport.CaptureVideoRequest{
				DeviceIds: []string{"camera4"},
			},
			wantErr: true,
		},
		{
			name: "HappyPath",
			plugins: []CameraPlugin{
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera1", "camera2", "camera3"),
				},
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera4"),
				},
			},
			request: &passport.CaptureVideoRequest{
				DeviceIds:       []string{"camera4"},
				DurationSeconds: 2,
			},
		},
		{
			name: "UnknownCamera",
			plugins: []CameraPlugin{
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera1"),
				},
			},
			request: &passport.CaptureVideoRequest{
				DeviceIds: []string{"camera4"},
			},
			wantErr: true,
		},
		{
			name: "PluginError",
			plugins: []CameraPlugin{
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera1"),
					captureVideo: func(req *passport.CaptureVideoRequest, stream passport.CameraService_CaptureVideoServer) error {
						return fmt.Errorf("Test Error")
					},
				},
			},
			request: &passport.CaptureVideoRequest{
				DeviceIds: []string{"camera1"},
			},
			wantErr: true,
		},
		{
			name: "MismatchedPlugins",
			plugins: []CameraPlugin{
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera1"),
				},
				&mockCameraPlugin{
					getCameras: replyWithCameras("camera2"),
				},
			},
			request: &passport.CaptureVideoRequest{
				DeviceIds: []string{"camera1", "camera2"},
			},
			wantErr: true,
		},
		{
			name: "TooManyCameras",
			plugins: []CameraPlugin{
				&mockCameraPlugin{
					getCameras: replyWithCameras("c1", "c2", "c3", "c4", "c5"),
				},
			},
			request: &passport.CaptureVideoRequest{
				DeviceIds: []string{"c1", "c2", "c3", "c4", "c5"},
			},
			wantErr: true,
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			service := &cameraServiceServer{
				cameraMap: make(map[string]CameraPlugin),
				plugins:   test.plugins,
			}
			err := service.CaptureVideo(test.request, &mockCaptureVideoServer{})
			if (err != nil) != test.wantErr {
				t.Errorf("error = %v, wantErr %v", err, test.wantErr)
			}
		})
	}
}

func TestStreamVideo(t *testing.T) {
	busyErr := status.Error(codes.FailedPrecondition, "camera busy")
	tests := []struct {
		name         string
		req          *passport.StreamVideoRequest
		pluginErr    error
		wantCode     codes.Code
		wantDelegate bool
	}{
		{name: "EmptyDeviceId", req: &passport.StreamVideoRequest{}, wantCode: codes.InvalidArgument},
		{name: "MaxDurationTooLong", req: &passport.StreamVideoRequest{DeviceId: "camera1", MaxDuration: durationpb.New(MaxStreamDuration + time.Nanosecond)}, wantCode: codes.InvalidArgument},
		{name: "MaxDurationNegative", req: &passport.StreamVideoRequest{DeviceId: "camera1", MaxDuration: durationpb.New(-time.Second)}, wantCode: codes.InvalidArgument},
		{name: "MaxDurationAtLimit", req: &passport.StreamVideoRequest{DeviceId: "camera1", MaxDuration: durationpb.New(MaxStreamDuration)}, wantCode: codes.OK, wantDelegate: true},
		{name: "UnknownCamera", req: &passport.StreamVideoRequest{DeviceId: "camera4"}, wantCode: codes.Unknown},
		{name: "PluginError", req: &passport.StreamVideoRequest{DeviceId: "camera1"}, pluginErr: busyErr, wantCode: codes.FailedPrecondition, wantDelegate: true},
		{name: "HappyPath", req: &passport.StreamVideoRequest{DeviceId: "camera1", MaxDuration: durationpb.New(time.Minute), Width: 1280, Height: 720}, wantCode: codes.OK, wantDelegate: true},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			var gotReq *passport.StreamVideoRequest
			var gotStream passport.CameraService_StreamVideoServer
			service := &cameraServiceServer{
				cameraMap: make(map[string]CameraPlugin),
				plugins: []CameraPlugin{&mockCameraPlugin{
					getCameras: replyWithCameras("camera1"),
					streamVideo: func(req *passport.StreamVideoRequest, stream passport.CameraService_StreamVideoServer) error {
						gotReq = req
						gotStream = stream
						return tc.pluginErr
					},
				}},
			}
			stream := &mockStreamVideoServer{ctx: t.Context()}
			if err := service.StreamVideo(tc.req, stream); status.Code(err) != tc.wantCode {
				t.Errorf("service.StreamVideo(%v) = %v, want %v (err = %v)", tc.req, status.Code(err), tc.wantCode, err)
			}
			if (gotReq == tc.req) != tc.wantDelegate {
				t.Errorf("service.StreamVideo(%v) delegated = %v (gotReq = %v), want %v", tc.req, gotReq == tc.req, gotReq, tc.wantDelegate)
			}
			if tc.wantDelegate && gotStream != stream {
				t.Errorf("service.StreamVideo(%v) forwarded stream = %v, want %v", tc.req, gotStream, stream)
			}
		})
	}
}

func TestStreamVideoConcurrentGetCameras(t *testing.T) {
	service := &cameraServiceServer{
		cameraMap: make(map[string]CameraPlugin),
		plugins: []CameraPlugin{&mockCameraPlugin{
			getCameras: replyWithCameras("camera1"),
		}},
	}

	const workers = 4
	const iterations = 50
	var wg sync.WaitGroup
	for range workers {
		wg.Add(2)
		go func() {
			defer wg.Done()
			for range iterations {
				if _, err := service.GetCameras(t.Context(), &passport.GetCamerasRequest{}); err != nil {
					t.Errorf("service.GetCameras() unexpected error: %v", err)
					return
				}
			}
		}()
		go func() {
			defer wg.Done()
			req := &passport.StreamVideoRequest{DeviceId: "camera1"}
			stream := &mockStreamVideoServer{ctx: t.Context()}
			for range iterations {
				if err := service.StreamVideo(req, stream); err != nil {
					t.Errorf("service.StreamVideo(%v) unexpected error: %v", req, err)
					return
				}
			}
		}()
	}
	wg.Wait()
}
