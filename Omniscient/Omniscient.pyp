import c4d
import os
import sys
import atexit
import time
import logging
import urllib.parse
import webbrowser

# Add lib folder to the system path
current_path = os.path.abspath(__file__)
parent_directory = os.path.dirname(current_path)
lib_path = os.path.join(parent_directory, 'lib')
sys.path.insert(0, lib_path)

import omniscient_importer
from OmniscientSceneControl import OmniscientSceneControl
from OmniscientMessage import OmniscientMessage
from stream import qr_qrcodegen
from stream.pairing import has_usable_lan_ip
from stream.runtime import get_stream_runtime
from stream.models import SessionPhase

# Unique plugin IDs
PLUGIN_ID = 1063004
OMNISCIENT_SCENE_CONTROL_TAG_ID = 1063027;
OMNI_FILE_LOADER_ID = 1063022
OMNISCIENT_MESSAGE_ID = 1063029
OMNISCIENT_STREAM_PANEL_COMMAND_ID = 1063034


_stream_panel_dialog = None
logger = logging.getLogger(__name__)


class StreamQRUserArea(c4d.gui.GeUserArea):
    def __init__(self):
        super().__init__()
        self._pairing_url = ""
        self._placeholder_text = "Scan the QR code in the Omniscient iOS app"
        self._matrix = None

    def set_placeholder_text(self, text):
        label = str(text or "Scan the QR code in the Omniscient iOS app")
        if label != self._placeholder_text:
            self._placeholder_text = label
            if self._matrix is None:
                self.Redraw()

    def set_pairing_url(self, pairing_url):
        url = str(pairing_url or "").strip()
        if url == self._pairing_url:
            return
        self._pairing_url = url
        if not url:
            self._matrix = None
        else:
            try:
                self._matrix = qr_qrcodegen.make_qr_matrix(url)
            except Exception as exc:
                self._matrix = None
                payload_bytes = len(url.encode("utf-8", errors="ignore"))
                logger.warning(
                    "Failed to build inline pairing QR matrix (payload_bytes=%d): %s",
                    payload_bytes,
                    exc,
                )
        self.Redraw()

    def DrawMsg(self, x1, y1, x2, y2, msg):
        width = max(1, int(self.GetWidth()))
        height = max(1, int(self.GetHeight()))

        # Use the real dialog background colour (not the viewport colour).
        rgb = self.GetColorRGB(c4d.COLOR_BG)
        bg = c4d.Vector(rgb["r"] / 255.0, rgb["g"] / 255.0, rgb["b"] / 255.0)
        self.OffScreenOn()
        self.DrawSetPen(bg)
        self.DrawRectangle(0, 0, width, height)

        if self._matrix is None:
            self.DrawSetPen(c4d.Vector(0.45, 0.45, 0.45))
            self.DrawText(self._placeholder_text, 8, height // 2 - 6)
            return

        border = 4
        modules = int(self._matrix.size + (border * 2))
        available_w = max(20, width - 16)
        available_h = max(20, height - 16)
        module_px = max(1, min(available_w // modules, available_h // modules))
        qr_px = modules * module_px
        offset_x = (width - qr_px) // 2
        offset_y = (height - qr_px) // 2

        # White background for QR area (DrawRectangle is inclusive, so -1).
        self.DrawSetPen(c4d.Vector(1.0, 1.0, 1.0))
        self.DrawRectangle(offset_x, offset_y, offset_x + qr_px - 1, offset_y + qr_px - 1)

        # Rounded corner radius in pixels.
        radius_px = max(4, border * module_px // 3)
        r2 = float(radius_px * radius_px)

        # Mask the four corners back to the dialog background color.
        self.DrawSetPen(bg)
        for cy_corner, cx_corner in (
            (offset_y, offset_x),
            (offset_y, offset_x + qr_px - radius_px),
            (offset_y + qr_px - radius_px, offset_x),
            (offset_y + qr_px - radius_px, offset_x + qr_px - radius_px),
        ):
            for py in range(cy_corner, cy_corner + radius_px):
                for px_i in range(cx_corner, cx_corner + radius_px):
                    # Distance from the inner corner of the radius arc.
                    if cx_corner == offset_x:
                        dx = float(radius_px) - (px_i - offset_x) - 0.5
                    else:
                        dx = (px_i - (offset_x + qr_px - radius_px)) + 0.5
                    if cy_corner == offset_y:
                        dy = float(radius_px) - (py - offset_y) - 0.5
                    else:
                        dy = (py - (offset_y + qr_px - radius_px)) + 0.5
                    if dx * dx + dy * dy > r2:
                        self.DrawRectangle(px_i, py, px_i, py)

        # Draw dark QR modules.
        self.DrawSetPen(c4d.Vector(0.0, 0.0, 0.0))
        for y in range(self._matrix.size):
            for x in range(self._matrix.size):
                if not self._matrix.get(x, y):
                    continue
                px = offset_x + (x + border) * module_px
                py = offset_y + (y + border) * module_px
                self.DrawRectangle(px, py, px + module_px - 1, py + module_px - 1)


class StatusDotUserArea(c4d.gui.GeUserArea):
    """Draws a crisp coloured dot using a high-res BaseBitmap with alpha."""

    _SRC = 64  # Render the dot at 64x64 for smooth edges at any display size.

    def __init__(self):
        super().__init__()
        self._color = None  # None = hidden, c4d.Vector = dot colour
        self._bmp = None

    def set_color(self, color):
        if color == self._color:
            return
        self._color = color
        self._bmp = self._render_dot(color) if color else None
        self.Redraw()

    @classmethod
    def _render_dot(cls, color):
        s = cls._SRC
        bmp = c4d.bitmaps.BaseBitmap()
        bmp.Init(s, s, 32)
        alpha = bmp.AddChannel(True, False)
        cx = cy = s * 0.5
        r = s * 0.5 - 1.5
        cr, cg, cb = int(color.x * 255), int(color.y * 255), int(color.z * 255)
        for y in range(s):
            dy = y - cy + 0.5
            dy2 = dy * dy
            for x in range(s):
                dx = x - cx + 0.5
                dist = (dx * dx + dy2) ** 0.5
                if dist <= r - 0.8:
                    a = 255
                elif dist <= r + 0.8:
                    a = int(max(0.0, min(1.0, (r + 0.8 - dist) / 1.6)) * 255)
                else:
                    a = 0
                bmp.SetPixel(x, y, cr, cg, cb)
                bmp.SetAlphaPixel(alpha, x, y, a)
        return bmp

    def GetMinSize(self):
        return 14, 14

    def DrawMsg(self, x1, y1, x2, y2, msg):
        w = max(1, int(self.GetWidth()))
        h = max(1, int(self.GetHeight()))
        self.OffScreenOn()
        # Use the real dialog background colour (not the viewport colour).
        rgb = self.GetColorRGB(c4d.COLOR_BG)
        bg = c4d.Vector(rgb["r"] / 255.0, rgb["g"] / 255.0, rgb["b"] / 255.0)
        self.DrawSetPen(bg)
        self.DrawRectangle(0, 0, w - 1, h - 1)
        if self._bmp is None:
            return
        bmp_allow_alpha = getattr(c4d, "BMP_ALLOWALPHA", 1)
        self.DrawBitmap(
            self._bmp, 0, 0, w, h,
            0, 0, self._bmp.GetBw(), self._bmp.GetBh(),
            bmp_allow_alpha,
        )


class OmniscientStreamPanelDialog(c4d.gui.GeDialog):
    ID_GROUP_MAIN = 3000
    ID_STATUS = 3001
    ID_SIGNALING = 3002
    ID_SESSION = 3003
    ID_PAIRING = 3004
    ID_QR_PATH = 3005
    ID_QR_AREA = 3006
    ID_QR_GROUP = 3007
    ID_STATUS_DOT = 3008
    ID_STATUS_GROUP = 3009
    ID_BUTTON_REFRESH = 3010
    ID_BUTTON_COPY = 3011
    ID_BUTTON_OPEN_QR = 3012
    ID_INLINE_BUTTONS = 3016
    ID_BUTTON_STOP = 3017
    ID_BUTTON_PAUSE = 3018
    ID_FRAMING_GROUP = 3020
    ID_CHK_HORIZON_LOCK = 3021
    ID_CHK_HEIGHT_LOCK = 3022
    ID_CHK_TRIPOD = 3023
    ID_BTN_RECENTER = 3024
    ID_BTN_SET_ORIGIN = 3025
    ID_BTN_GO_ORIGIN = 3026
    ID_TAKES_GROUP = 3030
    ID_CHK_MANAGED_TAKES = 3031
    ID_CHK_CONTINUE_RECORDING = 3032
    ID_COMBO_TAKES = 3033
    ID_BTN_ACTIVATE_TAKE = 3034
    ID_BTN_DELETE_TAKE = 3035
    ID_SLIDER_SMOOTHING = 3036
    ID_BTN_APPLY_SMOOTH = 3037
    ID_EDIT_FOCAL_MM = 3038
    ID_BTN_APPLY_FOCAL = 3039
    ID_HELP_TEXT = 3040
    ID_EDIT_TAKE_NAME = 3041
    ID_BTN_RENAME_TAKE = 3042
    ID_BTN_EXPORT_DIAG = 3043

    def __init__(self):
        super().__init__()
        self._qr_area = StreamQRUserArea()
        self._status_dot = StatusDotUserArea()
        self._last_pairing_url = ""
        self._qr_svg_path = ""
        self._qr_hidden = False
        self._framing_hidden = True
        self._connected = False
        self._take_ids = []
        self._take_entries = []
        self._last_takes_signature = None
        self._last_diag_export_msg = ""
        self._debug = os.environ.get("OMNISCIENT_C4D_STREAM_DEBUG", "0").strip().lower() in (
            "1", "true", "yes", "on",
        )

    def CreateLayout(self):
        self.SetTitle("Omniscient Stream")
        if not self.GroupBegin(self.ID_GROUP_MAIN, c4d.BFH_SCALEFIT | c4d.BFV_SCALEFIT, 1, 0, ""):
            return False
        self.GroupBorderSpace(10, 10, 10, 10)

        if self.GroupBegin(self.ID_STATUS_GROUP, c4d.BFH_SCALEFIT, 0, 1, ""):
            self.GroupSpace(6, 0)
            self.AddUserArea(self.ID_STATUS_DOT, c4d.BFH_LEFT, 14, 14)
            self.AttachUserArea(self._status_dot, self.ID_STATUS_DOT)
            self.AddStaticText(self.ID_STATUS, c4d.BFH_SCALEFIT, name="Idle")
            if self.GroupBegin(self.ID_INLINE_BUTTONS, c4d.BFH_RIGHT, 2, 1, ""):
                self.AddButton(self.ID_BUTTON_STOP, c4d.BFH_FIT, name="Stop")
                self.AddButton(self.ID_BUTTON_PAUSE, c4d.BFH_FIT, name="Pause")
            self.GroupEnd()
        self.GroupEnd()

        if self._debug:
            self.AddSeparatorH(c4d.BFH_SCALEFIT)
            self.AddStaticText(0, c4d.BFH_LEFT, name="Signaling URL")
            self.AddEditText(self.ID_SIGNALING, c4d.BFH_SCALEFIT)
            self.AddStaticText(0, c4d.BFH_LEFT, name="Session ID")
            self.AddEditText(self.ID_SESSION, c4d.BFH_SCALEFIT)
            self.AddStaticText(0, c4d.BFH_LEFT, name="Pairing URL")
            self.AddEditText(self.ID_PAIRING, c4d.BFH_SCALEFIT)

        if self.GroupBegin(self.ID_QR_GROUP, c4d.BFH_SCALEFIT | c4d.BFV_SCALEFIT, 1, 0, ""):
            self.AddUserArea(self.ID_QR_AREA, c4d.BFH_SCALEFIT | c4d.BFV_SCALEFIT, 320, 320)
            self.AttachUserArea(self._qr_area, self.ID_QR_AREA)
            self.AddStaticText(self.ID_HELP_TEXT, c4d.BFH_SCALEFIT, name="")
        self.GroupEnd()

        if self.GroupBegin(self.ID_FRAMING_GROUP, c4d.BFH_SCALEFIT, 1, 0, "AR Framing"):
            self.GroupBorder(c4d.BORDER_GROUP_IN)
            self.GroupBorderSpace(6, 4, 6, 4)
            if self.GroupBegin(0, c4d.BFH_SCALEFIT, 3, 1, ""):
                self.AddCheckbox(self.ID_CHK_HORIZON_LOCK, c4d.BFH_LEFT, 0, 0, "Horizon Lock")
                self.AddCheckbox(self.ID_CHK_HEIGHT_LOCK, c4d.BFH_LEFT, 0, 0, "Height Lock")
                self.AddCheckbox(self.ID_CHK_TRIPOD, c4d.BFH_LEFT, 0, 0, "Tripod")
            self.GroupEnd()
            if self.GroupBegin(0, c4d.BFH_SCALEFIT, 3, 1, ""):
                self.AddButton(self.ID_BTN_RECENTER, c4d.BFH_SCALEFIT, name="Recenter")
                self.AddButton(self.ID_BTN_SET_ORIGIN, c4d.BFH_SCALEFIT, name="Set Origin")
                self.AddButton(self.ID_BTN_GO_ORIGIN, c4d.BFH_SCALEFIT, name="Go to Origin")
            self.GroupEnd()
        self.GroupEnd()

        if self.GroupBegin(self.ID_TAKES_GROUP, c4d.BFH_SCALEFIT, 1, 0, "Camera Takes"):
            self.GroupBorder(c4d.BORDER_GROUP_IN)
            self.GroupBorderSpace(6, 4, 6, 4)
            if self.GroupBegin(0, c4d.BFH_SCALEFIT, 2, 1, ""):
                self.AddCheckbox(self.ID_CHK_MANAGED_TAKES, c4d.BFH_LEFT, 0, 0, "Managed Takes")
                self.AddCheckbox(self.ID_CHK_CONTINUE_RECORDING, c4d.BFH_LEFT, 0, 0, "Continue Take")
            self.GroupEnd()
            if self.GroupBegin(0, c4d.BFH_SCALEFIT, 3, 1, ""):
                self.AddComboBox(self.ID_COMBO_TAKES, c4d.BFH_SCALEFIT)
                self.AddButton(self.ID_BTN_ACTIVATE_TAKE, c4d.BFH_FIT, name="Activate")
                self.AddButton(self.ID_BTN_DELETE_TAKE, c4d.BFH_FIT, name="Delete")
            self.GroupEnd()
            if self.GroupBegin(0, c4d.BFH_SCALEFIT, 2, 1, ""):
                self.AddEditText(self.ID_EDIT_TAKE_NAME, c4d.BFH_SCALEFIT)
                self.AddButton(self.ID_BTN_RENAME_TAKE, c4d.BFH_FIT, name="Rename")
            self.GroupEnd()
            if self.GroupBegin(0, c4d.BFH_SCALEFIT, 2, 1, ""):
                self.AddEditSlider(self.ID_SLIDER_SMOOTHING, c4d.BFH_SCALEFIT)
                self.AddButton(self.ID_BTN_APPLY_SMOOTH, c4d.BFH_FIT, name="Re-smooth")
            self.GroupEnd()
            if self.GroupBegin(0, c4d.BFH_SCALEFIT, 2, 1, ""):
                self.AddEditNumberArrows(self.ID_EDIT_FOCAL_MM, c4d.BFH_SCALEFIT)
                self.AddButton(self.ID_BTN_APPLY_FOCAL, c4d.BFH_FIT, name="Set Focal (mm)")
            self.GroupEnd()
        self.GroupEnd()

        if self.GroupBegin(0, c4d.BFH_SCALEFIT, 1, 1, ""):
            self.AddButton(self.ID_BTN_EXPORT_DIAG, c4d.BFH_SCALEFIT, name="Export Diagnostics")
        self.GroupEnd()

        if self._debug:
            if self.GroupBegin(0, c4d.BFH_SCALEFIT, 3, 0, ""):
                self.AddButton(self.ID_BUTTON_REFRESH, c4d.BFH_SCALEFIT, name="Refresh")
                self.AddButton(self.ID_BUTTON_COPY, c4d.BFH_SCALEFIT, name="Copy Pairing URL")
                self.AddButton(self.ID_BUTTON_OPEN_QR, c4d.BFH_SCALEFIT, name="Open QR File")
            self.GroupEnd()

        self.GroupEnd()
        return True

    def InitValues(self):
        self.SetTimer(500)
        self.HideElement(self.ID_INLINE_BUTTONS, True)
        self._framing_hidden = not self._debug
        self.HideElement(self.ID_FRAMING_GROUP, self._framing_hidden)
        self.SetFloat(self.ID_SLIDER_SMOOTHING, 0.35, min=0.0, max=1.0, step=0.05)
        self.SetFloat(self.ID_EDIT_FOCAL_MM, 35.0, min=1.0, max=1000.0, step=1.0)
        self._qr_hidden = False
        self._connected = False
        self.refresh_from_runtime()
        return True

    def DestroyWindow(self):
        self.SetTimer(0)
        # Stop the stream when closing the panel if no peer is connected.
        # If already streaming, keep it alive so closing the panel doesn't
        # interrupt an active session.
        if not self._connected:
            try:
                runtime = get_stream_runtime()
                if runtime.is_running():
                    runtime.stop_stream()
            except Exception:
                pass

    def Timer(self, msg):
        self.refresh_from_runtime()

    def Command(self, id, msg):
        runtime = get_stream_runtime()
        if id == self.ID_BUTTON_REFRESH:
            self.refresh_from_runtime()
            return True
        if id == self.ID_BUTTON_COPY:
            pairing_url = self.GetString(self.ID_PAIRING).strip()
            if pairing_url:
                try:
                    c4d.CopyStringToClipboard(pairing_url)
                except Exception:
                    pass
            return True
        if id == self.ID_BUTTON_OPEN_QR:
            if self._qr_svg_path and os.path.exists(self._qr_svg_path):
                try:
                    webbrowser.open("file://{0}".format(os.path.abspath(self._qr_svg_path)))
                except Exception:
                    pass
            return True
        if id == self.ID_BUTTON_STOP:
            if runtime.is_running():
                runtime.stop_stream()
            self.refresh_from_runtime()
            return True
        if id == self.ID_BUTTON_PAUSE:
            if runtime.is_running():
                if runtime.session.status.phase == SessionPhase.PAUSED:
                    runtime.resume_stream()
                else:
                    runtime.pause_stream()
            self.refresh_from_runtime()
            return True
        if id in (self.ID_CHK_HORIZON_LOCK, self.ID_CHK_HEIGHT_LOCK, self.ID_CHK_TRIPOD):
            runtime.actions.dispatch(
                "framing.set",
                {
                    "horizon_lock": bool(self.GetBool(self.ID_CHK_HORIZON_LOCK)),
                    "height_lock": bool(self.GetBool(self.ID_CHK_HEIGHT_LOCK)),
                    "tripod": bool(self.GetBool(self.ID_CHK_TRIPOD)),
                },
            )
            return True
        if id == self.ID_BTN_RECENTER:
            runtime.actions.dispatch("framing.recenter", {})
            return True
        if id == self.ID_BTN_SET_ORIGIN:
            runtime.actions.set_framing_home_from_pivot()
            self.refresh_from_runtime()
            return True
        if id == self.ID_BTN_GO_ORIGIN:
            runtime.actions.dispatch("framing.go_home", {})
            return True
        if id == self.ID_CHK_MANAGED_TAKES:
            runtime.actions.takes.managed_takes_enabled = bool(self.GetBool(self.ID_CHK_MANAGED_TAKES))
            return True
        if id == self.ID_CHK_CONTINUE_RECORDING:
            runtime.actions.takes.continue_recording_enabled = bool(self.GetBool(self.ID_CHK_CONTINUE_RECORDING))
            return True
        if id == self.ID_BTN_ACTIVATE_TAKE:
            take_id = self._selected_take_id()
            doc = c4d.documents.GetActiveDocument()
            cam = runtime.actions._live_control_scene_camera(doc)
            if take_id and doc is not None and cam is not None:
                runtime.actions.takes.activate_take(doc, cam, c4d, take_id)
                c4d.EventAdd()
            self.refresh_from_runtime()
            return True
        if id == self.ID_BTN_DELETE_TAKE:
            take_id = self._selected_take_id()
            doc = c4d.documents.GetActiveDocument()
            cam = runtime.actions._live_control_scene_camera(doc)
            if take_id and doc is not None and cam is not None:
                runtime.actions.takes.delete_take(doc, cam, c4d, take_id)
                c4d.EventAdd()
            self.refresh_from_runtime()
            return True
        if id == self.ID_BTN_RENAME_TAKE:
            take_id = self._selected_take_id()
            new_name = str(self.GetString(self.ID_EDIT_TAKE_NAME) or "").strip()
            doc = c4d.documents.GetActiveDocument()
            cam = runtime.actions._live_control_scene_camera(doc)
            if take_id and new_name and doc is not None and cam is not None:
                runtime.actions.takes.rename_take(doc, cam, c4d, take_id, new_name)
                c4d.EventAdd()
            self.refresh_from_runtime()
            return True
        if id == self.ID_BTN_EXPORT_DIAG:
            try:
                bundle_path = runtime.export_support_bundle()
                self._last_diag_export_msg = "Diagnostics saved: {0}".format(bundle_path)
                try:
                    c4d.CopyStringToClipboard(bundle_path)
                except Exception:
                    pass
            except Exception as exc:
                self._last_diag_export_msg = "Diagnostics export failed: {0}".format(exc)
            self.refresh_from_runtime()
            return True
        if id == self.ID_BTN_APPLY_SMOOTH:
            take_id = self._selected_take_id()
            if take_id:
                amount = float(self.GetFloat(self.ID_SLIDER_SMOOTHING))
                runtime.actions.reprocess_camera_take(take_id, smoothing=amount)
                c4d.EventAdd()
            return True
        if id == self.ID_BTN_APPLY_FOCAL:
            take_id = self._selected_take_id()
            if take_id:
                mm = float(self.GetFloat(self.ID_EDIT_FOCAL_MM))
                runtime.actions.reprocess_camera_take(take_id, focal_mode="CONSTANT", focal_constant=mm)
                c4d.EventAdd()
            return True
        return False

    def _selected_take_id(self):
        idx = int(self.GetInt32(self.ID_COMBO_TAKES))
        if 0 <= idx < len(self._take_ids):
            return self._take_ids[idx]
        return ""

    def _start_stream(self, runtime):
        session_id = os.environ.get("OMNISCIENT_SESSION_ID")
        if not session_id:
            session_id = "c4d-{0}".format(int(time.time()))
            os.environ["OMNISCIENT_SESSION_ID"] = session_id
        signaling_url = os.environ.get("OMNISCIENT_SIGNALING_URL")
        started = runtime.start_stream(signaling_url=signaling_url, session_id=session_id)
        if not started:
            logger.error(
                "Omniscient stream failed to start (phase=%s, last_error=%s)",
                runtime.session.status.phase.value,
                runtime.session.status.last_error,
            )

    def refresh_from_runtime(self):
        runtime = get_stream_runtime()
        snapshot = runtime.get_diagnostics_snapshot()
        session = snapshot.get("session", {})
        pairing = runtime.get_pairing_info() or {}

        phase = str(session.get("phase", "idle"))
        helper_running = bool(session.get("helper_running", False))
        webrtc_connected = bool(session.get("webrtc_connected", False))
        control_connected = bool(session.get("control_connected", False))
        last_error = str(session.get("last_error") or "")
        paused = (phase == "paused")
        streaming = webrtc_connected and not paused

        # Blender-style concise status with coloured dot indicator.
        green = c4d.Vector(0.2, 0.8, 0.2)
        amber = c4d.Vector(0.9, 0.7, 0.1)
        red = c4d.Vector(0.9, 0.2, 0.2)
        if phase == "error":
            self._status_dot.set_color(red)
            status_text = "Error: {0}".format(last_error or "stream startup failed")
        elif streaming:
            self._status_dot.set_color(green)
            status_text = "Streaming"
        elif paused:
            self._status_dot.set_color(amber)
            status_text = "Paused"
        elif helper_running:
            self._status_dot.set_color(amber)
            status_text = "Waiting for scan\u2026"
        elif runtime.is_running():
            self._status_dot.set_color(amber)
            status_text = "Starting\u2026"
        else:
            self._status_dot.set_color(None)
            status_text = "Idle"
        self.SetString(self.ID_STATUS, status_text)

        signaling_url = str(pairing.get("signaling_url") or session.get("signaling_url") or "")
        session_id = str(pairing.get("session_id") or session.get("session_id") or "")
        pairing_url = str(pairing.get("pairing_url") or "")
        qr_svg_path = str(pairing.get("qr_svg_path") or "")

        if self._debug:
            self.SetString(self.ID_SIGNALING, signaling_url)
            self.SetString(self.ID_SESSION, session_id)
            self.SetString(self.ID_PAIRING, pairing_url)
        self._qr_svg_path = qr_svg_path

        # Hold back the QR code if local signaling is still bound to loopback
        # (offline / Wi-Fi joining); show "Waiting for LAN…" until a LAN IP exists.
        sig_host = (urllib.parse.urlparse(signaling_url).hostname or "").strip().lower()
        loopback_only = sig_host in ("127.0.0.1", "localhost", "::1") and not has_usable_lan_ip(sig_host)
        effective_qr_url = "" if loopback_only else pairing_url
        if loopback_only:
            self._qr_area.set_placeholder_text("Waiting for LAN connection\u2026")
            if helper_running and not streaming and not paused and phase != "error":
                self.SetString(self.ID_STATUS, "Waiting for LAN\u2026")
        else:
            self._qr_area.set_placeholder_text("Scan the QR code in the Omniscient iOS app")

        if effective_qr_url != self._last_pairing_url:
            self._last_pairing_url = effective_qr_url
            self._qr_area.set_pairing_url(effective_qr_url)

        # Track connection state for DestroyWindow behaviour.
        self._connected = webrtc_connected

        # Show inline Stop/Pause only once connected; collapse QR at the same time.
        show_controls = streaming or paused
        needs_layout = False
        if show_controls != self._qr_hidden:
            self._qr_hidden = show_controls
            self.HideElement(self.ID_QR_GROUP, show_controls)
            self.HideElement(self.ID_INLINE_BUTTONS, not show_controls)
            needs_layout = True

        # Contextual AR Framing visibility: only show during active AR (or debug mode).
        show_framing = bool(self._debug or (streaming and runtime.actions.is_ar_active()))
        if (not show_framing) != self._framing_hidden:
            self._framing_hidden = not show_framing
            self.HideElement(self.ID_FRAMING_GROUP, self._framing_hidden)
            needs_layout = True

        if needs_layout:
            self.LayoutChanged(self.ID_GROUP_MAIN)

        self.SetString(self.ID_BUTTON_PAUSE, "Resume" if paused else "Pause")

        framing_ui = runtime.actions.framing.ui_snapshot()
        self.SetBool(self.ID_CHK_HORIZON_LOCK, bool(framing_ui.get("horizon_lock", False)))
        self.SetBool(self.ID_CHK_HEIGHT_LOCK, bool(framing_ui.get("height_lock", False)))
        self.SetBool(self.ID_CHK_TRIPOD, bool(framing_ui.get("tripod", False)))
        self.Enable(self.ID_BTN_GO_ORIGIN, bool(framing_ui.get("has_home", False)))
        self.SetBool(self.ID_CHK_MANAGED_TAKES, bool(runtime.actions.takes.managed_takes_enabled))
        self.SetBool(self.ID_CHK_CONTINUE_RECORDING, bool(runtime.actions.takes.continue_recording_enabled))

        doc = c4d.documents.GetActiveDocument()
        cam = runtime.actions._live_control_scene_camera(doc) if doc is not None else None
        takes = runtime.actions.takes.list_takes(cam, c4d) if cam is not None else []
        self._take_entries = takes
        sig = tuple((t.get("id"), t.get("name")) for t in takes)
        if sig != self._last_takes_signature:
            self._last_takes_signature = sig
            self._take_ids = [str(t.get("id", "")) for t in takes]
            self.FreeChildren(self.ID_COMBO_TAKES)
            for idx, item in enumerate(takes):
                label = str(item.get("name", "Take"))
                if item.get("raw_available"):
                    label += " [Raw]"
                self.AddChild(self.ID_COMBO_TAKES, idx, label)
            if self._take_ids:
                self.SetInt32(self.ID_COMBO_TAKES, len(self._take_ids) - 1)
                self.SetString(self.ID_EDIT_TAKE_NAME, str(takes[-1].get("name", "")))

        sel_idx = int(self.GetInt32(self.ID_COMBO_TAKES))
        selected_take = takes[sel_idx] if 0 <= sel_idx < len(takes) else None
        can_modify_take = bool(selected_take is not None and not selected_take.get("is_original"))
        self.Enable(self.ID_BTN_DELETE_TAKE, can_modify_take)
        self.Enable(self.ID_BTN_RENAME_TAKE, can_modify_take)
        self.Enable(self.ID_EDIT_TAKE_NAME, can_modify_take)

        if phase == "error":
            diag = runtime.get_reachability_diagnostics()
            guidance = diag.get("guidance") or []
            self.SetString(self.ID_HELP_TEXT, guidance[0] if guidance else "")
        elif self._last_diag_export_msg:
            self.SetString(self.ID_HELP_TEXT, self._last_diag_export_msg)
        else:
            self.SetString(self.ID_HELP_TEXT, "")


def open_stream_panel():
    global _stream_panel_dialog
    if _stream_panel_dialog is None:
        _stream_panel_dialog = OmniscientStreamPanelDialog()

    runtime = get_stream_runtime()
    if not runtime.is_running():
        session_id = os.environ.get("OMNISCIENT_SESSION_ID")
        if not session_id:
            session_id = "c4d-{0}".format(int(time.time()))
            os.environ["OMNISCIENT_SESSION_ID"] = session_id
        signaling_url = os.environ.get("OMNISCIENT_SIGNALING_URL")
        started = runtime.start_stream(signaling_url=signaling_url, session_id=session_id)
        if not started:
            logger.error(
                "Omniscient stream failed to start while opening panel (phase=%s, last_error=%s)",
                runtime.session.status.phase.value,
                runtime.session.status.last_error,
            )

    _stream_panel_dialog.Open(
        dlgtype=c4d.DLG_TYPE_ASYNC,
        pluginid=OMNISCIENT_STREAM_PANEL_COMMAND_ID,
        defaultw=400,
        defaulth=480,
    )
    _stream_panel_dialog.refresh_from_runtime()

class OmniscientPlugin(c4d.plugins.CommandData):
    def Execute(self, doc):
        omniscient_importer.main(doc)
        return True

class OmniFileLoader(c4d.plugins.SceneLoaderData):
    def Identify(self, node, name, probe, size):
        return name.lower().endswith('.omni')


    def Load(self, node, name, doc, filterflags, error, bt):
        omniscient_importer.import_omni_file(doc, name)
        return c4d.FILEERROR_NONE


class OmniscientStreamPanelCommand(c4d.plugins.CommandData):
    def Execute(self, doc):
        open_stream_panel()
        return True

def main():
    runtime = get_stream_runtime()
    atexit.register(runtime.shutdown)

    icon_path = os.path.join(parent_directory, "res", "icon.png")
    icon_bitmap = c4d.bitmaps.BaseBitmap()
    result, _ = icon_bitmap.InitWith(icon_path)
    if result != c4d.IMAGERESULT_OK:
        raise MemoryError("Failed to initialize BaseBitmap with icon.png.")

    # Register the Omniscient Message plugin
    if not c4d.plugins.RegisterMessagePlugin(
            id=OMNISCIENT_MESSAGE_ID,
            str="OmniscientMessage",
            info=0,
            dat=OmniscientMessage()):
        print("Failed to register OmniscientMessage plugin.")

    # Register the Omniscient Importer plugin
    if not c4d.plugins.RegisterCommandPlugin(
            id=PLUGIN_ID,
            str="Omniscient Importer",
            info=0,
            icon=icon_bitmap,
            help="Import files with the Omniscient Importer.",
            dat=OmniscientPlugin()):
        raise RuntimeError("Failed to register Omniscient Importer plugin.")

    if not c4d.plugins.RegisterCommandPlugin(
            id=OMNISCIENT_STREAM_PANEL_COMMAND_ID,
            str="Omniscient Stream",
            info=0,
            icon=icon_bitmap,
            help="Open Omniscient Stream with pairing QR and controls.",
            dat=OmniscientStreamPanelCommand()):
        print("Failed to register Omniscient Stream Panel command plugin.")

    # Register the OmniscientSceneControl Tag
    if not c4d.plugins.RegisterTagPlugin(
            id=OMNISCIENT_SCENE_CONTROL_TAG_ID,
            str="Omniscient",
            info=c4d.TAG_EXPRESSION | c4d.TAG_VISIBLE,
            g=OmniscientSceneControl,
            description="OmniscientSceneControl",
            icon=icon_bitmap):
        raise RuntimeError("Failed to register OmniscientSceneControl Tag.")

    # Register the .omni file loader
    if not c4d.plugins.RegisterSceneLoaderPlugin(
            id=OMNI_FILE_LOADER_ID,
            str="Omni File Loader",
            g=OmniFileLoader,
            info=0,
            description="Loads .omni files"):
        print("Failed to register Omni File Loader.")


def PluginMessage(mid, data):
    end_activity = getattr(c4d, "C4DPL_ENDACTIVITY", None)
    if end_activity is not None and mid == end_activity:
        try:
            get_stream_runtime().shutdown()
        except Exception:
            pass
    return False


if __name__ == "__main__":
    main()
