import asyncio
import json
import logging
from logger_module import logger
import time
from typing import Dict

import cv2
import numpy as np
from PIL import Image
from collections import deque
from copy import deepcopy

from .detector import CLASS_NAMES, DEFECT_IDX, sensitivity_factor

from .shared_video_stream import get_shared_camera_frame
from .mjpeg_source import fetch_snapshot_bytes, jpeg_to_image

from .config import STREAM_MAX_FPS, STREAM_JPEG_QUALITY, STREAM_MAX_WIDTH, DETECTION_INTERVAL_MS
from .config import (CAMERA_SETTINGS, CAMERA_STATES, COUNTDOWN_SETTINGS, DEFAULT_CAMERA_STATE)


from printer_control import suspend_print_job, duet_send_notification
from alert_text import alert_text


DETECTION_INTERVAL_SECONDS = DETECTION_INTERVAL_MS / 1000.0


def optimize_frame(frame: np.ndarray) -> np.ndarray:
    """The frame, scaled down to STREAM_MAX_WIDTH if it is wider."""
    height, width = frame.shape[:2]
    if width > STREAM_MAX_WIDTH:
        new_height = int(height * STREAM_MAX_WIDTH / width)
        # pylint: disable=E1101
        frame = cv2.resize(frame, (STREAM_MAX_WIDTH, new_height), interpolation=cv2.INTER_AREA)
    return frame


def encode_frame(frame: np.ndarray) -> bytes:
    """The frame as a JPEG, at STREAM_JPEG_QUALITY."""
    # pylint: disable=E1101
    success, buffer = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, STREAM_JPEG_QUALITY, cv2.IMWRITE_JPEG_OPTIMIZE, 1])
    if not success:
        _, buffer = cv2.imencode('.jpg', frame)
    return buffer.tobytes()


async def create_optimized_frame_generator(camera_uuid: str):
    """Generator yielding optimized JPEG frames for streaming using shared video stream.

    Async, so Starlette closes it as soon as the viewer goes away (a sync generator is left suspended).

    Args:
            camera_uuid (str): The UUID of the camera.

    Yields:
            bytes: Multipart JPEG frame data.
    """
    # pylint: disable=E1101
    last_frame_time = 0
    frame_count = 0
    min_interval = 1.0 / STREAM_MAX_FPS if STREAM_MAX_FPS > 0 else 0
    missing_frames = False

    try:
        while True:
            wait = last_frame_time + min_interval - time.time()
            if wait > 0:
                await asyncio.sleep(wait)  # Until the next frame is due

            frame = await asyncio.to_thread(get_shared_camera_frame, camera_uuid)
            if frame is None:
                if not missing_frames:  # Warn once per outage, not every 0.1 s
                    logger.warning("Failed to get frame from shared camera stream %s", camera_uuid)
                    missing_frames = True
                await asyncio.sleep(0.1)
                continue
            missing_frames = False
            frame_bytes = await asyncio.to_thread(lambda: encode_frame(optimize_frame(frame)))
            last_frame_time = time.time()
            frame_count += 1
            yield (b'--frame\r\nContent-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n')
            if frame_count % 300 == 0:
                logger.debug("Camera %s: Streamed %d frames", camera_uuid, frame_count)
    except Exception as e:
        logger.error("Error in optimized frame generation for camera %s: %s", camera_uuid, e)


