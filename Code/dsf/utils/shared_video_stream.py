from logger_module import logger
import threading
import time
from typing import Dict, Optional
import cv2
import numpy as np

from .config import CAMERA_SETTINGS


# Stop capturing if nothing has asked for a frame for this long - restarted on demand
IDLE_TIMEOUT_SECONDS = 30
# A frame older than this means the camera has stopped sending (e.g. a frozen RTSP feed)
STALE_FRAME_SECONDS = 10
OPEN_TIMEOUT_MSEC = 5000
READ_TIMEOUT_MSEC = 5000


class SharedVideoStream:
    """A shared video stream that allows multiple consumers to access the same camera source.

    Only needed for RTSP cameras - HTTP cameras use utils/mjpeg_source.py
    (snapshot URL for detection and snapshots, JPEG pass-through for live view).
    """

    def __init__(self, camera_uuid: str, source: str):
        # pylint: disable=E1101
        self.camera_uuid = camera_uuid
        self.source = source
        self.cap: Optional[cv2.VideoCapture] = None
        self.latest_frame: Optional[np.ndarray] = None
        self.frame_lock = threading.Lock()
        self.is_running = False
        self.thread: Optional[threading.Thread] = None
        self.last_frame_time = 0
        self.last_access_time = time.time()

    def start(self):
        """Start the video stream capture thread."""
        if self.is_running:
            return
        self.is_running = True
        self.thread = threading.Thread(target=self._capture_loop, daemon=True)
        self.thread.start()
        logger.debug("Started shared video stream for camera %s", self.camera_uuid)

    def stop(self, wait=0.0):
        """Tell the capture thread to stop - it releases the camera itself when its current read returns.

        The camera is never released from here: releasing it while the thread is inside cap.read() can crash
        OpenCV / FFmpeg.  Does not wait unless wait (seconds) is given, so it can be called from the event loop.
        """
        self.is_running = False
        if wait and self.thread:
            self.thread.join(timeout=wait)
        logger.debug("Stopping shared video stream for camera %s", self.camera_uuid)

    def _capture_loop(self):
        """Main capture loop that runs in a separate thread."""
        # pylint: disable=E1101
        try:
            # Timeouts only take effect when passed at open time
            self.cap = cv2.VideoCapture(self.source, cv2.CAP_FFMPEG,
                                        [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, OPEN_TIMEOUT_MSEC,
                                         cv2.CAP_PROP_READ_TIMEOUT_MSEC, READ_TIMEOUT_MSEC])
            if not self.cap.isOpened():
                logger.error("Failed to open the video stream for camera %s", self.camera_uuid)
                return
            logger.debug("Opened the video stream for camera %s", self.camera_uuid)
            self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            consecutive_failures = 0
            max_consecutive_failures = 10
            while self.is_running:
                if time.time() - self.last_access_time > IDLE_TIMEOUT_SECONDS:
                    logger.debug("No readers for camera %s - stopping shared stream", self.camera_uuid)
                    break
                ret, frame = self.cap.read()
                if not ret:
                    consecutive_failures += 1
                    logger.warning("Failed to read frame from camera %s (failure %d/%d)",
                                   self.camera_uuid, consecutive_failures, max_consecutive_failures)
                    if consecutive_failures >= max_consecutive_failures:
                        logger.error(
                            "Too many consecutive failures for camera %s, stopping stream",
                            self.camera_uuid)
                        break
                    time.sleep(0.1)
                    continue
                else:
                    consecutive_failures = 0
                with self.frame_lock:
                    self.latest_frame = frame  # get_frame() returns a copy
                    self.last_frame_time = time.time()
                time.sleep(0.001)
        except (cv2.error, OSError, ValueError) as e:
            logger.error("Error in shared video stream for camera %s: %s", self.camera_uuid, e)
        finally:
            self.is_running = False  # Lets the manager restart it on the next request
            if self.cap and self.cap.isOpened():
                self.cap.release()

    def get_frame(self, max_age: Optional[float] = None) -> Optional[np.ndarray]:
        """Get the latest frame from the shared stream, or None if there is none (or it is older than max_age seconds)."""
        self.last_access_time = time.time()
        with self.frame_lock:
            if self.latest_frame is None:
                return None
            if max_age is not None and time.time() - self.last_frame_time > max_age:
                return None
            return self.latest_frame.copy()

    def is_frame_available(self) -> bool:
        """Check if a frame is available."""
        self.last_access_time = time.time()
        with self.frame_lock:
            return self.latest_frame is not None


class SharedVideoStreamManager:
    """Manages shared video streams for multiple cameras."""

    def __init__(self):
        self.streams: Dict[str, SharedVideoStream] = {}
        self.lock = threading.Lock()

    def get_stream(self, camera_uuid: str, source: str) -> SharedVideoStream:
        """Get or create a shared video stream for a camera."""
        with self.lock:
            if camera_uuid not in self.streams:
                self.streams[camera_uuid] = SharedVideoStream(camera_uuid, source)
            else:
                existing_stream = self.streams[camera_uuid]
                if (not existing_stream.is_running
                    or not existing_stream.thread
                        or not existing_stream.thread.is_alive()):
                    logger.info("Restarting shared video stream for camera %s", camera_uuid)
                    existing_stream.stop()
                    self.streams[camera_uuid] = SharedVideoStream(camera_uuid, source)
            stream = self.streams[camera_uuid]
            if not stream.is_running:
                stream.start()
            return stream

    def release_stream(self, camera_uuid: str):
        """Release a shared video stream."""
        with self.lock:
            if camera_uuid in self.streams:
                self.streams[camera_uuid].stop()
                del self.streams[camera_uuid]

    def cleanup_all(self):
        """Clean up all shared video streams."""
        with self.lock:
            for stream in self.streams.values():
                stream.stop()
            for stream in self.streams.values():  # At shutdown - give the threads a moment to release their cameras
                stream.stop(wait=1.0)
            self.streams.clear()


_shared_stream_manager = SharedVideoStreamManager()


def get_shared_stream_manager() -> SharedVideoStreamManager:
    """Get the global shared stream manager."""
    return _shared_stream_manager


def get_shared_camera_frame(camera_uuid: str) -> Optional[np.ndarray]:
    """Get a frame from the shared camera stream."""
    try:
        camera_setting = CAMERA_SETTINGS[camera_uuid]
        if not camera_setting or not camera_setting['source']:
            return None
        manager = get_shared_stream_manager()
        stream = manager.get_stream(camera_uuid, camera_setting['source'])
        max_wait = 50
        wait_count = 0
        while not stream.is_frame_available() and wait_count < max_wait:
            time.sleep(0.1)
            wait_count += 1
        frame = stream.get_frame(max_age=STALE_FRAME_SECONDS)
        if frame is None and stream.is_frame_available():
            logger.warning("Camera %s has not sent a frame for %d seconds", camera_uuid, STALE_FRAME_SECONDS)
        return frame
    except (ImportError, AttributeError) as e:
        logger.error("Error getting shared camera frame for %s: %s", camera_uuid, e)
        return None
