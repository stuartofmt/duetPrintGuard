
import asyncio
import ipaddress
from logger_module import logger
import os
import socket
from contextlib import asynccontextmanager
import mimetypes
from urllib.parse import urlsplit

# Windows takes these from the registry, where .js may be text/plain - the browser then refuses to run the pages' scripts
mimetypes.add_type('text/javascript', '.js')
mimetypes.add_type('text/css', '.css')

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from duet_config import UI, set_alert_language
from messages import CodedHTTPException, Message, coded, coded_http_exception_handler

from utils.config import init_config, PRINTER_POLL_SECONDS

# The autostart monitor - a task in uvicorn's event loop, so the detection it starts shares that loop
# (and the SSE connections) with the rest of the app
_autostart_task = None


def cross_site(request):
    """True for a request sent by a page from another site - e.g. a web page trying to change the settings or send
    commands to the printer.  The pages only call their own server (DWC shows them in an iframe), and browsers always
    send Origin with a POST from another site.  No Origin: not from a browser page (e.g. curl), allowed."""
    origin = request.headers.get('origin')
    if not origin:
        return False
    return urlsplit(origin).netloc.lower() != request.headers.get('host', '').lower()


# Names a web site can not point at this computer: only the local network's own name services answer for them
LOCAL_SUFFIXES = ('.local', '.lan', '.home.arpa', '.internal', '.localhost')


def _own_names():
    names = {'localhost'}
    for name in (socket.gethostname(), socket.getfqdn()):
        if name:
            names.add(name.lower().rstrip('.'))
    return names


_OWN_NAMES = _own_names()


def local_host(request):
    """True if the request is addressed to this computer by a local name: an IP address, localhost, a name with no
    dots, a local name (LOCAL_SUFFIXES) or this computer's own name.

    Anything else is refused - a web site can point its own name at this computer's address ("DNS rebinding"), and
    its pages could then use duetPrintGuard as if they were its own pages, getting past cross_site.
    """
    host = request.headers.get('host')
    if not host:  # Not from a browser (browsers always send it)
        return True
    try:
        name = urlsplit(f'//{host}').hostname or ''
    except ValueError:
        return False
    name = name.rstrip('.')
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return '.' not in name or name in _OWN_NAMES or name.endswith(LOCAL_SUFFIXES)


async def unexpected_error_handler(request, exc):
    """A request that failed with an error nothing caught: the reply is 500.  The error is logged (with its
    traceback) only when the log level is DEBUG - otherwise uvicorn prints it on the console only."""
    logger.debug('Error in %s %s: %s', request.method, request.url.path, exc, exc_info=exc)
    return JSONResponse(status_code=500, content={'detail': 'Internal Server Error'})


class RevalidatedStaticFiles(StaticFiles):
    """Static files the browser must revalidate (a quick 304 if unchanged) before using a cached copy.

    Without Cache-Control the browser may keep using old JavaScript after the plugin is updated.
    """

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers['Cache-Control'] = 'no-cache'
        return response


def init_routes_and_modules():
    """
    Import modules that may have dependency on config.py paths or values
    Initialize the API routes for the FastAPI application.
    Separating this from appstartup to allow for config file imports in route definitions.
    """

    from utils.detector import Detector

    from routes.routes import router as app_router

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        """
        Lifespan event handler for FastAPI application.

        Loads the detection model at startup and releases camera streams on shutdown.
        """

        try:
            app_instance.state.detector = Detector()
        except Exception as e:  # Missing or unreadable model / prototypes - the UI still runs, detection reports the problem
            logger.error("Could not load the detection model - detection will not work: %s", e)
            app_instance.state.detector = None

        update_autostart()  # Cameras with autostart on: detection starts when a print starts
        yield
        logger.debug("Cleaning up resources on shutdown...")
        try:
            from utils.shared_video_stream import get_shared_stream_manager
            manager = get_shared_stream_manager()
            manager.cleanup_all()
            logger.debug("Cleaned up camera resources successfully.")
        except Exception as e:
            logger.error("Error during cleanup: %s", e)

    global app
    app = FastAPI(
            title="PrintGuard",
            description="Real-time Defect Detection on Edge-devices",
            version="1.0.0",
            lifespan=lifespan,
    )

    # No CORS: other sites' pages can not read the replies
    app.state.detector = None

    base_dir = os.path.dirname(__file__)
    static_dir = os.path.join(base_dir, "static")
    app.mount("/static", RevalidatedStaticFiles(directory=static_dir), name="static")

    # Error replies with a code, so the page can show them in its language (messages.py)
    app.add_exception_handler(CodedHTTPException, coded_http_exception_handler)
    app.add_exception_handler(Exception, unexpected_error_handler)
    app.include_router(app_router)

    @app.middleware("http")
    async def http_redirect_middleware(request: Request, call_next):
        """
        Refuses other sites' pages, sends / to the Detection page, and logs page loads
        """
        if not local_host(request):
            logger.warning(f'Refused {request.method} {request.url.path} addressed to {request.headers.get("host")} - '
                           'not a local name (use the IP address or this computer\'s name)')
            return PlainTextResponse(f'duetPrintGuard: refused - {request.headers.get("host")} is not a local address. '
                                     'Use the IP address or this computer\'s name.', status_code=403)

        if request.method not in ('GET', 'HEAD') and cross_site(request):
            logger.warning(f'Refused {request.method} {request.url.path} from another site: {request.headers.get("origin")}')
            message = Message("crossSite", "Refused - the request came from another site's page")
            return JSONResponse(status_code=403, content={'detail': str(message), 'code': coded(message)})

        if request.url.path == '/':
            query = f'?{request.url.query}' if request.url.query else ''
            return RedirectResponse(url=f"/index{query}", status_code=308)

        if request.url.path.startswith("/index"):
            logger.debug(f'Index connection received {request.url} from {request.client}')
        elif request.url.path.startswith("/settings"):
            logger.debug(f'Settings connection received {request.url} from {request.client}')

        set_alert_language(request.headers.get('X-PrintGuard-Language'))  # Alerts follow the pages' language
        response = await call_next(request)
        return response


