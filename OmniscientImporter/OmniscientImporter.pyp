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

        self.OffScreenOn()
        self.DrawSetPen(c4d.Vector(1.0, 1.0, 1.0))
        self.DrawRectangle(0, 0, width, height)

        if self._matrix is None:
            self.DrawSetPen(c4d.Vector(0.15, 0.15, 0.15))
            self.DrawText("QR unavailable", 8, 8)
            return

        border = 4
        modules = int(self._matrix.size + (border * 2))
        available_w = max(20, width - 16)
        available_h = max(20, height - 16)
        module_px = max(1, min(available_w // modules, available_h // modules))
        qr_px = modules * module_px
        offset_x = (width - qr_px) // 2
        offset_y = (height - qr_px) // 2

        self.DrawSetPen(c4d.Vector(1.0, 1.0, 1.0))
        self.DrawRectangle(offset_x, offset_y, offset_x + qr_px, offset_y + qr_px)

        self.DrawSetPen(c4d.Vector(0.0, 0.0, 0.0))
        for y in range(self._matrix.size):
            for x in range(self._matrix.size):
                if not self._matrix.get(x, y):
                    continue
                px = offset_x + (x + border) * module_px
                py = offset_y + (y + border) * module_px
                self.DrawRectangle(px, py, px + module_px - 1, py + module_px - 1)


class OmniscientStreamPanelDialog(c4d.gui.GeDialog):
    ID_GROUP_MAIN = 3000
    ID_STATUS = 3001
    ID_SIGNALING = 3002
    ID_SESSION = 3003
    ID_PAIRING = 3004
    ID_QR_PATH = 3005
    ID_QR_AREA = 3006
    ID_BUTTON_REFRESH = 3010
    ID_BUTTON_COPY = 3011
    ID_BUTTON_OPEN_QR = 3012
    ID_BUTTON_START_STOP = 3013
    ID_BUTTON_PAUSE_RESUME = 3014

    def __init__(self):
        super().__init__()
        self._qr_area = StreamQRUserArea()
        self._last_pairing_url = ""
        self._qr_svg_path = ""
        self._debug = os.environ.get("OMNISCIENT_C4D_STREAM_DEBUG", "0").strip().lower() in (
            "1", "true", "yes", "on",
        )

    def CreateLayout(self):
        self.SetTitle("Omniscient Stream")
        if not self.GroupBegin(self.ID_GROUP_MAIN, c4d.BFH_SCALEFIT | c4d.BFV_SCALEFIT, 1, 0, ""):
            return False
        self.GroupBorderSpace(10, 10, 10, 10)

        self.AddStaticText(self.ID_STATUS, c4d.BFH_SCALEFIT, name="Status: idle")
        self.AddSeparatorH(c4d.BFH_SCALEFIT)

        if self._debug:
            self.AddStaticText(0, c4d.BFH_LEFT, name="Signaling URL")
            self.AddEditText(self.ID_SIGNALING, c4d.BFH_SCALEFIT)
            self.AddStaticText(0, c4d.BFH_LEFT, name="Session ID")
            self.AddEditText(self.ID_SESSION, c4d.BFH_SCALEFIT)
            self.AddStaticText(0, c4d.BFH_LEFT, name="Pairing URL")
            self.AddEditText(self.ID_PAIRING, c4d.BFH_SCALEFIT)
            self.AddSeparatorH(c4d.BFH_SCALEFIT)

        self.AddUserArea(self.ID_QR_AREA, c4d.BFH_SCALEFIT | c4d.BFV_SCALEFIT, 320, 320)
        self.AttachUserArea(self._qr_area, self.ID_QR_AREA)
        self.AddSeparatorH(c4d.BFH_SCALEFIT)

        if self._debug:
            if self.GroupBegin(0, c4d.BFH_SCALEFIT, 3, 0, ""):
                self.AddButton(self.ID_BUTTON_REFRESH, c4d.BFH_SCALEFIT, name="Refresh")
                self.AddButton(self.ID_BUTTON_COPY, c4d.BFH_SCALEFIT, name="Copy Pairing URL")
                self.AddButton(self.ID_BUTTON_OPEN_QR, c4d.BFH_SCALEFIT, name="Open QR File")
            self.GroupEnd()

        if self.GroupBegin(0, c4d.BFH_SCALEFIT, 2, 0, ""):
            self.AddButton(self.ID_BUTTON_START_STOP, c4d.BFH_SCALEFIT, name="Start Stream")
            self.AddButton(self.ID_BUTTON_PAUSE_RESUME, c4d.BFH_SCALEFIT, name="Pause Stream")
        self.GroupEnd()

        self.GroupEnd()
        return True

    def InitValues(self):
        self.SetTimer(500)
        self.refresh_from_runtime()
        return True

    def DestroyWindow(self):
        self.SetTimer(0)
        # Keep the global dialog reference alive through close teardown.
        # Releasing the last Python ref inside this callback can race with
        # C4D's remaining close notifications on 2026 and crash in the Python bridge.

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
        if id == self.ID_BUTTON_START_STOP:
            if runtime.is_running():
                runtime.stop_stream()
            else:
                self._start_stream(runtime)
            self.refresh_from_runtime()
            return True
        if id == self.ID_BUTTON_PAUSE_RESUME:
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
        status_text = (
            "Status: {0} | helper={1} | webrtc={2} | control={3}".format(
                phase,
                "on" if helper_running else "off",
                "on" if webrtc_connected else "off",
                "on" if control_connected else "off",
            )
        )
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

        self.SetString(
            self.ID_BUTTON_START_STOP,
            "Stop Stream" if runtime.is_running() else "Start Stream",
        )
        self.SetString(
            self.ID_BUTTON_PAUSE_RESUME,
            "Resume Stream" if runtime.session.status.phase == SessionPhase.PAUSED else "Pause Stream",
        )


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
        defaultw=520,
        defaulth=760,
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