async def create_optimized_detection_loop(app_state, camera_uuid):
    """
    Asynchronous loop for real-time defect detection on one camera.

    Settings (majority vote, countdown) are read on every pass, so changes on the
    Settings page apply without restarting detection.

    Args:
            app_state: Model and transformation context for detection.
            camera_uuid (str): The UUID of the camera.
    """
    _MAJORITY_VOTE.pop(camera_uuid, None)  # A fresh start for this camera - the other cameras' votes are kept

    # pylint: disable=E1101
    logger.debug(f'STARTING DETECTION LOOP FOR CAMERA {camera_uuid}')
    while True:
        if CAMERA_STATES.get(camera_uuid, {}).get('live_detection_running') != 'yes':
            break

        # Detection carries on while an alert is active, so every camera's result stays current in the UI
        # HTTP cameras: one snapshot per detection - no continuous stream decoding
        # RTSP cameras: latest frame from the shared video stream
        snapshot_url = CAMERA_SETTINGS[camera_uuid].get('snapshot')
        try:
            image = jpeg = None
            if snapshot_url:
                jpeg = await asyncio.to_thread(fetch_snapshot_bytes, snapshot_url)
                if jpeg is not None:
                    image = jpeg_to_image(jpeg, snapshot_url)
            else:
                frame = await asyncio.to_thread(get_shared_camera_frame, camera_uuid)
                if frame is not None:
                    image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                    ok, buffer = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, STREAM_JPEG_QUALITY])
                    jpeg = buffer.tobytes() if ok else None
        except Exception as e:
            logger.warning("Failed to get frame from camera %s - stopping detection: %s", camera_uuid, e)
            CAMERA_STATES[camera_uuid]['live_detection_running'] = 'no'
            CAMERA_STATES[camera_uuid]['last_result'] = 'Failed to get frame'
            await send_updateCamera_state(camera_uuid)
            break

        if image is None:  # Camera did not respond - try again next interval
            logger.warning("No image from camera %s - skipping this detection", camera_uuid)
            await asyncio.sleep(DETECTION_INTERVAL_SECONDS)
            continue

        # Run the model on the frame (in a thread - it takes a noticeable fraction of a second)
        try:
            factor = sensitivity_factor(CAMERA_SETTINGS[camera_uuid].get('sensitivity', 0))
            numeric = await asyncio.to_thread(app_state.detector.predict, image, factor)
        except Exception as e:
            logger.warning("Detection inference error for camera %s: %s", camera_uuid, e)
            numeric = None

        label = CLASS_NAMES[numeric] if numeric is not None else 'Error'
        if jpeg is not None:
            DETECTION_FRAMES[camera_uuid] = jpeg  # Shown on the Detection page - set before the UI is told

        CAMERA_STATES[camera_uuid]['last_time'] = time.time()
        CAMERA_STATES[camera_uuid]['last_result'] = label

        # Every frame goes into the majority vote, so failures are counted within the last
        # window frames. A defect is raised on a failure frame that brings the count up to the threshold.
        settings = CAMERA_SETTINGS[camera_uuid]
        is_failure = numeric == DEFECT_IDX
        failures_in_window = _record_vote(camera_uuid, settings['majority_vote_window'], is_failure)
        passed_majority_vote = is_failure and failures_in_window >= settings['majority_vote_threshold']

        # defect_active is used to display the defect in the UI - one camera is enough
        CAMERA_STATES[camera_uuid]['defect_active'] = passed_majority_vote
        if passed_majority_vote:
            CAMERA_STATES[camera_uuid]['last_result'] = 'DEFECT'
        await send_updateCamera_state(camera_uuid)

        if passed_majority_vote:
            logger.debug(f'{passed_majority_vote=} for camera {camera_uuid}')
            # Check the cameras required by "Which Cameras" agree
            passed_camera_combination = _passed_multi_camera_test(COUNTDOWN_SETTINGS['countdown_control'])
            logger.debug(f'{passed_camera_combination=}')

            # Only one alert at a time - while one is active, cameras keep detecting (and showing DEFECT)
            # but do not raise another
            if passed_camera_combination and COUNTDOWN_SETTINGS['alert_status'] == 'inactive':
                logger.debug('In Alert')
                _MAJORITY_VOTE.clear()  # Every camera starts counting again
                await _raise_alert(camera_uuid)

        await asyncio.sleep(DETECTION_INTERVAL_SECONDS)


# The last frame each camera's detection used (JPEG bytes). The Detection page shows it instead of a live stream,
# so the view adds no camera traffic - see /camera/frame/<uuid>
DETECTION_FRAMES: Dict[str, bytes] = {}


# Increases with every alert, so a countdown only acts on (and waits for) its own alert -
# not a newer one raised after the user dismissed it
_ALERT_ID = 0


def _alert_still_active(alert_id):
    return COUNTDOWN_SETTINGS['alert_status'] == 'active' and _ALERT_ID == alert_id


async def _raise_alert(camera_uuid):
    """Start the countdown, the action at the end of it, and the notifications. Returns straight away.

    The alert ends when the user acts on it, or when _take_action_after_countdown runs the countdown action
    (Ignore sets the alert back to inactive, Pause / Cancel to paused / cancelled).
    """
    global _ALERT_ID
    _ALERT_ID += 1
    alert_id = _ALERT_ID
    COUNTDOWN_SETTINGS['alert_status'] = 'active'
    countdown_time = COUNTDOWN_SETTINGS['countdown_time']

    # Start the UI countdown display, and the action if nobody intervenes
    await UI_countdown('start')
    _run_in_background(_take_action_after_countdown(countdown_time, alert_id))

    # Notifications can take several seconds (network retries) - send them without holding up detection
    _run_in_background(asyncio.to_thread(send_defect_notification, camera_uuid))


