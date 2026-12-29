import c4d
import hashlib
import sys
import os
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

def _frame_digest(loader, index):
    # MovieLoader reuses the same bitmap on Read. Consume every RGB row now,
    # including small changes outside the image center, with one row of scratch.
    result, bitmap = loader.Read(index)
    if result != c4d.IMAGERESULT_OK or bitmap is None:
        return None
    width, height = bitmap.GetBw(), bitmap.GetBh()
    if width <= 0 or height <= 0:
        return None
    row = bytearray(width * 3)
    digest = hashlib.sha256()
    for y in range(height):
        bitmap.GetPixelCnt(0, y, width, row, 3, c4d.COLORMODE_RGB, c4d.PIXELCNT_0)
        digest.update(row)
    return digest.digest()


def detect_movie_frame_offset(loader, frame_count, fps):
    """Probe the open macOS decoder before normalizing its raw float rate."""
    if sys.platform != "darwin" or frame_count < 2 or not fps:
        return 0
    # At 24000/1001, an upward-rounded float can seek just before each PTS.
    # A lower rate (including some remuxes) does not have a uniform offset.
    if not 0 < fps - 24000 / 1001 < 0.0001:
        return 0
    try:
        first = _frame_digest(loader, 0)
        if first is None or first != _frame_digest(loader, 1):
            return 0
        # Fades can repeat at either end. Require exactly one extra readable
        # index, independent of how many black frames the source contains.
        result, last = loader.Read(frame_count)
        if result != c4d.IMAGERESULT_OK or last is None:
            return 0
        result, past_end = loader.Read(frame_count + 1)
        # MovieLoader reports end of stream as MISC_ERROR on macOS.
        return int(result == c4d.IMAGERESULT_MISC_ERROR and past_end is None)
    except Exception:
        logger.warning("Movie frame probe failed, using standard timing", exc_info=True)
        return 0


def get_movie_info(video_path: str, *, include_offset=False):
    """Return (count, fps), optionally with a verified decoder offset, or None."""
    loader = c4d.bitmaps.MovieLoader()
    if not loader.Open(video_path):
        logger.error("Failed to open video file: {}".format(video_path))
        return None
    try:
        count, fps = loader.GetInfo()
        if include_offset:
            return count, fps, detect_movie_frame_offset(loader, count, fps)
        return count, fps
    finally:
        loader.Close()


def calculate_and_set_frame_range(shader: c4d.BaseShader, video_path: str, doc: c4d.documents.BaseDocument, movie_info=None, frame_offset=0):
    """
    Calculates and sets the frame range for the video texture shader based on the actual video file.
    
    Parameters:
    - shader: The shader to set frame range for.
    - video_path: The path to the video file.
    - doc: The active Cinema 4D document.
    """
    # Reuse metadata when provided to avoid reopening the movie.
    if movie_info is None:
        info = get_movie_info(video_path, include_offset=True)
        if info:
            movie_info, frame_offset = info[:2], info[2]
    if not movie_info:
        logger.error("Unable to get movie info for path: {}".format(video_path))
        return

    frame_count, fps = movie_info

    # Set the timing mode to 'Range'
    shader[c4d.BITMAPSHADER_TIMING_MODE] = c4d.BITMAPSHADER_TIMING_MODE_SIMPLE
    shader[c4d.BITMAPSHADER_TIMING_TIMING] = c4d.BITMAPSHADER_TIMING_TIMING_AREA

    # Range maps movie frames 0..N-1 onto document frames 1..N. Movie FPS
    # describes the source only and is not a BaseTime denominator.
    project_fps = doc.GetFps()
    shader[c4d.BITMAPSHADER_TIMING_RANGEFROM] = c4d.BaseTime(1, project_fps)
    shader[c4d.BITMAPSHADER_TIMING_RANGETO] = c4d.BaseTime(frame_count, project_fps)

    # Set the movie start frame and end frame
    shader[c4d.BITMAPSHADER_TIMING_FROM] = frame_offset
    shader[c4d.BITMAPSHADER_TIMING_TO] = frame_count - 1 + frame_offset

    # Set the shader fps to match the video fps
    shader[c4d.BITMAPSHADER_TIMING_FPS] = float(fps)

def create_background_with_video_material(doc, video_path: str, movie_info=None, frame_offset=0):
    # First, create the video material
    material = create_video_material(video_path, doc, movie_info=movie_info, frame_offset=frame_offset)
    if material is None:
        logger.error("Failed to create material from video.")
        return False

    # Now create the background object and apply the material
    background = c4d.BaseObject(c4d.Obackground)
    if not background:
        logger.error("Failed to create a new background object.")
        return False

    textureTag = c4d.TextureTag()
    if not textureTag:
        logger.error("Failed to create a new texture tag.")
        return False

    textureTag.SetMaterial(material)
    textureTag[c4d.TEXTURETAG_PROJECTION] = c4d.TEXTURETAG_PROJECTION_FRONTAL
    background.InsertTag(textureTag)
    background.SetName('Background_Omni')
    doc.InsertObject(background)

    return True

def create_video_material(video_path: str, doc: c4d.documents.BaseDocument, movie_info=None, frame_offset=0):
    video_filename = os.path.basename(video_path)
    material_name = "Omni_{}".format(video_filename)

    mat = c4d.BaseMaterial(c4d.Mmaterial)
    if not mat:
        logger.error("Failed to create a new material.")
        return None

    mat.SetName(material_name)
    mat[c4d.MATERIAL_USE_COLOR] = False
    mat[c4d.MATERIAL_USE_REFLECTION] = False
    mat[c4d.MATERIAL_USE_LUMINANCE] = True

    shader = c4d.BaseShader(c4d.Xbitmap)
    if not shader:
        logger.error("Failed to create a shader.")
        return None
    shader[c4d.BITMAPSHADER_FILENAME] = video_path
    shader[c4d.BITMAPSHADER_COLORPROFILE] = c4d.BITMAPSHADER_COLORPROFILE_SRGB

    # Additional shader settings for timing
    calculate_and_set_frame_range(shader, video_path, doc, movie_info=movie_info, frame_offset=frame_offset)

    mat.InsertShader(shader)
    mat[c4d.MATERIAL_LUMINANCE_SHADER] = shader

    mat[c4d.MATERIAL_PREVIEWSIZE] = c4d.MATERIAL_PREVIEWSIZE_512
    mat[c4d.MATERIAL_ANIMATEPREVIEW] = True

    mat.SetParameter(c4d.MATERIAL_GLOBALILLUM_GENERATE, False, c4d.DESCFLAGS_SET_0)
    mat.SetParameter(c4d.MATERIAL_GLOBALILLUM_RECEIVE, False, c4d.DESCFLAGS_SET_0)
    mat.SetParameter(c4d.MATERIAL_CAUSTICS_GENERATE, False, c4d.DESCFLAGS_SET_0)
    mat.SetParameter(c4d.MATERIAL_CAUSTICS_RECEIVE, False, c4d.DESCFLAGS_SET_0)

    doc.InsertMaterial(mat)

    return mat