def update_autostart():
    """Start the autostart watcher if any camera has autostart on, or stop it if none has.

    Called at startup and when a camera's autostart is changed. Must be called from the event loop (e.g. a route
    handler). Stopping the watcher leaves detection that it started running.
    """
    global _autostart_task
    from utils.config import CAMERA_SETTINGS  # Imported here so it is initialized before use

    running = _autostart_task is not None and not _autostart_task.done()
    wanted = any(settings.get('autostart', False) for settings in CAMERA_SETTINGS.values())
    if wanted and not running:
        logger.info('Autostart: detection starts when a print starts, for cameras: %s', autostart_names())
        _autostart_task = asyncio.get_running_loop().create_task(autostart_detection(app.state))
    elif not wanted and running:
        logger.info('Autostart: no camera has autostart on - stopped')
        _autostart_task.cancel()


def autostart_cameras():
    """The cameras with autostart on."""
    from utils.config import CAMERA_SETTINGS
    return [uuid for uuid, settings in CAMERA_SETTINGS.items() if settings.get('autostart', False)]


def autostart_names(cameras=None):
    """Camera names for the log."""
    from utils.config import CAMERA_SETTINGS
    return ', '.join(CAMERA_SETTINGS.get(uuid, {}).get('nickname') or uuid for uuid in (autostart_cameras() if cameras is None else cameras))


async def autostart_detection(app_state):
    """While a print runs, detection runs on every camera with autostart on - including one whose autostart is
    turned on part way through the print. When the printer is idle again, detection stops on the cameras it was
    started on, and the watcher waits for the next print. Runs until no camera has autostart on."""
    from printer_control import get_duet_printer_status
    from utils.stream_utils import start_live_detection, stop_live_detection, save_app_state_request

    started = []  # The cameras detection was started on, for this print
    while True:
        try:
            printer_status = get_duet_printer_status()
            if printer_status == 'processing':
                cameras = [uuid for uuid in autostart_cameras() if uuid not in started]
                if cameras:
                    logger.info('Autostart: a print is running - starting detection for cameras: %s', autostart_names(cameras))
                    save_app_state_request(app_state)
                    for camera_uuid in cameras:
                        result = await start_live_detection(camera_uuid)
                        if result and not result.get('success', True):
                            logger.error('Autostart: could not start detection for camera %s: %s',
                                         autostart_names([camera_uuid]), result.get('message'))
                        started.append(camera_uuid)  # Not tried again until the next print
            elif printer_status == 'idle' and started:
                logger.info('Autostart: the print has finished - stopping detection for cameras: %s', autostart_names(started))
                for camera_uuid in started:
                    await stop_live_detection(camera_uuid)
                started = []
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error('Autostart error: %s', e)
        await asyncio.sleep(PRINTER_POLL_SECONDS)  # No need to poll too quickly


def appstartup():
    '''
    Run the FastAPI application with uvicorn
    '''
    # pylint: disable=C0415
    import uvicorn

    # Allow config to first set paths for config file
    init_config()

    init_routes_and_modules()

    logger.info('duetPrintGuard can be accessed using one of the following:')
    logger.info('Control')
    logger.info(f'http://localhost:{UI.PORT}')
    logger.info(f'http://{UI.IP}:{UI.PORT}')
    logger.info("Settings")
    logger.info(f'http://localhost:{UI.PORT}/settings')
    logger.info(f'http://{UI.IP}:{UI.PORT}/settings')
    logger.info("Configuration")
    logger.info(f'http://localhost:{UI.PORT}/config')
    logger.info(f'http://{UI.IP}:{UI.PORT}/config')

    port = str(UI.PORT)  # unicorn looks for strings

    logger.debug('Starting uvicorn')
    uvicorn.run(app,
                host=UI.HOST,
                port=port,
                log_config=None,
                # SSE and stream connections never finish on their own - without this, shutdown
                # waits for them forever and DSF has to kill the plugin
                timeout_graceful_shutdown=2
                )
    # At this point we swtch to uvicorn world and never return until done