# Background tasks are kept here until they finish - asyncio only keeps weak references to tasks
_BACKGROUND_TASKS = set()


def _background_done(task):
    _BACKGROUND_TASKS.discard(task)
    if not task.cancelled() and task.exception() is not None:  # Otherwise lost - asyncio does not log it to our log
        error = task.exception()
        # The traceback only when the log level is DEBUG
        logger.error("Error in %s: %s", task.get_coro().__qualname__, error,
                     exc_info=error if logger.isEnabledFor(logging.DEBUG) else None)


def _run_in_background(coro):
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_background_done)
    return task


# Each detecting camera's last results (1 = failure), for the majority vote
_MAJORITY_VOTE: Dict[str, deque] = {}


def _record_vote(cam_uuid, window, is_failure):
    """Add this frame's result to the camera's last window results. Returns the failures among them."""
    votes = _MAJORITY_VOTE.setdefault(cam_uuid, deque())
    votes.append(1 if is_failure else 0)
    while len(votes) > max(window, 1):
        votes.popleft()
    return sum(votes)


def _detecting_cameras():
    return [camera_uuid for camera_uuid, state in CAMERA_STATES.items()
            if state.get('live_detection_running') == 'yes']


def _passed_multi_camera_test(countdown_control):
    """Any camera: this camera (which has just passed its majority vote) is enough. All cameras: every camera that is
    detecting has a defect now - its own latest majority vote passed, not one some time ago."""
    if countdown_control == 'all_cameras':
        return all(CAMERA_STATES[uuid].get('defect_active') for uuid in _detecting_cameras())
    return True


async def UI_countdown(action):
    """Send a direct countdown SSE event to the browser.

    This bypasses the ALERT model and the alert queueing path.
    Only the countdown payload is sent to the SSE client.
    """
    if action == 'start':
        countdown_time = COUNTDOWN_SETTINGS['countdown_time']
    else:
        countdown_time = 0

    try:
        from routes.routes import managerSSE
        payload = {
                "event": "countdown_time",
                "data": json.dumps({
                        "countdown_time": countdown_time,
                        # When the countdown ends, so a browser that connects later gets the time remaining
                        "ends_at": time.time() + countdown_time,
                        "countdown_action": COUNTDOWN_SETTINGS['countdown_action'],
                        "alert_status": COUNTDOWN_SETTINGS['alert_status']
                })
        }
        await managerSSE.broadcast(payload)
        logger.debug("Broadcasted countdown_time SSE event successfully")
    except Exception as e:
        logger.error("Failed to broadcast countdown_time SSE event: %s", e)


async def _take_action_after_countdown(countdown_time, alert_id):
    """
    Wait for the alert's countdown, then ignore or act on the print job.
    """
    await asyncio.sleep(max(countdown_time, 0))

    if _alert_still_active(alert_id):  # Not dismissed or overridden by the user, and not a newer alert
        match COUNTDOWN_SETTINGS['countdown_action']:
            case 'ignore':  # allowing new alerts to be triggered
                logger.info(f'Defect countdown ended ({countdown_time} seconds) with no action taken - the alert is dismissed')
                COUNTDOWN_SETTINGS['alert_status'] = 'inactive'
            case 'pause_print':
                logger.info(f'Defect countdown ended ({countdown_time} seconds) with no action taken - pausing the print')
                COUNTDOWN_SETTINGS['alert_status'] = 'paused'  # Before the cameras stop - the alert is acted on, not dismissed
                await asyncio.to_thread(suspend_print_job, 'pause_print')
                await pause_all_detection()
                COUNTDOWN_SETTINGS['alert_status'] = 'paused'
            case 'cancel_print':
                logger.info(f'Defect countdown ended ({countdown_time} seconds) with no action taken - cancelling the print')
                COUNTDOWN_SETTINGS['alert_status'] = 'cancelled'  # Before the cameras stop - the alert is acted on, not dismissed
                await asyncio.to_thread(suspend_print_job, 'cancel_print')
                await stop_all_detection()
                COUNTDOWN_SETTINGS['alert_status'] = 'cancelled'  # Not reset since print job has been stopped


