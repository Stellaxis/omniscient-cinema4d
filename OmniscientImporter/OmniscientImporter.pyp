import c4d
import os
import sys
import atexit
import time
import webbrowser

# Add lib folder to the system path
current_path = os.path.abspath(__file__)
parent_directory = os.path.dirname(current_path)
lib_path = os.path.join(parent_directory, 'lib')
sys.path.insert(0, lib_path)

import OmniscientImporter as omniscient_importer
from OmniscientSceneControl import OmniscientSceneControl
from OmniscientMessage import OmniscientMessage
from stream import qr_qrcodegen
from stream.runtime import get_stream_runtime
from stream.models import SessionPhase

# Unique plugin IDs
PLUGIN_ID = 1063004
OMNISCIENT_SCENE_CONTROL_TAG_ID = 1063027;
OMNI_FILE_LOADER_ID = 1063022
OMNISCIENT_MESSAGE_ID = 1063029
OMNISCIENT_STREAM_COMMAND_ID = 1063032
OMNISCIENT_STREAM_PAUSE_COMMAND_ID = 1063033
OMNISCIENT_STREAM_PANEL_COMMAND_ID = 1063034


_stream_panel_dialog = None


class StreamQRUserArea(c4d.gui.GeUserArea):
    def __init__(self):
        super().__init__()
        self._pairing_url = ""
        self._matrix = None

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
            except Exception:
                self._matrix = None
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
            self.DrawText("Scan the QR code in the Omniscient iOS app", 8, height // 2 - 6)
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

    def __init__(self):
        super().__init__()
        self._qr_area = StreamQRUserArea()
        self._status_dot = StatusDotUserArea()
        self._last_pairing_url = ""
        self._qr_svg_path = ""
        self._qr_hidden = False
        self._connected = False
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
        return False

    def _start_stream(self, runtime):
        session_id = os.environ.get("OMNISCIENT_SESSION_ID")
        if not session_id:
            session_id = "c4d-{0}".format(int(time.time()))
            os.environ["OMNISCIENT_SESSION_ID"] = session_id
        signaling_url = os.environ.get("OMNISCIENT_SIGNALING_URL")
        runtime.start_stream(signaling_url=signaling_url, session_id=session_id)

    def refresh_from_runtime(self):
        runtime = get_stream_runtime()
        snapshot = runtime.get_diagnostics_snapshot()
        session = snapshot.get("session", {})
        pairing = runtime.get_pairing_info() or {}

        phase = str(session.get("phase", "idle"))
        helper_running = bool(session.get("helper_running", False))
        webrtc_connected = bool(session.get("webrtc_connected", False))
        control_connected = bool(session.get("control_connected", False))
        paused = (phase == "paused")
        streaming = webrtc_connected and not paused

        # Blender-style concise status with coloured dot indicator.
        green = c4d.Vector(0.2, 0.8, 0.2)
        amber = c4d.Vector(0.9, 0.7, 0.1)
        if streaming:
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

        if pairing_url != self._last_pairing_url:
            self._last_pairing_url = pairing_url
            self._qr_area.set_pairing_url(pairing_url)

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
        if needs_layout:
            self.LayoutChanged(self.ID_GROUP_MAIN)

        self.SetString(self.ID_BUTTON_PAUSE, "Resume" if paused else "Pause")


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
        runtime.start_stream(signaling_url=signaling_url, session_id=session_id)

    _stream_panel_dialog.Open(
        dlgtype=c4d.DLG_TYPE_ASYNC,
        pluginid=OMNISCIENT_STREAM_PANEL_COMMAND_ID,
        defaultw=400,
        defaulth=480,
    )
    _stream_panel_dialog.refresh_from_runtime()

class OmniscientImporterPlugin(c4d.plugins.CommandData):
    def Execute(self, doc):
        omniscient_importer.main(doc)
        return True

class OmniFileLoader(c4d.plugins.SceneLoaderData):
    def Identify(self, node, name, probe, size):
        return name.lower().endswith('.omni')


    def Load(self, node, name, doc, filterflags, error, bt):
        omniscient_importer.import_omni_file(doc, name)
        return c4d.FILEERROR_NONE


class OmniscientStreamCommand(c4d.plugins.CommandData):
    def Execute(self, doc):
        runtime = get_stream_runtime()
        if runtime.is_running():
            ok = runtime.stop_stream()
            if ok:
                open_stream_panel()
            else:
                c4d.gui.MessageDialog("Omniscient stream stop reported an error. Check the console logs.")
            return True

        session_id = os.environ.get("OMNISCIENT_SESSION_ID")
        if not session_id:
            session_id = "c4d-{0}".format(int(time.time()))
            os.environ["OMNISCIENT_SESSION_ID"] = session_id

        signaling_url = os.environ.get("OMNISCIENT_SIGNALING_URL")
        ok = runtime.start_stream(signaling_url=signaling_url, session_id=session_id)
        if ok:
            open_stream_panel()
        else:
            snapshot = runtime.get_diagnostics_snapshot()
            session = snapshot.get("session", {})
            diagnostics = snapshot.get("diagnostics", {})
            last_error = (
                session.get("last_error")
                or diagnostics.get("last_error")
                or "Unknown startup error (check C4D console)."
            )
            helper_executable = runtime.helper_process.config.executable_path
            signaling_hint = signaling_url or runtime.session.config.signaling_url or "(default)"

            c4d.gui.MessageDialog(
                "Failed to start Omniscient stream.\n\n"
                "Error: {0}\n"
                "Helper executable: {1}\n"
                "Signaling URL: {2}\n\n"
                "Set OMNISCIENT_HELPER_BIN or OMNISCIENT_HELPER_DIR if auto-discovery is unavailable.".format(
                    last_error,
                    helper_executable,
                    signaling_hint,
                )
            )
        return True


class OmniscientStreamPauseCommand(c4d.plugins.CommandData):
    def Execute(self, doc):
        runtime = get_stream_runtime()
        if not runtime.is_running():
            c4d.gui.MessageDialog("Omniscient stream is not running.")
            return True

        if runtime.session.status.phase == SessionPhase.PAUSED:
            ok = runtime.resume_stream()
            c4d.gui.MessageDialog(
                "Omniscient stream resumed." if ok else "Failed to resume Omniscient stream."
            )
        else:
            ok = runtime.pause_stream()
            c4d.gui.MessageDialog(
                "Omniscient stream paused." if ok else "Failed to pause Omniscient stream."
            )
        return True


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
            dat=OmniscientImporterPlugin()):
        raise RuntimeError("Failed to register Omniscient Importer plugin.")

    # Register stream start/stop command
    if not c4d.plugins.RegisterCommandPlugin(
            id=OMNISCIENT_STREAM_COMMAND_ID,
            str="Omniscient Stream Toggle",
            info=0,
            icon=icon_bitmap,
            help="Start/stop Omniscient iOS remote streaming.",
            dat=OmniscientStreamCommand()):
        print("Failed to register Omniscient Stream Toggle command plugin.")

    if not c4d.plugins.RegisterCommandPlugin(
            id=OMNISCIENT_STREAM_PAUSE_COMMAND_ID,
            str="Omniscient Stream Pause/Resume",
            info=0,
            icon=icon_bitmap,
            help="Pause or resume Omniscient iOS remote streaming.",
            dat=OmniscientStreamPauseCommand()):
        print("Failed to register Omniscient Stream Pause/Resume command plugin.")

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
