import c4d
import os
import sys
import atexit
import time

# Add lib folder to the system path
current_path = os.path.abspath(__file__)
parent_directory = os.path.dirname(current_path)
lib_path = os.path.join(parent_directory, 'lib')
sys.path.insert(0, lib_path)

import OmniscientImporter as omniscient_importer
from OmniscientSceneControl import OmniscientSceneControl
from OmniscientMessage import OmniscientMessage
from stream.runtime import get_stream_runtime
from stream.models import SessionPhase

# Unique plugin IDs
PLUGIN_ID = 1063004
OMNISCIENT_SCENE_CONTROL_TAG_ID = 1063027;
OMNI_FILE_LOADER_ID = 1063022
OMNISCIENT_MESSAGE_ID = 1063029
OMNISCIENT_STREAM_COMMAND_ID = 1063032
OMNISCIENT_STREAM_PAUSE_COMMAND_ID = 1063033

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
                c4d.gui.MessageDialog("Omniscient stream stopped.")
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
            pairing = runtime.get_pairing_info() or {}
            signaling_url_display = pairing.get("signaling_url", signaling_url or "(not available)")
            session_id_display = pairing.get("session_id", session_id)
            pairing_url = pairing.get("pairing_url", "")
            qr_svg_path = pairing.get("qr_svg_path", "")
            c4d.gui.MessageDialog(
                "Omniscient stream started.\n\n"
                "Signaling URL: {0}\n"
                "Session ID: {1}\n\n"
                "Pairing URL:\n{2}\n\n"
                "QR SVG:\n{3}".format(
                    signaling_url_display,
                    session_id_display,
                    pairing_url or "(not available)",
                    qr_svg_path or "(not available)",
                )
            )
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
            str="Omniscient Stream",
            info=0,
            icon=icon_bitmap,
            help="Start/stop Omniscient iOS remote streaming.",
            dat=OmniscientStreamCommand()):
        print("Failed to register Omniscient Stream command plugin.")

    if not c4d.plugins.RegisterCommandPlugin(
            id=OMNISCIENT_STREAM_PAUSE_COMMAND_ID,
            str="Omniscient Stream Pause/Resume",
            info=0,
            icon=icon_bitmap,
            help="Pause or resume Omniscient iOS remote streaming.",
            dat=OmniscientStreamPauseCommand()):
        print("Failed to register Omniscient Stream Pause/Resume command plugin.")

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

if __name__ == "__main__":
    main()