async def pause_all_detection():
    """Stop detection on every detecting camera, marking them 'paused' so a resume restarts them."""
    for camera_uuid in _detecting_cameras():
        await stop_live_detection(camera_uuid)
        CAMERA_STATES[camera_uuid]['live_detection_running'] = 'paused'
        await send_updateCamera_state(camera_uuid)


async def stop_all_detection():
    """Stop detection on every detecting camera."""
    for camera_uuid in _detecting_cameras():
        await stop_live_detection(camera_uuid)


async def resume_all_detection():
    """Restart detection on every camera that was paused."""
    for camera_uuid, state in list(CAMERA_STATES.items()):
        if state.get('live_detection_running') == 'paused':
            await start_live_detection(camera_uuid)
            await send_updateCamera_state(camera_uuid)


async def _live_detection_loop(app_state, camera_uuid):
    """Continuously run detection on camera frames and generate alerts using shared video stream.

    This loop reads frames from the shared video stream, runs inference, updates state,
    and dispatches alerts when defects are detected based on majority vote.

    Args:
            app_state: The application state holding model, transforms, and other context.
            camera_uuid (str): The UUID of the camera to process.
    """
    # pylint: disable=C0415
    try:
        logger.debug(f'CREATE OPTIMIZED DETECTION LOOP FOR {camera_uuid}')
        await create_optimized_detection_loop(
                app_state,
                camera_uuid
        )
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error("Error in detection loop for camera %s - detection stopped: %s", camera_uuid, e)
        if camera_uuid in CAMERA_STATES:  # Not if the camera has been removed
            CAMERA_STATES[camera_uuid]["last_result"] = 'Error in detection loop'
            CAMERA_STATES[camera_uuid]["live_detection_running"] = 'no'
            await send_updateCamera_state(camera_uuid)


def default_notification_text(camera_name):
    """Title and message sent when no ntfy / Pushover title or message is configured - in the alert language.

    Also shown on the config page as the placeholder for those fields.
    """
    if COUNTDOWN_SETTINGS['countdown_control'] == 'all_cameras':
        title_msg = alert_text('titleAll', 'duetPrintGuard: All cameras')
    else:
        title_msg = alert_text('titleCamera', 'duetPrintGuard: {camera}', camera=camera_name)

    seconds = COUNTDOWN_SETTINGS['countdown_time']
    action = COUNTDOWN_SETTINGS['countdown_action']
    if seconds <= 0:  # The action is taken straight away
        if action == 'pause_print':
            action_msg = alert_text('paused', 'Print has been paused.')
        elif action == 'cancel_print':
            action_msg = alert_text('cancelled', 'Print has been cancelled.')
        else:
            action_msg = alert_text('dismissed', 'Alert has been dismissed automatically.')
    elif action == 'pause_print':
        action_msg = alert_text('pauseIn', 'Print will be paused if not dismissed within {seconds} seconds.', seconds=seconds)
    elif action == 'cancel_print':
        action_msg = alert_text('cancelIn', 'Print will be cancelled if not dismissed within {seconds} seconds.', seconds=seconds)
    else:
        action_msg = alert_text('dismissIn', 'Alert will be dismissed automatically in {seconds} seconds if not dismissed manually.',
                                seconds=seconds)
    return title_msg, action_msg


def send_defect_notification(camera_uuid):
    """Send the defect notifications (macro, ntfy, Pushover). Blocking - runs in a thread.

    The alert status is set by _raise_alert, not here - this may run after the user has dismissed the alert.
    """
    logger.debug("Attempting to send defect notification")

    title_msg, action_msg = default_notification_text(CAMERA_SETTINGS[camera_uuid]['nickname'])
    notification = {'title': title_msg, 'body': action_msg}

    duet_send_notification(notification)
    logger.debug("Notification send completed")


# app.state, saved by the start route so autostart and resume can start detection
_SAVED_REQUEST = None


def save_app_state_request(app_state):
    global _SAVED_REQUEST
    _SAVED_REQUEST = app_state


