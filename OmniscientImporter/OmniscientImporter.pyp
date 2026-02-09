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

# Unique plugin IDs
PLUGIN_ID = 1063004
OMNISCIENT_SCENE_CONTROL_TAG_ID = 1063027;
OMNI_FILE_LOADER_ID = 1063022
OMNISCIENT_MESSAGE_ID = 1063029
OMNISCIENT_STREAM_COMMAND_ID = 1063032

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

        signaling_url = os.environ.get("OMNISCIENT_SIGNALING_URL", "https://omniscient-app.com")
        ok = runtime.start_stream(signaling_url=signaling_url, session_id=session_id)
        if ok:
            c4d.gui.MessageDialog(
                "Omniscient stream started.\n\nSignaling URL: {0}\nSession ID: {1}".format(
                    signaling_url, session_id
                )
            )
        else:
            c4d.gui.MessageDialog(
                "Failed to start Omniscient stream.\nSet OMNISCIENT_HELPER_BIN / OMNISCIENT_SIGNALING_URL and retry."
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