async def start_live_detection(camera_uuid, request=None):
    """Start continuous live detection on a specified camera."""
    if request is None:
        logger.debug('Using saved request value for start_live_detection')
        request = _SAVED_REQUEST  # we just pass through app.state

    if camera_uuid not in CAMERA_SETTINGS:
        return {"success": False, "message": f"Camera {camera_uuid} not found"}
    if request is None or getattr(request, 'detector', None) is None:
        logger.error("Cannot start detection - the detection model did not load (see earlier errors in the log)")
        return {"success": False, "message": "The detection model is not loaded - see the plugin log"}

    camera_state = CAMERA_STATES.get(camera_uuid)
    if camera_state and camera_state["live_detection_running"] == 'yes':
        return {"success": True, "message": f"Live detection already running for camera {camera_uuid}"}

    CAMERA_STATES[camera_uuid] = deepcopy(DEFAULT_CAMERA_STATE)  # Precaution vs shallow copy

    try:
        task = asyncio.create_task(_live_detection_loop(request, camera_uuid))

        CAMERA_STATES[camera_uuid]['live_detection_running'] = 'yes'
        CAMERA_STATES[camera_uuid]['live_detection_task'] = task
        CAMERA_STATES[camera_uuid]['last_time'] = time.time()
        # A finished alert (e.g. 'cancelled' by the last print) is reset, so this detection can raise one.
        # An active alert is left alone - its countdown carries on
        if COUNTDOWN_SETTINGS['alert_status'] != 'active':
            COUNTDOWN_SETTINGS['alert_status'] = 'inactive'

    except Exception as e:
        logger.error(f"Error starting live detection for camera {camera_uuid} with request {request}: {e}")
        return {"success": False, "message": f"Failed to start live detection for camera {camera_uuid}"}

    return {"success": True, "message": f"Live detection started for camera {camera_uuid}"}


async def _end_alert_if_nothing_detecting():
    """An active alert ends (its countdown action is not taken) once detection has stopped on every camera -
    stopping one camera of several leaves it to the others."""
    if COUNTDOWN_SETTINGS['alert_status'] == 'active' and not _detecting_cameras():
        logger.info('Detection has stopped on every camera - the defect alert is dismissed')
        COUNTDOWN_SETTINGS['alert_status'] = 'inactive'
        await UI_countdown('stop')


async def stop_live_detection(camera_uuid):
    """Stop continuous live detection on a specified camera."""
    try:
        camera_state = CAMERA_STATES.get(camera_uuid)
        if camera_state is None:
            return {"message": f"Live detection not running for camera {camera_uuid}"}
        if camera_state.get('live_detection_running') != 'yes':
            if camera_state.get('live_detection_running') == 'paused':  # Stopped, so a resume does not restart it
                camera_state['live_detection_running'] = 'no'
                await send_updateCamera_state(camera_uuid)
            await _end_alert_if_nothing_detecting()
            return {"message": f"Live detection not running for camera {camera_uuid}"}

        live_detection_task = camera_state.get('live_detection_task')
        if live_detection_task:
            live_detection_task.cancel()
            logger.debug("Stopped live detection task for camera %s", camera_uuid)
        CAMERA_STATES[camera_uuid] = deepcopy(DEFAULT_CAMERA_STATE)  # 'no' - not detecting
        await send_updateCamera_state(camera_uuid)
        await _end_alert_if_nothing_detecting()
        return {"message": f"Live detection stopped for camera {camera_uuid}"}

    except Exception as e:
        logger.error("Unexpected error in stop_live_detection for %s: %s", camera_uuid, e)
        return {"message": f"Live detection stopped for camera {camera_uuid} (with errors)"}


async def send_updateCamera_state(camera_uuid):
    """Send a direct camera state SSE event to the browser.

    This bypasses the ALERT model and the alert queueing path.
    Only the camera state payload is sent to the SSE client.
    """
    try:
        from routes.routes import managerSSE
        # Only send relevant camera state fields to the UI
        # Exclude any non-serializable objects
        state = {k: v for k, v in CAMERA_STATES[camera_uuid].items() if k not in {'live_detection_task'}}
        payload = {
                "event": "camera_updated",
                "data": json.dumps({
                        "camera_uuid": camera_uuid,
                        "state": state
                })
        }
        await managerSSE.broadcast(payload)
        logger.debug(f"Broadcast camera_updated for {camera_uuid}")
    except Exception as e:
        logger.error("Failed to broadcast cameraStateUpdated SSE event for camera %s: %s", camera_uuid, e)
