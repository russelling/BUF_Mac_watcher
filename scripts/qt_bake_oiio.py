"""
qt_bake_oiio.py

License-free QT bake using OpenImageIO (oiiotool) + FFmpeg.
Handles both shot renders and asset turntable renders.

Usage:
    python3 qt_bake_oiio.py <flag_json_path> <output_path_1> [<output_path_2> ...]

Color pipeline (identical to Nuke bake):
    ACEScg -> LogC4 -> CDL (if present) -> Show LUT -> Rec.709

Slate frame:
    - Black background
    - Show logo (top-left)
    - Context-aware text block:
        Shot:  Episode / Scene / Shot / Step / Version / Artist / Date /
               Frame Range / Start TC / Submitted For / Description
        Asset: Asset Type / Asset / Step / Version / Artist / Date /
               Submitted For / Description

Framing mask:
    Semi-transparent 2.39 letterbox (50% black) over the 16:9 frame, so
    review can still see what falls outside the frame line. Disable or
    retune per-flag with aspect_mask / aspect_mask_ratio /
    aspect_mask_opacity.

Burn-ins on every frame (drawn on top of the mask):
    Upper left:    "In House - {artist}"  (shots)
                   "{asset_type} - {asset}"  (assets)
    Upper center:  date
    Upper right:   source timecode (HH:MM:SS:FF), anchored to start_timecode
                   Directly below it: two small status dots reporting
                   whether the per-shot CDL and the LUT were actually found
                   and applied for this bake.
                     green  - stage found on disk and applied
                     yellow - stage intentionally disabled (color_pipe flag)
                     red    - stage expected but NOT found (ungraded /
                              un-LUT'd - this QT does not reflect final look)
                   The CDL dot is omitted on asset turntables (no per-shot
                   CDL concept there). Both dots are omitted on skip_color /
                   movie-passthrough bakes (no OCIO pipe runs at all).
    Lower left:    "{shot}_{step}_v{version}"  or  "{asset}_{step}_v{version}"
    Bottom center: source frame number

Requires:
    brew install ffmpeg openimageio

FLAG SCHEMA (2026-06-17): consumes the render-complete flag written by
render_complete_callback.py. Key fields used here:
    frame_first, frame_last   - actual rendered frame numbers (ints)
    start_timecode            - source TC at frame_first, "HH:MM:SS:FF", or
                                null if the render carried no embedded TC
    exr_path_pattern          - macOS-resolved EXR pattern (with %04d or ####)
    cut_in, cut_out           - edit range (currently informational here)
    shot_code, episode, scene, step, version, artist, date,
    submitted_for, description
"""

import datetime
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import concurrent.futures  # STUDIO_QT_PARALLEL_FRAMES_2026_12_18
try:  # STUDIO_QT_STATUS_2026_12_18 -- progress for Buffalo Farm; optional
    import qt_status as _qt_status
except Exception:
    _qt_status = None
_STATUS_KEY = None   # set by main() from the flag's name


def _status_stage(stage):
    if _qt_status is not None and _STATUS_KEY:
        _qt_status.update(_STATUS_KEY, stage=stage)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Show LUT (the fallback when a shot has no LUT of its own)
# ---------------------------------------------------------------------------
# Resolution order, most specific first:
#
#   1. flag["show_lut_path"]  - an explicit path resolved upstream. This is the
#      contract to prefer: whoever writes the flag runs inside a Toolkit
#      context and can resolve the config's own template, while this script
#      runs headless outside one. Nothing writes it yet - the Nuke hook needs
#      a matching change in FlowTrackingConfig - but it is honoured the day it
#      appears.
#   2. flag["camera"]         - mapped through SHOW_LUTS_BY_CAMERA below.
#   3. SHOW_LUT_PATH          - the default, ARRI.
#
# NOTE (2026-09-11): the old value pointed at
#   shots/_globals/LUT/260629/s3LUT/ARRILogC4_SEV_S3_V3_digital_p1s_R709.cube
# which does not exist - the folder is "luts" (lowercase, plural) and that V3
# package has since been moved under luts/OLD/. So this fallback has been
# missing on every bake, and any shot without its own LUT fell through to the
# generic display transform instead of the show look. Now points at the V4
# package.
SHOW_LUT_DIR = (
    "/Volumes/atv-post-lucid3/atv-buffalo-s03/buffalo_vfx/shots/_globals/luts"
)

# Camera -> show LUT. Keys are matched case-insensitively against the flag's
# "camera" value, and any of the aliases hits the same entry, so "ALEXA 35",
# "arri" and "alexa35" all resolve.
#
# Only cameras with a LUT actually on the share are listed. A camera that is
# not in this map logs loudly and falls back to SHOW_LUT_PATH rather than
# silently baking the wrong look.
#
# The Nikon ZR records R3D with RED colour science (Nikon acquired RED in
# 2024), so it takes the RED LUT rather than needing one of its own. It used
# to be missing from this table entirely, which meant a ZR render fell through
# to the ARRI default and baked the wrong look while only logging a warning.
# shows/lucid_s3.yml maps it the same way; keep the two in step.
# CAMERA_LOG_SPACE_2026_10_27: each alias set is named once and shared by
# SHOW_LUTS_BY_CAMERA and CAMERA_LOG_SPACES below, so the two cannot drift.
CAMERA_ALIASES_ARRI = ("arri", "alexa", "alexa35", "alexa 35", "logc4",
                       "arrilogc4")
CAMERA_ALIASES_RED = ("red", "log3g10", "redlog3g10",
                      "nikon", "zr", "nikonzr", "nikon zr")
CAMERA_ALIASES_SONY = ("sony", "venice", "slog3", "sonyslog3")
# DJI Zenmuse X5S / X7 -- D-Log on D-Gamut (the "DJI Cinema Color System").
# DJI's D-Log/D-Gamut white paper states the curve against the X5S. The
# ORIGINAL Inspire 1 Zenmuse X5 shot an earlier D-Log with no D-Gamut; if a
# plate is from that camera, this mapping is an approximation -- check it.
CAMERA_ALIASES_DJI = ("dji", "dlog", "d-log", "djidlog", "dji dlog",
                      "dji d-log", "zenmuse", "x5", "x5s", "zenmusex5",
                      "zenmuse x5", "zenmusex5s", "zenmuse x5s")

SHOW_LUTS_BY_CAMERA = {
    CAMERA_ALIASES_ARRI:
        "Buffalo_V4_LUT_20260720/ARRILogC4_SEV_S3_V4_R709.cube",
    CAMERA_ALIASES_RED:
        "Buffalo_V4_LUT_20260720/REDLog3G10RWG_SEV_S3_V4_R709.cube",
    CAMERA_ALIASES_SONY:
        "Slog3SG3CV_gm5_SEV_S3_V4_R709.cube",
    # DJI's own technical "D-Log to Rec709" 33^3 LUT (DJI download, 2017).
    # It is NOT the show look -- there is no DJI version of the V4 package.
    # A shot that should carry the show look instead can set show_lut_path.
    CAMERA_ALIASES_DJI:
        "D-Log to Rec709.cube",
}

# Camera -> the log space the CDL and LUT are applied in. Each show LUT
# expects its OWN camera's log; until 2026-10-27 every camera got LogC4.
# Measured with the real .cube files, ACES 18% grey -> Rec.709 code value:
#
#                       fed LogC4     fed its own log
#   ARRI  V4 LUT          0.336           0.336
#   RED   V4 LUT          0.185           0.337
#   Sony  V4 LUT          0.097           0.336
#   DJI   D-Log LUT       0.194           0.401   (DJI's look, not the show's)
#
# So the RED/Sony rows were one to two stops dark whenever "camera" was set.
# Nothing wrote "camera" into a flag at the time, so no QT was affected.
# These are ocio://studio-config-latest aliases (v4.0.0 under OCIO 2.5);
# dlog_dgamut does not exist in configs older than v4.0.0.
CAMERA_LOG_SPACES = {
    CAMERA_ALIASES_ARRI: "arri_logc4",
    CAMERA_ALIASES_RED:  "log3g10_redwidegamutrgb",
    CAMERA_ALIASES_SONY: "slog3_sgamut3cine",
    CAMERA_ALIASES_DJI:  "dlog_dgamut",
}

SHOW_LUT_PATH = os.path.join(
    SHOW_LUT_DIR, "Buffalo_V4_LUT_20260720/ARRILogC4_SEV_S3_V4_R709.cube"
)
LOGO_PATH = (
    "/Volumes/atv-post-lucid3/atv-buffalo-s03/buffalo_vfx/shots/_globals/logo/teardrop_blk1.png"
)

OIIOTOOL = "/opt/homebrew/bin/oiiotool"

# STUDIO_QT_PARALLEL_FRAMES_2026_12_18 -- parallel frame bake.
# Frames are independent, so they are baked by a pool of workers. Count:
# env BUF_QT_BAKE_WORKERS, else half the cores, at most 8. 1 = the old serial
# loop. Each oiiotool gets --threads = cores / workers (see run()).
BAKE_WORKERS_ENV = "BUF_QT_BAKE_WORKERS"
BAKE_WORKERS_MAX_DEFAULT = 8
# Set by bake_sequence() for the duration of the frame loop only.
_OIIO_THREAD_ARGS = []
# oiiotool args that drop unused channels straight after the read; set by
# bake_sequence() from the first frame. [] = read as before.
_EARLY_CHANNEL_ARGS = []


def bake_workers():
    """How many frames to bake at once."""
    raw = os.environ.get(BAKE_WORKERS_ENV, "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            print("[qt_bake_oiio] WARNING: %s=%r is not a number; using the "
                  "default" % (BAKE_WORKERS_ENV, raw))
    cores = os.cpu_count() or 2
    return max(1, min(BAKE_WORKERS_MAX_DEFAULT, cores // 2))


def early_channel_args(exr_path):
    """['--ch', 'R,G,B[,A]'] when the EXR has more channels than that, else [].

    Read from the first frame once per sequence. Never raises: anything
    unexpected (no R,G,B by those names, unreadable header) returns [] and the
    bake reads every channel exactly as it always has.
    """
    try:
        result = subprocess.run([OIIOTOOL, "--info", "-v", exr_path],
                                capture_output=True, text=True)
    except Exception as exc:
        print("[qt_bake_oiio] Channels: could not read %s (%s); reading all"
              % (exr_path, exc))
        return []
    m = re.search(r"channel list:\s*(.+)", result.stdout)
    if not m:
        return []
    names = [n.strip() for n in m.group(1).split(",") if n.strip()]
    if not all(c in names for c in ("R", "G", "B")):
        print("[qt_bake_oiio] Channels: no plain R,G,B in %s; reading all"
              % (names,))
        return []
    keep = ["R", "G", "B"] + (["A"] if "A" in names else [])
    if len(names) <= len(keep):
        return []
    print("[qt_bake_oiio] Channels: %d in the EXR, keeping %s from the read"
          % (len(names), ",".join(keep)))
    return ["--ch", ",".join(keep)]

# Point at the ffmpeg-full formula, NOT /opt/homebrew/bin/ffmpeg. The
# regular Homebrew 'ffmpeg' formula is built WITHOUT freetype, so it lacks the
# 'drawtext' filter the slate and burn-ins require. 'ffmpeg-full' includes it.
# The /opt/homebrew/opt/ffmpeg-full symlink is formula-locked (it can only
# ever resolve to ffmpeg-full's active keg, never a different ffmpeg) but is
# version-independent, so brew upgrades and fresh installs never break it.
FFMPEG = "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"

OCIO_CONFIG = "ocio://studio-config-latest"

# Use the config's SPACE-FREE aliases, not the display names. oiiotool
# tokenizes positional colorspace arguments on whitespace, so a name like
# "ARRI LogC4" is misread as two arguments ("ARRI" + "LogC4"). The aliases
# below (from the config inventory) avoid that entirely.
#
# NOTE on the LogC4 step: arri_logc4 is the FULL "ARRI LogC4" colorspace
# (LogC4 curve + ARRI Wide Gamut 4 primaries), a deliberate choice that
# differs from the Nuke setup's curve-only "Input - ARRI - Curve - LogC4".
# If the show .cube LUT expects curve-on-AP1, revisit this.
# SOURCE COLOURSPACE. Read this before changing it.
#
# `aces_interchange` is a ROLE in ocio://studio-config-latest and resolves to
# ACES2065-1 -- AP0 primaries. ACEScg is AP1. They share a white point, so
# neutrals convert identically and only saturated colour moves; that is why
# reading one as the other produced a QT that was "slightly off" against
# dailies for a long time without anyone being able to point at it. Measured
# in LogC4 code value: neutral 18% 0.0000, skin 0.0155, foliage 0.0249,
# saturated red 0.0298, sky blue 0.0686.
#
# The producers do not all write the same space, so this is resolved per flag
# by source_colorspace() rather than being one constant for everything:
#   shots            -> OCIO_SOURCE_SHOT        (aces_interchange)
#   asset turntables -> OCIO_SOURCE_TURNTABLE   (ACEScg - what ingest writes)
#   any flag with "source_colorspace" -> that, outright
OCIO_SOURCE_SHOT      = "aces_interchange"   # = ACES2065-1, AP0
OCIO_SOURCE_TURNTABLE = "ACEScg"             # AP1

# Kept so anything still referencing the old name keeps working. Do not use it
# for new code - ask source_colorspace(data) instead.
OCIO_ACESCG = "ACEScg"        # alias of "ACEScg" (no space anyway)

OCIO_LOGC4  = "arri_logc4"    # alias of "ARRI LogC4"

# Fallback when SHOW_LUT_PATH is missing: the Studio config expresses Rec.709
# output as a display + view. These contain spaces and the config provides no
# space-free aliases for them. They are passed as separate --ociodisplay
# trailing arguments, which SHOULD be fine - but this path is UNTESTED (it
# only fires when the show LUT is missing). If it errors on the spaces like
# --colorconvert did, the alternative is to apply the display via a different
# mechanism. Test by temporarily renaming the show LUT.
OCIO_REC709_DISPLAY = "Gamma 2.2 Rec.709 - Display"
OCIO_REC709_VIEW    = "ACES 2.0 - SDR 100 nits (Rec.709)"

# ---------------------------------------------------------------------------
# Frame rate: TIMECODE rate and PLAYBACK rate are different numbers
# ---------------------------------------------------------------------------
#
# The show delivers at 23.976. Its timecode is NON-DROP-FRAME counted at 24
# frames per timecode-second -- frames run 00..23 and the clock drifts against
# wall time. That is the standard for 23.976, not a rounding error.
#
# So FPS stays 24. It is the TIMECODE rate, and three functions below
# (timecode_from_frame, tc_to_frames, frames_to_tc) do integer // and % with
# it; a fractional value there returns fractional frame counts. ffmpeg's
# drawtext `timecode_rate` also takes it, formatted with %d -- 23.976 would
# silently become 23 and the burn-in clock would run wrong.
FPS = 24

# The PLAYBACK rate, used only for encoding. Passed to ffmpeg as an exact
# rational: "-r 24000/1001" writes 23.976023976..., while "-r 23.976" writes
# 23976/1000, a subtly different rate some tools flag as a mismatch.
PLAYBACK_FPS = "24000/1001"
PLAYBACK_FRAME_DURATION = 1001.0 / 24000     # 0.0417083... seconds

# Fixed final delivery size for ALL QTs. Every output is exactly this size
# regardless of source resolution or squeeze: the image is scaled to fill the
# WIDTH and then centre cropped (taller sources) or letterboxed (wider ones).
# See framing_plan().
DELIVERY_WIDTH = 1920
DELIVERY_HEIGHT = 1080

# ---------------------------------------------------------------------------
# Web review proxy (h264 .mp4)
# ---------------------------------------------------------------------------
# ProRes 422 HQ is the DELIVERABLE - it is what lands in the shot review
# folder and the editorial drop, and what sg_path_to_movie points at. It is a
# poor thing to hand ShotGrid, though: ~220 Mbit/s means a modest shot is
# hundreds of MB, uploads are slow and failure-prone, and ShotGrid only
# transcodes it down to h264 for the web player anyway.
#
# So every bake also writes a small h264 sibling next to the primary output
# (same stem, .mp4) purely for ShotGrid to ingest. qt_watcher uploads THAT to
# sg_uploaded_movie. Nothing editorial receives changes.
#
# yuv420p and +faststart are both load-bearing: 10-bit 4:2:2 will not play in
# browsers, and without faststart the moov atom trails the media so players
# cannot start until the whole file is fetched.
REVIEW_PROXY_ENABLED_DEFAULT = True
REVIEW_PROXY_EXT = ".mp4"
REVIEW_PROXY_CRF = "18"          # visually near-transparent for review
REVIEW_PROXY_PRESET = "medium"

# ---------------------------------------------------------------------------
# CDL / Show LUT status dots (burn-in, next to the top-right timecode)
# ---------------------------------------------------------------------------
# Small filled squares (not circles - avoids depending on a font that has a
# glyph for one) stacked in a single row, right-aligned to the same margin
# as the timecode, directly below it. Deliberately subtle: ~8px, muted
# colors, a thin dark outline so they read against any footage without
# shouting over the shot. Positions are computed from the fixed
# DELIVERY_WIDTH/HEIGHT (every QT is that size) rather than ffmpeg's runtime
# w/h expressions, since dot size never changes per-frame.
STATUS_DOT_SIZE = 8
STATUS_DOT_GAP = 5          # horizontal gap between the two dots
STATUS_DOT_Y_GAP = 10       # vertical gap between the TC row and the dot row
STATUS_COLOR_OK = "0x33CC33"     # green  - found on disk and applied
STATUS_COLOR_WARN = "0xE6C229"   # yellow - intentionally off (color_pipe flag)
STATUS_COLOR_BAD = "0xD93025"    # red    - expected but not found on disk
STATUS_DOT_COLORS = {
    "ok": STATUS_COLOR_OK,
    "warn": STATUS_COLOR_WARN,
    "bad": STATUS_COLOR_BAD,
}

# ---------------------------------------------------------------------------
# Framing mask
# ---------------------------------------------------------------------------
# A semi-transparent letterbox showing the 2.39 extraction on a 16:9
# deliverable. Deliberately NOT opaque - review needs to see what's outside
# the frame line (boom mics, rig, edges of set), which is the whole reason
# for masking rather than hard-cropping.
#
# Bar height is computed by ffmpeg from the actual frame dimensions
# ((ih - iw/ratio) / 2), so it stays correct if DELIVERY_* ever changes.
#
# Per-flag overrides:
#   "aspect_mask":       false      - turn it off for this bake
#   "aspect_mask_ratio": 1.85       - mask to a different ratio
#   "aspect_mask_opacity": 0.35     - lighter/heavier
MASK_ENABLED_DEFAULT = True
MASK_RATIO = 2.39
MASK_OPACITY = 0.5

# ---------------------------------------------------------------------------
# Anamorphic blow-up
# ---------------------------------------------------------------------------
#
# Anamorphic shots are scaled up by this factor about the centre before being
# placed in the delivery frame, so the QT shows the extraction rather than the
# full captured width. Applied to shots resolve_anamorphic() calls
# anamorphic - from the camera plate, or the flag's "anamorphic" override.
#
# 1.22 puts 211px off each side of a 1920-wide frame. What it does to the top
# and bottom depends on the source aspect - see framing_plan().
ANAMORPHIC_BLOWUP = 1.22

# ---------------------------------------------------------------------------
# Slate title + thumbnails + bottom strip
# ---------------------------------------------------------------------------

SLATE_TITLE = "BUFFALO S3"

# drawtext needs an actual font FILE, not a family name. This points at the
# stock macOS Arial Bold (present by default in Fonts/Supplemental on every
# Mac, no extra license needed) for a bold geometric-grotesk look in the
# same spirit as modern minimal show titles. VERIFY this path exists on the
# Mac Studio (`ls "/System/Library/Fonts/Supplemental/Arial Bold.ttf"`); if
# missing, point this at any bold sans .ttf/.otf already licensed for the
# show instead.
TITLE_FONT_PATH = "/System/Library/Fonts/Supplemental/Arial Bold.ttf"

# ---------------------------------------------------------------------------
# Global text scale.
#
# Every piece of text drawn on the slate and the per-frame burn-ins is derived
# from this single factor, so the whole thing can be resized in one place
# rather than hunting down individual fontsize values.
#
#   1.00 = the original sizes (slate title 110, slate body 36, burn-ins 28)
#   0.70 = 30% smaller  <- current
#
# Base sizes below are the ORIGINALS; do not edit them to resize. Change
# TEXT_SCALE instead, so the slate title, slate body, line spacing and
# burn-ins all stay in proportion with each other.
# ---------------------------------------------------------------------------
TEXT_SCALE = 0.70

_BASE_TITLE_FONT_SIZE = 110
_BASE_SLATE_FONT_SIZE = 36
_BASE_SLATE_LINE_HEIGHT = 52
_BASE_BURNIN_FONT_SIZE = 28


def _scaled(base):
    """Scale a base type size, never returning less than 1px."""
    return max(1, int(round(base * TEXT_SCALE)))


TITLE_FONT_SIZE = _scaled(_BASE_TITLE_FONT_SIZE)
SLATE_FONT_SIZE = _scaled(_BASE_SLATE_FONT_SIZE)
# Line spacing scales with the body text, otherwise smaller type ends up
# floating in the original (now oversized) leading.
SLATE_LINE_HEIGHT = _scaled(_BASE_SLATE_LINE_HEIGHT)
BURNIN_FONT_SIZE = _scaled(_BASE_BURNIN_FONT_SIZE)

TITLE_X = 80
TITLE_Y = 50

# Logo: top right, with a fixed margin from both edges. Uses ffmpeg overlay's
# main_w/overlay_w expressions so it's correctly right-aligned regardless of
# the logo PNG's actual pixel dimensions - no need to hardcode its size here.
LOGO_MARGIN = 60

# Three thumbnails (first / mid / last rendered frame), full color baked
# through the same ACEScg->LogC4->CDL->Show LUT->Rec.709 chain as the main
# QT, laid out as one even row beneath the title/metadata text block and
# above the bottom gradient strip. Equal size, no rotation, no overlap.
SBS_MARGIN_X = 80
SBS_GAP = 40
SBS_Y = 700
SBS_HEIGHT = 250
SBS_WIDTH = (DELIVERY_WIDTH - 2 * SBS_MARGIN_X - 2 * SBS_GAP) // 3
SBS_SIZE = (SBS_WIDTH, SBS_HEIGHT)

# Bottom strip: a row of grayscale steps (black -> white) over a row of
# saturated color bars (white, yellow, cyan, green, magenta, red, blue) -
# standard technical reference bars, full delivery width, sitting at the
# very bottom edge of the slate.
STRIP_HEIGHT = 120                 # total height, split evenly between rows
STRIP_ROW_HEIGHT = STRIP_HEIGHT // 2
GRAYSCALE_STEPS = 12
COLOR_BARS = [
    "white", "yellow", "cyan", "green", "magenta", "red", "blue",
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def run(cmd, label=""):
    """Run a shell command, print output, raise on failure."""
    if _OIIO_THREAD_ARGS and cmd and cmd[0] == OIIOTOOL:  # STUDIO_QT_PARALLEL_FRAMES_2026_12_18
        cmd = [cmd[0]] + list(_OIIO_THREAD_ARGS) + list(cmd[1:])
    print("[qt_bake_oiio] %s" % (label or " ".join(cmd)))
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.stdout:
        print(result.stdout)
    if result.returncode != 0:
        print("[qt_bake_oiio] ERROR: %s" % result.stderr)
        raise RuntimeError("Command failed: %s" % " ".join(cmd))
    return result


def frame_path(pattern, frame_num):
    """
    Expand a frame pattern to an actual filename. Supports both #### and
    %04d style tokens (the flag's exr_path_pattern uses %04d).
    """
    if not pattern:
        return ""
    if "####" in pattern:
        return pattern.replace("####", "%04d" % frame_num)
    if "%04d" in pattern:
        return pattern % frame_num
    # No recognised token - return as-is (single file).
    return pattern


def get_frame_range(data):
    """
    Return (first, last) as ints from the flag.

    Current schema uses scalar frame_first / frame_last (the ACTUAL rendered
    frame numbers). Older flags used a 'frame_range' [first, last] list -
    support both so a stale flag doesn't silently bake a 1-frame movie.
    """
    if data.get("frame_first") is not None and data.get("frame_last") is not None:
        return int(data["frame_first"]), int(data["frame_last"])
    fr = data.get("frame_range")
    if fr and len(fr) >= 2:
        return int(fr[0]), int(fr[1])
    print("[qt_bake_oiio] WARNING: no frame range in flag; defaulting to 1-1")
    return 1, 1


def timecode_from_frame(frame, fps=FPS):
    """Convert an absolute frame number to HH:MM:SS:FF (last-resort fallback)."""
    total_seconds = frame // fps
    ff = frame % fps
    hh = total_seconds // 3600
    mm = (total_seconds % 3600) // 60
    ss = total_seconds % 60
    return "%02d:%02d:%02d:%02d" % (hh, mm, ss, ff)


def tc_to_frames(tc, fps=FPS):
    """Parse 'HH:MM:SS:FF' (or ';' drop separator) to a total frame count."""
    parts = tc.replace(";", ":").split(":")
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        return None
    hh, mm, ss, ff = (int(x) for x in parts)
    return hh * 3600 * fps + mm * 60 * fps + ss * fps + ff


def frames_to_tc(total_frames, fps=FPS):
    """Inverse of tc_to_frames: total frame count -> 'HH:MM:SS:FF'."""
    total_frames = max(0, int(total_frames))
    ff = total_frames % fps
    ss = (total_frames // fps) % 60
    mm = (total_frames // fps // 60) % 60
    hh = total_frames // fps // 3600
    return "%02d:%02d:%02d:%02d" % (hh, mm, ss, ff)


def extract_exr_timecode(exr_path):
    """
    Read the SMPTE timecode embedded in an EXR file's metadata using oiiotool.
    Unreal's Movie Render Queue writes this as 'smpte:TimeCode' or 'timecode'.

    Returns a timecode string "HH:MM:SS:FF" or None if not found.
    """
    try:
        result = subprocess.run(
            [OIIOTOOL, "--info", "-v", exr_path],
            capture_output=True, text=True
        )
        for line in result.stdout.splitlines():
            line_lower = line.lower()
            if "timecode" in line_lower or "smpte" in line_lower:
                # Line format: "    smpte:TimeCode: 00:00:00:00"
                # or           "    timecode: 00:00:00:00"
                parts = line.split(":", 1)
                if len(parts) == 2:
                    tc = parts[1].strip()
                    tc_parts = tc.replace(";", ":").split(":")
                    if len(tc_parts) == 4 and all(p.isdigit() for p in tc_parts):
                        return ":".join(tc_parts)
    except Exception as e:
        print("[qt_bake_oiio] WARNING: could not read EXR timecode: %s" % e)
    return None


def read_pixel_aspect(exr_path):
    """
    Read the PixelAspectRatio from an EXR's metadata via oiiotool --info -v.

    Returns a float (e.g. 2.0 for a 2:1 anamorphic squeeze), or 1.0 if the
    attribute is absent or unreadable (i.e. treat as non-anamorphic).
    """
    try:
        result = subprocess.run(
            [OIIOTOOL, "--info", "-v", exr_path],
            capture_output=True, text=True
        )
        for line in result.stdout.splitlines():
            # Line format: "    PixelAspectRatio: 2" (may be "2", "2.0", etc.)
            if "pixelaspectratio" in line.lower():
                parts = line.split(":", 1)
                if len(parts) == 2:
                    try:
                        par = float(parts[1].strip())
                        if par > 0:
                            return par
                    except ValueError:
                        pass
    except Exception as e:
        print("[qt_bake_oiio] WARNING: could not read PixelAspectRatio: %s" % e)
    return 1.0


def read_resolution(exr_path):
    """
    Read the FRAME size of an EXR - the display window, not the data window.

    This distinction is the whole point of the function. `oiiotool --info`
    prints the DATA window:

        301_001_0010_INH_temp_v003.1001.exr : 1280 x  568, 4 channel, half

    ...but that render's frame is 1280x720; Nuke wrote only the rows that
    contain non-black pixels (a 2.25 comp inside a 16:9 format, rows 76-643).
    Framing off 1280x568 forces a 16:9 frame into an 852-tall box - the image
    fills the width and comes out ~21% too short. `--info -v` reports the
    real frame on its "full/display size" line, so ask for that.

    Returns (width, height) ints, or (None, None) if unreadable.
    """
    import re
    try:
        result = subprocess.run(
            [OIIOTOOL, "--info", "-v", exr_path],
            capture_output=True, text=True
        )
        m = re.search(r"full/display size:\s*(\d+)\s*x\s*(\d+)", result.stdout)
        if m:
            return int(m.group(1)), int(m.group(2))
        # No full/display line (older oiiotool, or a format without one):
        # fall back to the data window rather than failing outright.
        m = re.search(r"(\d+)\s*x\s*(\d+)", result.stdout)
        if m:
            return int(m.group(1)), int(m.group(2))
    except Exception as e:
        print("[qt_bake_oiio] WARNING: could not read resolution: %s" % e)
    return (None, None)


def delivery_source_crop(src_w, src_h, out_w, out_h, blowup=1.0):
    """
    Which region of the (post-de-squeeze) source survives into the delivery
    frame, as (x, y, w, h) in source pixels. None when nothing is cropped away.

    THIS IS THE SINGLE SOURCE OF TRUTH shared by the movie and the slate
    thumbnails. The movie gets to the same place by resize-then-cut, the
    thumbnails by cut-then-resize; if each worked the framing out for itself
    they would drift the first time one of them changed.

    Returns None whenever blowup is 1.0, which is what keeps every
    non-anamorphic thumbnail command byte-for-byte what it was before.
    """
    if not src_w or not src_h:
        return None
    if not blowup or abs(float(blowup) - 1.0) <= 1e-6:
        return None

    blowup = float(blowup)
    scaled_w = out_w * blowup
    scaled_h = src_h * (scaled_w / float(src_w))

    # Fraction of each axis that lands inside the frame.
    fw = min(1.0, out_w / scaled_w)
    fh = min(1.0, out_h / scaled_h)

    cw = max(1, int(round(src_w * fw)))
    ch = max(1, int(round(src_h * fh)))
    if cw >= src_w and ch >= src_h:
        return None
    return ((src_w - cw) // 2, (src_h - ch) // 2, cw, ch)


def _crop_args(crop_to):
    """oiiotool args for a source-space crop, or [] for None."""
    if not crop_to:
        return []
    x, y, w, h = crop_to
    return ["--cut", "%dx%d+%d+%d" % (w, h, x, y)]


def _framing_plan_blowup(src_w, src_h, out_w, out_h, blowup):
    """
    Framing for an anamorphic shot: scale up by `blowup` about the centre,
    then take the delivery frame out of the middle.

    The house rule for every other shot is "fill the width, never crop the
    sides" - losing the edges of a scope frame would hide the boom and the rig,
    which is exactly what review is looking for. An anamorphic blow-up is the
    deliberate exception: the extraction IS narrower than what was captured, so
    the sides are meant to go.

    Geometry, with s = blowup:

        scaled_w = out_w * s                    (wider than the frame)
        scaled_h = src_h * scaled_w / src_w     (source aspect preserved)
        x        = (scaled_w - out_w) / 2       (cropped off EACH side)

    Whether the top and bottom are also cropped depends on the source aspect,
    and this is worth internalising before looking at a result:

        scaled_h > out_h  <=>  src aspect < out_w * s / out_h  =  2.17:1 at s=1.22

    So a 2.39 scope source (wider than 2.17) loses ONLY its sides and keeps
    letterbox bars, just thinner ones: 138px becomes 49px. A source narrower
    than 2.17 - an open-gate 1.895 plate, say - also loses 78px top and bottom
    and its bars disappear entirely. Both are correct; they just look
    different, and the description returned here says which happened.
    """
    scaled_w = int(round(out_w * blowup))
    scaled_h = int(round(src_h * (float(scaled_w) / float(src_w))))
    x = (scaled_w - out_w) // 2

    args = ["--croptofull",
            "--resize:filter=lanczos3", "%dx%d" % (scaled_w, scaled_h)]

    if scaled_h >= out_h:
        # Blown up past the frame in both directions: keep the middle.
        y = (scaled_h - out_h) // 2
        args += ["--cut", "%dx%d+%d+%d" % (out_w, out_h, x, y)]
        note = ("%dx%d -> %dx%d, %.2fx anamorphic blow-up, centre crop %dpx "
                "off each side and %dpx off top and bottom"
                % (src_w, src_h, out_w, out_h, blowup, x, y))
    else:
        # Still wider than the frame after the blow-up: crop the sides, then
        # letterbox what is left. --cut resets the origin and the display
        # window to the cut size, so the letterbox steps below are byte for
        # byte the same as the non-blow-up path.
        args += ["--cut", "%dx%d+%d+0" % (out_w, scaled_h, x)]
        y = (out_h - scaled_h) // 2
        args += [
            "--origin", "+0+%d" % y,
            "--fullsize", "%dx%d+0+0" % (out_w, out_h),
            "--croptofull",
        ]
        note = ("%dx%d -> %dx%d, %.2fx anamorphic blow-up, centre crop %dpx "
                "off each side, letterboxed with %dpx bars top and bottom"
                % (src_w, src_h, out_w, out_h, blowup, x, y))

    return args, note


def framing_plan(src_w, src_h, out_w=DELIVERY_WIDTH, out_h=DELIVERY_HEIGHT,
                 blowup=1.0):
    """
    oiiotool args that make the image FILL THE FRAME HORIZONTALLY, centred.

    The image is scaled so its width is exactly out_w, then:
      - taller than the frame  -> centre CROPPED top and bottom
      - wider than the frame   -> centred with black bars top and bottom

    So a 4:3, 1.85 or square render fills 1920 edge to edge instead of
    sitting in pillarbox bars, and a 2.39 render still shows its whole width
    with letterbox above and below. Sides are never cropped: losing the
    edges of a scope frame would hide exactly what review is looking for.

    This replaces `--fit:pad=1`, which fit the image INSIDE the frame and so
    pillarboxed anything narrower than 16:9.

    Returns (args, description). Geometry is computed once per sequence, from
    the first frame - the same single-frame assumption the anamorphic
    de-squeeze already makes (one sequence, one format). With no readable
    resolution it falls back to the old fit-and-pad, which needs no
    measurements.

    src_w/src_h must be the DISPLAY window size after any de-squeeze (see
    read_resolution) - the frame, not the data window.

    Every branch starts with --croptofull, which flattens the data window out
    to the display window: renders routinely carry a data window smaller than
    the frame (Nuke writes only the rows with pixels in them) or larger
    (overscan). Without this the resize is working on a crop, and the missing
    rows are not real black pixels.
    """
    if not src_w or not src_h:
        return (
            ["--croptofull", "--fit:filter=lanczos3:pad=1", "%dx%d" % (out_w, out_h)],
            "source size unknown — fitting inside %dx%d (may pillarbox)"
            % (out_w, out_h),
        )

    # Anamorphic blow-up takes its own code path, deliberately, so that every
    # NON-anamorphic bake still produces byte-for-byte the same oiiotool args
    # it produced before this was added. Nothing below this line moved.
    if blowup and abs(float(blowup) - 1.0) > 1e-6:
        return _framing_plan_blowup(src_w, src_h, out_w, out_h, float(blowup))

    scaled_h = int(round(src_h * (float(out_w) / float(src_w))))
    args = ["--croptofull",
            "--resize:filter=lanczos3", "%dx%d" % (out_w, scaled_h)]

    if scaled_h > out_h:
        # Taller than the frame: keep the middle.
        y = (scaled_h - out_h) // 2
        args += ["--cut", "%dx%d+0+%d" % (out_w, out_h, y)]
        note = ("%dx%d -> %dx%d, centre crop %dpx off top and bottom"
                % (src_w, src_h, out_w, out_h, y))
    elif scaled_h < out_h:
        # Wider than the frame: centre it and letterbox. Done by moving the
        # data window and then flattening to the display window, so the
        # pixels are resampled exactly once.
        y = (out_h - scaled_h) // 2
        args += [
            "--origin", "+0+%d" % y,
            "--fullsize", "%dx%d+0+0" % (out_w, out_h),
            "--croptofull",
        ]
        note = ("%dx%d -> %dx%d, letterboxed with %dpx bars top and bottom"
                % (src_w, src_h, out_w, out_h, y))
    else:
        note = "%dx%d -> %dx%d, exact fit" % (src_w, src_h, out_w, out_h)

    return args, note


def resolve_start_timecode(data, exr_pattern, first):
    """
    Determine the delivered start timecode, in priority order:

      1. start_timecode from the flag - an explicit value from a producer
         still wins, so a one-off delivery can pin a specific TC.
      2. Derived from the frame number: the timecode counts the frames
         themselves, so frame 1001 is 00:00:41:17 (41 * 24 + 17 = 1001).

    CHANGED 2026-09-22 (Mark): frame-derived is the RULE, not the last
    resort, and the source EXR's embedded camera timecode no longer decides
    what is delivered. Editorial wants the QT's timecode to match the frame
    count. This applies to every bake - shots, turntables, review drops -
    so there is one rule here rather than one per producer.

    The EXR's own timecode is still read, FOR THE LOG ONLY, and a divergence
    is printed. Overriding real camera timecode without saying so would be
    exactly the kind of unreported substitution this pipeline has been bitten
    by before. The read can never fail a bake.

    23.976 vs 24 is not a contradiction: the encode runs at PLAYBACK_FPS
    (24000/1001) while timecode is counted non-drop at FPS (24 labelled
    frames per labelled second), which is what makes 1001 -> 00:00:41:17.

    Returns (tc_string, source_label) for logging/slate clarity.
    """
    flag_tc = data.get("start_timecode")
    if flag_tc:
        return str(flag_tc), "flag"

    derived = timecode_from_frame(first)

    # Diagnostic only - never changes what is delivered, never raises.
    try:
        first_exr = frame_path(exr_pattern, first)
        if first_exr and os.path.exists(first_exr):
            exr_tc = extract_exr_timecode(first_exr)
            if exr_tc and exr_tc != derived:
                print("[qt_bake_oiio] Timecode: delivering %s (from frame "
                      "%s); the source EXR carries %s, which is NOT used."
                      % (derived, first, exr_tc))
    except Exception as exc:                       # noqa: BLE001
        print("[qt_bake_oiio] Timecode: could not read the source EXR's "
              "timecode for comparison (%s). Delivering %s." % (exc, derived))

    return derived, "frame-derived"


SHOTS_ROOT = "/Volumes/atv-post-lucid3/atv-buffalo-s03/buffalo_vfx/shots"

# Accepted per-shot LUT extensions, in PRIORITY order: if a shot somehow has
# both, .cube wins. Rationale - .cube is unambiguously a 3D lattice
# (iridas/resolve), whereas OCIO maps .lut to two different formats
# ("Discreet 1D LUT" and "houdini"), and the Discreet one is 1D only, so it
# cannot carry a full 3D creative look. When in doubt, prefer the format that
# can represent the whole grade.
LUT_EXTENSIONS = (".cube", ".lut")

# Accepted CDL extensions, in PRIORITY order.
#   .ccc - ColorCorrectionCollection, what Resolve delivers today, one per
#          plate element and living in that element's folder.
#   .cdl - ColorDecisionList, older deliveries.
#   .cc  - a bare ColorCorrection, the oldest convention here.
# NOTE: OCIO will not load a .ccc or a .cdl without a cccid ("You must specify
# a valid cccid to load from the ccc file"), and oiiotool's
# --ociofiletransform has no way to pass one. Only a bare .cc loads directly,
# so cdl_as_cc() below extracts the correction into one. Both of those formats
# were silently ignored before - every shot delivered this way baked UNGRADED.
CDL_EXTENSIONS = (".ccc", ".cdl", ".cc")

# Grades and LUTs are delivered per plate element, in that element's folder:
#
#     plates/301_017_0010_BG01/301_017_0010_BG01.ccc
#     plates/301_017_0010_BG01/301_017_0010_BG01.cube
#
# A shot can carry several elements (BG01, BG02, BC01...BC05). The main plate
# is the BG, and its grade is the shot's grade, so elements beginning "bg"
# sort first and the lowest-numbered wins. Older shots keep these loose in
# plates/ instead; both layouts are searched, element folders first.
ELEMENT_PRIORITY_PREFIX = "bg"


def _element_dirs(plates_dir, shot_code):
    """Plate element folders under plates/, best candidate first.

    Ordered BG before anything else, then by name, so BG01 beats BG02 beats
    BC01. Folders that do not start with the shot code are still included
    (last) rather than dropped - a vendor folder named differently is better
    than no grade at all.
    """
    try:
        names = sorted(os.listdir(plates_dir))
    except OSError:
        return []

    prefix = ("%s_" % shot_code).lower() if shot_code else ""

    def sort_key(name):
        lowered = name.lower()
        element = lowered[len(prefix):] if prefix and lowered.startswith(prefix) else ""
        if not element:
            return (2, lowered)
        return (0 if element.startswith(ELEMENT_PRIORITY_PREFIX) else 1, element)

    dirs = [n for n in names
            if not n.startswith(".") and os.path.isdir(os.path.join(plates_dir, n))]
    dirs.sort(key=sort_key)
    return [os.path.join(plates_dir, n) for n in dirs]


def _first_with_extension(directory, extensions):
    """First file in a directory matching these extensions, in their order."""
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return None
    for ext in extensions:
        for name in names:
            if name.startswith(".") or name.startswith("._"):
                continue
            if name.lower().endswith(ext):
                return os.path.join(directory, name)
    return None


def cdl_as_cc(cdl_path, tmpdir):
    """Return a grade file OCIO can actually load.

    A bare .cc loads as-is. A .ccc or .cdl does NOT - OCIO demands a cccid
    that oiiotool cannot pass - so the ColorCorrection inside it is written
    out as a standalone .cc in tmpdir and that is used instead.

    When a collection holds more than one correction, every id is logged and
    the one whose id matches the file's own name is preferred (that is how
    Resolve names them), falling back to the first.

    Returns a path, or None if the file could not be parsed - in which case
    the caller bakes ungraded rather than failing the whole QT.
    """
    if not cdl_path:
        return None
    if cdl_path.lower().endswith(".cc"):
        return cdl_path

    import xml.etree.ElementTree as ET

    try:
        tree = ET.parse(cdl_path)
    except Exception as exc:
        print("[qt_bake_oiio] CDL: could not parse %s: %s — baking UNGRADED"
              % (cdl_path, exc))
        return None

    # The files carry xmlns="urn:ASC:CDL:v1.01", so match on the local name.
    corrections = [el for el in tree.iter()
                   if el.tag.rsplit("}", 1)[-1] == "ColorCorrection"]
    if not corrections:
        print("[qt_bake_oiio] CDL: no ColorCorrection in %s — baking UNGRADED"
              % cdl_path)
        return None

    stem = os.path.splitext(os.path.basename(cdl_path))[0]
    chosen = corrections[0]
    if len(corrections) > 1:
        ids = [el.get("id") or "(no id)" for el in corrections]
        match = next((el for el in corrections if (el.get("id") or "") == stem), None)
        if match is not None:
            chosen = match
        print("[qt_bake_oiio] CDL: %d corrections in %s: %s — using %s"
              % (len(corrections), os.path.basename(cdl_path), ids,
                 chosen.get("id") or "the first"))

    # Strip namespaces: OCIO reads a plain <ColorCorrection> document, and a
    # namespaced one round-trips as ns0: prefixes it will not match.
    for el in chosen.iter():
        el.tag = el.tag.rsplit("}", 1)[-1]

    out_path = os.path.join(tmpdir, "%s.cc" % stem)
    try:
        ET.ElementTree(chosen).write(out_path, encoding="utf-8",
                                     xml_declaration=True)
    except Exception as exc:
        print("[qt_bake_oiio] CDL: could not write %s: %s — baking UNGRADED"
              % (out_path, exc))
        return None

    print("[qt_bake_oiio] CDL: extracted %s from %s -> %s"
          % (chosen.get("id") or "correction", os.path.basename(cdl_path),
             out_path))
    return out_path


def resolve_show_lut(data):
    """The show LUT for this flag: explicit path, else by camera, else ARRI.

    Returns (path, reason) where reason is a short phrase for the log. The
    path may not exist - the caller checks, and falls back to the generic
    display transform if it is missing.
    """
    explicit = data.get("show_lut_path")
    if explicit:
        return str(explicit), "from the flag's show_lut_path"

    camera = str(data.get("camera") or "").strip().lower()
    if camera:
        for aliases, relative in SHOW_LUTS_BY_CAMERA.items():
            if camera in aliases:
                return (os.path.join(SHOW_LUT_DIR, relative),
                        "for camera '%s'" % camera)
        print(
            "[qt_bake_oiio] LUT: camera '%s' has no show LUT in "
            "SHOW_LUTS_BY_CAMERA %s — using the ARRI default, WHICH MAY BE "
            "THE WRONG LOOK" % (camera, sorted(a[0] for a in SHOW_LUTS_BY_CAMERA))
        )
    return SHOW_LUT_PATH, "default (ARRI)"


def resolve_log_space(data):
    """The log space the CDL and LUT are applied in, and why.

    flag["log_space"] (an OCIO name) wins outright; else the flag's camera
    through CAMERA_LOG_SPACES; else LogC4. Returns (space, reason).

    It follows the CAMERA, not whichever LUT was picked: a per-shot LUT or
    CDL on a DJI shot is taken to be authored in D-Log, like the camera LUT.
    CAMERA_LOG_SPACE_2026_10_27
    """
    explicit = data.get("log_space")
    if explicit:
        return str(explicit), "from the flag's log_space"
    camera = str(data.get("camera") or "").strip().lower()
    if camera:
        for aliases, space in CAMERA_LOG_SPACES.items():
            if camera in aliases:
                return space, "for camera '%s'" % camera
    return OCIO_LOGC4, "default (ARRI)"


def shot_plates_dir(data):
    """Absolute path to a shot's plates/ folder, or None for non-shot context.

    Mirrors the layout the CDL lookup uses:
        shots/{episode}/{sequence|scene}/{shot}/plates
    All three components come from the flag JSON, never from parsing a
    filename, so shot-code format changes (e.g. 3- to 4-digit shot numbers)
    need no change here.
    """
    shot = data.get("shot_code", "")
    episode = str(data.get("episode", ""))
    # Prefer Sequence (Episode->Sequence->Shot); fall back to legacy scene.
    mid = str(data.get("sequence") or data.get("scene") or "")
    if not (shot and episode and mid):
        return None
    return os.path.join(SHOTS_ROOT, episode, mid, shot, "plates")


def resolve_lut_path(data):
    """Find this shot's own LUT in its plates/ folder.

    Current deliveries put it in the plate element's own folder:

        plates/301_017_0010_BG01/301_017_0010_BG01.cube

    Older ones leave it loose in plates/, named after the plate:

        plates/301_001_0050.####.exr  ->  plates/301_001_0050.cube
                                     or   plates/301_001_0050.lut

    Resolution order (extensions tried in LUT_EXTENSIONS priority order,
    .cube before .lut; matching is case-insensitive so .CUBE/.Lut also work):
      0. <plates>/<shot>_<element>/*.<ext> - the current layout, BG element
                                             first (see _element_dirs)
      1. <plates>/<shot_code>.<ext>        - the older normal case
      2. exactly one *.<ext> in plates/    - covers plates carrying a take or
                                             vendor suffix, where the LUT is
                                             named after that plate rather
                                             than the bare shot code
      3. several matches in plates/        - ambiguous; picks the highest
                                             priority one and logs ALL of
                                             them, so the QT still bakes but
                                             the ambiguity is visible

    Returns an absolute path, or None if there is no per-shot LUT (caller
    falls back to SHOW_LUT_PATH). Assets have no plates folder and always
    return None.
    """
    if not is_shot_context(data):
        return None

    plates_dir = shot_plates_dir(data)
    if not plates_dir or not os.path.isdir(plates_dir):
        print("[qt_bake_oiio] LUT: no plates folder at %s" % plates_dir)
        return None

    try:
        names = sorted(os.listdir(plates_dir))
    except OSError as exc:
        print("[qt_bake_oiio] LUT: could not read %s: %s" % (plates_dir, exc))
        return None

    shot = data.get("shot_code", "")

    # 0. The current delivery layout: inside the plate element's own folder,
    #    BG first. Checked before the loose files below, which are the older
    #    convention.
    for element_dir in _element_dirs(plates_dir, shot):
        found = _first_with_extension(element_dir, LUT_EXTENSIONS)
        if found:
            print("[qt_bake_oiio] LUT: applying per-element %s" % found)
            return found

    # 1. Exact <shot_code><ext>, honouring extension priority.
    for ext in LUT_EXTENSIONS:
        want = ("%s%s" % (shot, ext)).lower()
        for name in names:
            if name.lower() == want:
                found = os.path.join(plates_dir, name)
                print("[qt_bake_oiio] LUT: applying per-shot %s" % found)
                return found

    # 2/3. Anything else carrying an accepted extension, priority-ordered.
    candidates = []
    for ext in LUT_EXTENSIONS:
        for name in names:
            if name.lower().endswith(ext):
                candidates.append(os.path.join(plates_dir, name))

    if len(candidates) == 1:
        print("[qt_bake_oiio] LUT: applying per-shot %s" % candidates[0])
        return candidates[0]
    if len(candidates) > 1:
        print(
            "[qt_bake_oiio] LUT: WARNING - %d LUT files in %s, expected 1. "
            "Using %s; rename so only the intended LUT is present, or name it "
            "%s%s to select it explicitly. Found: %s"
            % (len(candidates), plates_dir, os.path.basename(candidates[0]),
               shot, LUT_EXTENSIONS[0], ", ".join(
                   os.path.basename(c) for c in candidates))
        )
        return candidates[0]

    print(
        "[qt_bake_oiio] LUT: no per-shot %s in %s"
        % ("/".join(LUT_EXTENSIONS), plates_dir)
    )
    return None


def find_shot_cdl(plates_dir, shot_code):
    """
    Locate this shot's CDL (.cc) file.

    Added 2026-08-17: shots now name their CDL {shot_code}_{layer}_v{version}.cc
    (e.g. 301_001_050_BG01_v01.cc) instead of the old bare {shot_code}.cc --
    layer code and version both vary per shot, so this matches by wildcard
    rather than a fixed suffix. Mirrors resolve_lut_path()'s
    log-every-candidate-and-pick-one approach above: if more than one
    versioned CDL matches, picks the highest version number (assumed to be
    the most current grade) and logs every candidate found, so a wrong pick
    is visible rather than silent. Falls back to the older bare
    {shot_code}.cc convention for anything that predates the versioned
    naming.

    Returns the chosen path, or None if nothing matches.
    """
    if not plates_dir or not os.path.isdir(plates_dir):
        return None

    # 0. Current layout: in the plate element's own folder, BG element first.
    #    Usually a .ccc, which the caller must run through cdl_as_cc() before
    #    handing to OCIO.
    for element_dir in _element_dirs(plates_dir, shot_code):
        found = _first_with_extension(element_dir, CDL_EXTENSIONS)
        if found:
            print("[qt_bake_oiio] CDL: found per-element %s" % found)
            return found

    pattern = re.compile(
        r"^%s_(?P<layer>[^_]+)_v(?P<version>\d+)\.cc$" % re.escape(shot_code)
    )
    candidates = []
    try:
        names = os.listdir(plates_dir)
    except OSError as exc:
        print("[qt_bake_oiio] CDL: could not read %s: %s" % (plates_dir, exc))
        names = []
    for fname in names:
        m = pattern.match(fname)
        if m:
            candidates.append((int(m.group("version")), m.group("layer"), fname))

    if candidates:
        candidates.sort()  # by version, ascending
        chosen_version, chosen_layer, chosen_fname = candidates[-1]
        if len(candidates) > 1:
            print(
                "[qt_bake_oiio] CDL: multiple candidates found for %s: %s "
                "-- using highest version: %s"
                % (shot_code, [c[2] for c in candidates], chosen_fname)
            )
        return os.path.join(plates_dir, chosen_fname)

    # Legacy fallback: bare {shot_code}.cc, then anything loose in plates/
    # carrying a CDL extension (older shots keep a .cdl named after the
    # element there, e.g. 301_001_0050_bg01.cdl).
    legacy = os.path.join(plates_dir, "%s.cc" % shot_code)
    if os.path.exists(legacy):
        return legacy

    loose = _first_with_extension(plates_dir, CDL_EXTENSIONS)
    if loose:
        print("[qt_bake_oiio] CDL: found loose in plates/ %s" % loose)
    return loose


def is_shot_context(data):
    """Return True if this flag JSON is from a shot render, False for asset."""
    return data.get("type", "shot") != "asset_turntable"


def compute_indicator_statuses(data, skip_color, cdl_path, apply_cdl_stage,
                                apply_lut_stage, lut_path):
    """
    Work out the two burn-in status-dot states for this bake.

    Returns (cdl_status, lut_status). Each is one of:
      None    - dot omitted entirely. Asset turntables have no per-shot CDL
                concept (cdl_status only). skip_color / movie-passthrough
                bakes run no OCIO pipe at all (both statuses).
      "ok"    - stage found on disk and applied.
      "warn"  - stage intentionally turned off via the color_pipe flag. Not
                a bug, but worth flagging so an intentional preview isn't
                mistaken for a finaled grade.
      "bad"   - stage was expected/requested but the file could not be
                found on disk (ungraded CDL, or no LUT resolved at all —
                per-shot AND show LUT both missing — falling back to a
                generic display transform).

    lut_path is the already-resolved path from resolve_lut_path() / the
    SHOW_LUT_PATH fallback (see bake_sequence) - truthy means SOME LUT
    (per-shot or show) was found on disk, regardless of which.

    Deliberately keyed off apply_cdl_stage/apply_lut_stage/lut_path directly
    rather than re-deriving from bake_frame's internal fallback logic, so
    this stays correct even if that logic changes.
    """
    if skip_color:
        return None, None

    if is_shot_context(data):
        if not apply_cdl_stage:
            cdl_status = "warn"
        elif cdl_path:
            cdl_status = "ok"
        else:
            cdl_status = "bad"
    else:
        cdl_status = None  # assets have no per-shot CDL concept

    if not apply_lut_stage:
        lut_status = "warn"
    elif lut_path:
        lut_status = "ok"
    else:
        lut_status = "bad"

    return cdl_status, lut_status


# ---------------------------------------------------------------------------
# Color bake: single EXR frame -> baked PNG (for slate) or baked EXR (frames)
# ---------------------------------------------------------------------------

def color_pipe_stages(data, skip_color=False):
    """
    Per-stage color pipe from the Review Drop flag.

    Flag shape (all default True when absent — matches historical bakes):
      "color_pipe": {"log_convert": bool, "cdl": bool, "show_lut": bool}
    """
    if skip_color:
        return False, False, False
    pipe = data.get("color_pipe") or {}
    return (
        bool(pipe.get("log_convert", True)),
        bool(pipe.get("cdl", True)),
        bool(pipe.get("show_lut", True)),
    )


def source_colorspace(data):
    """What colourspace this flag's EXRs are actually in, and why.

    Returns (colorspace, reason). The reason is logged on every bake, so the
    assumption is visible in the log rather than buried in a constant - which
    is how reading AP0 data as AP1 went unnoticed.
    """
    explicit = data.get("source_colorspace")
    if explicit:
        return str(explicit), "from the flag"
    if not is_shot_context(data):
        return OCIO_SOURCE_TURNTABLE, "asset turntable default"
    return OCIO_SOURCE_SHOT, "shot default"


# ---------------------------------------------------------------------------
# Anamorphic detection (2026-10-19)
# ---------------------------------------------------------------------------
#
# Two separate questions, which used to be answered by one number:
#
#   1. DE-SQUEEZE - how much wider than tall is each pixel of THIS render?
#      A fact about the pixels on disk. Wrong answer = a squashed or
#      stretched picture.
#   2. ANAMORPHIC - was the shot captured through an anamorphic lens, so the
#      QT should show the extraction (the 1.22x blow-up)? A fact about the
#      SHOT. Wrong answer = the wrong crop.
#
# Until now both came from the render's PixelAspectRatio. That breaks the
# moment a comp writes squeezed pixels in a format whose PAR is 1.0 - which
# is exactly what 303_001_0040 / 0250 and 303_007_0040 / 0060 did on
# 2026-10-16 (a custom 4608x3164 format with PAR 1): no de-squeeze, so the
# picture came out squashed, AND no blow-up.
#
# The camera plate is the better witness. Every ALEXA 35 plate on this show
# says what it is: 4608x3164 plates carry PixelAspectRatio 2.0 and
# lensSqueezeFactor 2/1, every 16:9 plate carries 1.0. (lensModel is NOT
# usable - "Panavision C" appears on spherical plates too.)
#
# So:
#   ANAMORPHIC  = the plate's squeeze > 1
#   DE-SQUEEZE  = whichever of {render PAR, plate squeeze, 1.0} makes the
#                 render's picture the plate's picture shape. That one rule
#                 covers a correctly-tagged render (render PAR wins), a
#                 squeezed render tagged PAR 1 (plate squeeze wins) and a
#                 render the artist already de-squeezed (1.0 wins).
#   If none of the three fits - the render is some other extraction - the
#   render's own PAR is used and the log says so loudly.
#
# With no readable plate (assets, shots with no plates/) everything falls
# back to the render's PAR, exactly as before.
#
# MANUAL OVERRIDE - flag keys, both optional:
#   "anamorphic": true | false   forces the blow-up on or off. Absent, null
#                                or "auto" means detect.
#   "squeeze":    <number>       forces the de-squeeze factor for this
#                                render's pixels (1.0 = none). Rarely
#                                needed; "anamorphic" alone is the normal
#                                override.

# Squeeze assumed when a flag forces anamorphic but neither the render nor a
# plate says how squeezed it is. Every anamorphic plate on Lucid S3 is 2x.
ANAMORPHIC_DEFAULT_SQUEEZE = 2.0

# Two picture shapes "match" within this relative difference. 4608x3164 at
# PAR 2 is 2.913:1; the nearest wrong answer (PAR 1) is 1.456:1, so 3% is
# far from ambiguous while still forgiving odd-pixel rounding.
ASPECT_MATCH_TOLERANCE = 0.03

# Element folders under plates/ that are never the camera plate.
PLATE_SKIP_DIRS = ("roto", "test", "tests", "jpg", "ref")


def read_squeeze_metadata(exr_path):
    """
    Everything the anamorphic decision needs from one EXR, in ONE oiiotool
    call: {"width", "height", "par", "lens_squeeze"}.

    width/height are the DISPLAY window (see read_resolution). par is None
    when the file carries no PixelAspectRatio; lens_squeeze is None when it
    carries no lensSqueezeFactor (ARRI writes it as a rational, "2/1",
    which oiiotool prints as "2/1 (2)").
    """
    out = {"width": None, "height": None, "par": None, "lens_squeeze": None}
    try:
        result = subprocess.run(
            [OIIOTOOL, "--info", "-v", exr_path],
            capture_output=True, text=True
        )
    except Exception as e:
        print("[qt_bake_oiio] WARNING: could not read %s: %s" % (exr_path, e))
        return out
    text = result.stdout
    m = (re.search(r"full/display size:\s*(\d+)\s*x\s*(\d+)", text)
         or re.search(r"(\d+)\s*x\s*(\d+)", text))
    if m:
        out["width"], out["height"] = int(m.group(1)), int(m.group(2))
    for line in text.splitlines():
        key, _, value = line.strip().partition(":")
        key = key.strip().lower()
        value = value.strip()
        if key == "pixelaspectratio":
            out["par"] = _positive_number(value)
        elif key.endswith("lenssqueezefactor"):
            out["lens_squeeze"] = _positive_number(value)
    return out


def _positive_number(text):
    """'2', '2.0', '2/1', '2/1 (2)' -> 2.0. None if not a positive number."""
    text = (text or "").split("(")[0].strip().strip('"')
    try:
        if "/" in text:
            num, den = text.split("/", 1)
            value = float(num) / float(den)
        else:
            value = float(text)
    except (ValueError, ZeroDivisionError):
        return None
    return value if value > 0 else None


def find_plate_frame(data):
    """
    One EXR from this shot's camera plate, or None.

    Same plates/ folder and the same BG-first element order the CDL and LUT
    lookups use (shot_plates_dir, _element_dirs), so the plate that decides
    the framing is the plate that decides the grade. Inside an element the
    frames sit either loose or one level down in a resolution folder
    (plates/<shot>_BG01_V001/4608x3164/...); both are searched.
    """
    if not is_shot_context(data):
        return None
    plates_dir = shot_plates_dir(data)
    if not plates_dir or not os.path.isdir(plates_dir):
        return None
    for element_dir in _element_dirs(plates_dir, data.get("shot_code", "")):
        if os.path.basename(element_dir).lower() in PLATE_SKIP_DIRS:
            continue
        found = _first_with_extension(element_dir, (".exr",))
        if found:
            return found
        try:
            subdirs = sorted(
                n for n in os.listdir(element_dir)
                if not n.startswith(".")
                and n.lower() not in PLATE_SKIP_DIRS
                and os.path.isdir(os.path.join(element_dir, n))
            )
        except OSError:
            continue
        for sub in subdirs:
            found = _first_with_extension(os.path.join(element_dir, sub), (".exr",))
            if found:
                return found
    return None


def _plate_squeeze(meta, path, notes):
    """
    Read a plate's two squeeze statements and reconcile them.

    Returns {"path", "width", "height", "squeeze", "lens", "lens_why", "warn"}
    or None if the plate's size is unreadable.

      squeeze  how squeezed the plate's PIXELS are - sets the picture shape
               the render is measured against.
      lens     whether the LENS was anamorphic - sets the blow-up.

    On every Lucid plate so far the two agree (PAR 2.0 with 2/1, or 1.0 with
    1/1). EXR always carries a PixelAspectRatio, so a conversion tool that
    drops it leaves 1.0 behind while ARRI's lensSqueezeFactor survives; when
    they disagree the lens factor wins for the blow-up, and for the pixels
    the raster's shape decides: narrower than 2:1 can only be squeezed (a
    de-squeezed anamorphic frame is always wider).
    """
    w, h, par, lens = meta["width"], meta["height"], meta["par"], meta["lens_squeeze"]
    if not (w and h):
        return None
    par = par or 1.0
    warn = False
    squeeze = par
    if lens is None:
        lens_value, lens_why = par, "PAR %.3g, no lensSqueezeFactor" % par
    else:
        lens_value, lens_why = lens, "lens squeeze %.3g, PAR %.3g" % (lens, par)
        if abs(par - lens) > 1e-3:
            warn = True
            if abs(par - 1.0) <= 1e-3 and lens > 1.0 and w / float(h) < 2.0:
                squeeze = lens
                notes.append(
                    "WARNING: plate %dx%d says PAR 1 but lensSqueezeFactor %.3g, "
                    "and is narrower than 2:1 - treating its pixels as %.3gx "
                    "squeezed" % (w, h, lens, lens))
            else:
                notes.append(
                    "WARNING: plate PixelAspectRatio %.3g disagrees with its "
                    "lensSqueezeFactor %.3g; pixels taken from the PAR, the "
                    "blow-up from the lens" % (par, lens))
    return {"path": path, "width": w, "height": h, "squeeze": squeeze,
            "lens": lens_value, "lens_why": lens_why, "warn": warn}


def _override_anamorphic(data):
    """The flag's "anamorphic" key as True / False / None (= detect)."""
    value = data.get("anamorphic")
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "yes", "1", "anamorphic", "on"):
            return True
        if lowered in ("false", "no", "0", "spherical", "off"):
            return False
    return None


def _aspects_match(a, b):
    return a and b and abs(a - b) / b <= ASPECT_MATCH_TOLERANCE


def resolve_anamorphic(data, src_w, src_h, render_par, plate_path="auto"):
    """
    Decide de-squeeze and blow-up for one render. See the section comment.

    src_w/src_h are the render's display window; render_par its PAR (1.0
    when absent). plate_path is a plate EXR, None for "no plate", or "auto"
    to look it up with find_plate_frame().

    Returns a dict:
        squeeze     float, the de-squeeze factor for the render's pixels
        anamorphic  bool, whether the blow-up applies
        source      short word for where the answer came from, for logs and
                    the RE-RUN lamp: "flag", "plate", "render"
        notes       list of human-readable lines, logged in order
        warn        True when the decision had to guess
        plate       see _plate_squeeze(), or None
    """
    render_par = render_par if render_par and render_par > 0 else 1.0
    notes = []
    warn = False

    plate = None
    if plate_path == "auto":
        plate_path = find_plate_frame(data)
    if plate_path:
        meta = read_squeeze_metadata(plate_path)
        plate = _plate_squeeze(meta, plate_path, notes)
        if plate is None:
            notes.append("plate %s unreadable; ignoring it" % plate_path)
        elif plate["warn"]:
            warn = True

    forced_anamorphic = _override_anamorphic(data)
    forced_squeeze = _positive_number(str(data.get("squeeze") or ""))

    # -- De-squeeze ----------------------------------------------------------
    squeeze = render_par
    squeeze_why = "render PAR %.3g" % render_par
    measurable = bool(src_w and src_h)
    if forced_squeeze:
        squeeze = forced_squeeze
        squeeze_why = "flag squeeze=%.3g" % forced_squeeze
    elif (plate and measurable
          and len({round(render_par, 3), round(plate["squeeze"], 3), 1.0}) > 1):
        # Only a question when something is not 1.0 - a square-pixel render
        # of a spherical plate has nothing to decide, so it is not measured
        # (and a reformatted spherical render does not raise a warning).
        target = plate["width"] * plate["squeeze"] / float(plate["height"])
        fits = [c for c in (render_par, plate["squeeze"], 1.0)
                if _aspects_match(src_w * c / float(src_h), target)]
        if fits:
            squeeze = fits[0]
            if abs(squeeze - render_par) > 1e-3:
                squeeze_why = ("plate: render is %dx%d tagged PAR %.3g, but "
                               "only a %.3gx de-squeeze gives the plate's "
                               "%.3f:1 picture"
                               % (src_w, src_h, render_par, squeeze, target))
                notes.append("WARNING: render PAR is wrong for its pixels - "
                             + squeeze_why)
                warn = True
            else:
                squeeze_why = "render PAR %.3g, agrees with plate" % render_par
        else:
            notes.append(
                "WARNING: render %dx%d (PAR %.3g) matches no de-squeeze of the "
                "plate's %dx%d (squeeze %.3g); trusting the render PAR"
                % (src_w, src_h, render_par, plate["width"], plate["height"],
                   plate["squeeze"]))
            warn = True
    elif (not plate and forced_anamorphic and measurable
          and abs(render_par - 1.0) <= 1e-3):
        # Forced anamorphic, nothing says how squeezed: a raster narrower
        # than 2:1 can only be squeezed (a de-squeezed anamorphic frame is
        # always wider), so de-squeeze it by the show default.
        if src_w / float(src_h) < 2.0:
            squeeze = ANAMORPHIC_DEFAULT_SQUEEZE
            squeeze_why = ("flag anamorphic, %dx%d is narrower than 2:1 so "
                           "treated as squeezed %.3gx (show default)"
                           % (src_w, src_h, squeeze))
            notes.append("WARNING: no plate to confirm the squeeze - "
                         + squeeze_why)
            warn = True

    # -- Blow-up -------------------------------------------------------------
    if forced_anamorphic is not None:
        anamorphic = forced_anamorphic
        source = "flag"
        why = "flag anamorphic=%s" % ("true" if anamorphic else "false")
    elif plate:
        anamorphic = plate["lens"] > 1.0 + 1e-3
        source = "plate"
        why = "plate %s (%s)" % (plate["lens_why"],
                                 os.path.basename(plate["path"]))
    else:
        anamorphic = abs(squeeze - 1.0) > 1e-3
        source = "render"
        why = "no plate; render PAR %.3g" % render_par

    notes.insert(0, "%s (%s); de-squeeze %.3gx (%s)"
                 % ("ANAMORPHIC" if anamorphic else "SPHERICAL", why,
                    squeeze, squeeze_why))
    return {"squeeze": squeeze, "anamorphic": anamorphic, "source": source,
            "notes": notes, "warn": warn, "plate": plate}


def bake_frame(src_exr, dst_png, cdl_path=None, lut_path=None,
               desqueeze_to=None, frame_args=None, apply_log_convert=True,
               apply_cdl=True, apply_lut_stage=True, source_space=None,
               log_space=None):
    """
    Apply the show color pipeline to a single EXR frame using oiiotool:
        ACEScg -> LogC4 -> CDL (optional) -> LUT -> Rec.709

    Stages can be turned off (Review Drop preview / color_pipe flag) for
    inspection. Defaults keep the historical full bake.

    cdl_path        : path to a per-shot .cc to apply, or None to skip.
    lut_path        : path to the LUT to apply for the final LogC4->Rec.709
                       step - normally the shot's own plates/<plate>.lut,
                       else the global SHOW_LUT_PATH fallback (resolved by
                       the caller, see resolve_lut_path). None/missing falls
                       back to a generic LogC4->Rec.709 display transform,
                       still shown if log convert is on.
    apply_log_convert / apply_cdl / apply_lut_stage : per-stage enables from
                       color_pipe.
    desqueeze_to    : (w, h) anamorphic de-squeeze, or None.
    frame_args      : oiiotool args that place the image in the delivery
                       frame, from framing_plan() - computed once per
                       sequence rather than per frame.

    Output is an 8-bit PNG suitable for ffmpeg input.
    """
    want_cdl = bool(apply_cdl and cdl_path and os.path.exists(cdl_path))
    lut_exists = bool(lut_path and os.path.exists(lut_path))
    apply_lut = bool(apply_lut_stage and lut_exists)
    # Display fallback only when a graded look was asked for, no LUT is
    # available/enabled, and we still have LogC4 to display from.
    use_display = bool(apply_lut_stage and not apply_lut and apply_log_convert)

    # Nothing from the show pipe: clamp scene-linear (inspection mode).
    if not apply_log_convert and not want_cdl and not apply_lut and not use_display:
        cmd = [OIIOTOOL, src_exr] + list(_EARLY_CHANNEL_ARGS)
        if desqueeze_to is not None:
            dw, dh = desqueeze_to
            cmd += ["--resize:filter=lanczos3", "%dx%d" % (dw, dh)]
        if frame_args:
            cmd += list(frame_args)
        cmd += ["--clamp:min=0:max=1", "--ch", "R,G,B", "-d", "uint8", "-o", dst_png]
        run(cmd, label="Raw clamp: %s" % os.path.basename(src_exr))
        return

    # The OCIO config must be set ONCE, up front, via the top-level
    # --colorconfig flag. It is NOT a valid modifier on --colorconvert or
    # --ociofiletransform (those only accept key=/value=/unpremult=/etc).
    cmd = [OIIOTOOL, "--colorconfig", OCIO_CONFIG, src_exr] + list(_EARLY_CHANNEL_ARGS)

    # Step 1: ACEScg -> LogC4 via OCIO
    if apply_log_convert:
        cmd += ["--colorconvert", source_space or OCIO_SOURCE_SHOT,
                log_space or OCIO_LOGC4]

    # Step 2: CDL if present (caller has already decided and logged).
    if want_cdl:
        cmd += ["--ociofiletransform", cdl_path]

    # Step 3: LUT -> Rec.709, or fallback display transform. lut_path is the
    # shot's own plates/<plate>.lut when present, else the global show LUT.
    if apply_lut:
        cmd += ["--ociofiletransform", lut_path]
    elif use_display:
        cmd += [
            "--ociodisplay:from=%s" % (log_space or OCIO_LOGC4),
            OCIO_REC709_DISPLAY,
            OCIO_REC709_VIEW,
        ]

    # Step 4: anamorphic de-squeeze (deliberately change aspect, so resize to
    # the exact de-squeezed pixel size). Lanczos3 is a sharp resample filter.
    if desqueeze_to is not None:
        dw, dh = desqueeze_to
        cmd += ["--resize:filter=lanczos3", "%dx%d" % (dw, dh)]

    # Step 5: place in the delivery frame - fill the width, centre crop or
    # letterbox the height. See framing_plan().
    if frame_args:
        cmd += list(frame_args)

    # Clamp, convert to 8-bit, output PNG.
    # NOTE: --clamp takes min=/max= as colon-appended MODIFIERS, not
    # positional args. "--clamp 0 1" makes oiiotool treat 0 and 1 as input
    # filenames (-> "File does not exist: 0").
    cmd += ["--clamp:min=0:max=1", "--ch", "R,G,B", "-d", "uint8", "-o", dst_png]

    run(cmd, label="Color bake: %s" % os.path.basename(src_exr))


def passthrough_frame(src_path, dst_png, desqueeze_to=None, frame_args=None):
    """
    Convert a display-referred still (PNG/JPG/TIFF/…) to an 8-bit PNG for
    FFmpeg without the ACEScg show color pipe. Used when skip_color is set.
    """
    cmd = [OIIOTOOL, src_path]
    if desqueeze_to is not None:
        dw, dh = desqueeze_to
        cmd += ["--resize:filter=lanczos3", "%dx%d" % (dw, dh)]
    if frame_args:
        cmd += list(frame_args)
    cmd += ["--ch", "R,G,B", "-d", "uint8", "-o", dst_png]
    run(cmd, label="Passthrough: %s" % os.path.basename(src_path))


def bake_thumbnail(src_exr, dst_png, cdl_path, lut_path, desqueeze_to, size,
                    apply_log_convert=True, apply_cdl=True, apply_lut_stage=True,
                    crop_to=None, source_space=None, log_space=None):
    """
    Same color stages as bake_frame (ACEScg -> LogC4 -> CDL -> LUT ->
    Rec.709), but for a small slate collage print rather than a delivery
    frame: resizes directly to the exact (w, h) box with NO letterbox
    padding, since the collage prints sit on the slate's own black/white
    border treatment rather than needing to preserve source aspect exactly.
    A small amount of aspect distortion at thumbnail size is an acceptable
    tradeoff for filling the print cleanly.

    Deliberately a standalone function (not sharing code with bake_frame)
    per the existing convention in this file - keeps each bake path self
    contained and easy to reason about independently.
    """
    want_cdl = bool(apply_cdl and cdl_path and os.path.exists(cdl_path))
    lut_exists = bool(lut_path and os.path.exists(lut_path))
    apply_lut = bool(apply_lut_stage and lut_exists)
    use_display = bool(apply_lut_stage and not apply_lut and apply_log_convert)
    w, h = size

    if not apply_log_convert and not want_cdl and not apply_lut and not use_display:
        cmd = [OIIOTOOL, src_exr, "--croptofull"]
        if desqueeze_to is not None:
            dw, dh = desqueeze_to
            cmd += ["--resize:filter=lanczos3", "%dx%d" % (dw, dh)]
        cmd += _crop_args(crop_to)
        cmd += [
            "--resize:filter=lanczos3", "%dx%d" % (w, h),
            "--clamp:min=0:max=1", "--ch", "R,G,B", "-d", "uint8", "-o", dst_png,
        ]
        run(cmd, label="Thumbnail clamp: %s" % os.path.basename(src_exr))
        return

    cmd = [OIIOTOOL, "--colorconfig", OCIO_CONFIG, src_exr, "--croptofull"]

    if apply_log_convert:
        cmd += ["--colorconvert", source_space or OCIO_SOURCE_SHOT,
                log_space or OCIO_LOGC4]

    if want_cdl:
        cmd += ["--ociofiletransform", cdl_path]

    if apply_lut:
        cmd += ["--ociofiletransform", lut_path]
    elif use_display:
        cmd += [
            "--ociodisplay:from=%s" % (log_space or OCIO_LOGC4),
            OCIO_REC709_DISPLAY,
            OCIO_REC709_VIEW,
        ]

    if desqueeze_to is not None:
        dw, dh = desqueeze_to
        cmd += ["--resize:filter=lanczos3", "%dx%d" % (dw, dh)]

    # Same crop the delivery frame gets, so the slate shows the coverage the
    # movie actually has. No-op unless there is a blow-up.
    cmd += _crop_args(crop_to)

    cmd += [
        "--resize:filter=lanczos3", "%dx%d" % (w, h),
        "--clamp:min=0:max=1", "--ch", "R,G,B", "-d", "uint8", "-o", dst_png,
    ]

    run(cmd, label="Thumbnail bake: %s" % os.path.basename(src_exr))


def passthrough_thumbnail(src_path, dst_png, desqueeze_to, size, crop_to=None):
    """Resize a display-referred still for the slate collage (no color pipe)."""
    cmd = [OIIOTOOL, src_path, "--croptofull"]
    if desqueeze_to is not None:
        dw, dh = desqueeze_to
        cmd += ["--resize:filter=lanczos3", "%dx%d" % (dw, dh)]
    cmd += _crop_args(crop_to)
    w, h = size
    cmd += ["--resize:filter=lanczos3", "%dx%d" % (w, h)]
    cmd += ["--ch", "R,G,B", "-d", "uint8", "-o", dst_png]
    run(cmd, label="Thumbnail passthrough: %s" % os.path.basename(src_path))


# ---------------------------------------------------------------------------
# Burn-ins: overlay text onto frames using FFmpeg drawtext
# ---------------------------------------------------------------------------

def build_drawtext_filters(data, frame_offset, start_tc,
                            cdl_status=None, lut_status=None,
                            burnin_first_frame=0):
    """
    Build FFmpeg drawtext filter chain for burn-ins (and the framing mask).

    frame_offset : added to ffmpeg's 0-based output frame index so the
                   bottom-center counter shows the real source frame number.
    start_tc     : source start timecode (HH:MM:SS:FF) for the upper-right
                   burn-in. Already offset by the caller to account for the
                   prepended slate, so it reads correctly on the first image
                   frame.
    cdl_status,
    lut_status   : "ok" / "warn" / "bad" / None - see
                   compute_indicator_statuses(). Rendered as small status
                   dots directly below the timecode burn-in; None omits the
                   corresponding dot entirely.
    burnin_first_frame : 0-based output frame index where the mask AND every
                   burn-in start. Pass 1 when a slate is prepended: the slate
                   is a built graphic - title, metadata, thumbnails, reference
                   strip - and both the 2.39 mask and the burn-ins just sit on
                   top of its own layout. The picture frames still carry
                   everything from the first one (1001) onward.

                   Gating does NOT disturb the counters: ffmpeg keeps
                   advancing drawtext's `n` and its timecode on frames where
                   the filter is disabled (verified against ffmpeg 6.1), so
                   frame_offset and start_tc stay exactly as the caller
                   computed them.
    """
    is_shot = is_shot_context(data)

    if is_shot:
        upper_left = "In House - %s" % data.get("artist", "")
        lower_left = "%s_%s_%s_v%03d" % (
            data.get("shot_code", ""),
            data.get("vendor_code") or "INH",
            data.get("step", ""),
            data.get("version", 1),
        )
    else:
        upper_left = "%s - %s" % (
            data.get("asset_type", "Asset"),
            data.get("entity_name", ""),
        )
        lower_left = "%s_%s_v%03d" % (
            data.get("entity_name", ""),
            data.get("step", ""),
            data.get("version", 1),
        )

    upper_centre = str(data.get("date", ""))[:10]  # YYYY-MM-DD only
    font_size = BURNIN_FONT_SIZE
    margin = 40

    # Escape for FFmpeg filter syntax (colons and quotes).
    def esc(s):
        return str(s).replace("\\", r"\\").replace(":", r"\:").replace("'", r"\'")

    filters = []

    # Framing mask FIRST, so every burn-in below draws on top of it at full
    # strength. Reversing this order dims the text along with the picture.
    mask_on = data.get("aspect_mask", MASK_ENABLED_DEFAULT)
    if mask_on:
        try:
            ratio = float(data.get("aspect_mask_ratio", MASK_RATIO))
        except (TypeError, ValueError):
            ratio = MASK_RATIO
        try:
            opacity = float(data.get("aspect_mask_opacity", MASK_OPACITY))
        except (TypeError, ValueError):
            opacity = MASK_OPACITY
        opacity = min(max(opacity, 0.0), 1.0)
        if ratio > 0:
            # (ih - iw/ratio)/2 per bar. Evaluated by ffmpeg against the real
            # frame size, so this is resolution-independent.
            bar = "(ih-iw/%.6f)/2" % ratio
            for y in ("0", "ih-%s" % bar):
                filters.append(
                    "drawbox=x=0:y=%s:w=iw:h=%s:color=black@%.3f:t=fill"
                    % (y, bar, opacity)
                )

    # Upper left
    filters.append(
        "drawtext=text='%s':x=%d:y=%d:fontsize=%d:fontcolor=white:box=1:boxcolor=black@0.4:boxborderw=4"
        % (esc(upper_left), margin, margin, font_size)
    )

    # Lower RIGHT: date. Right- and bottom-anchored using the same margin and
    # the same x=w-N-tw / y=h-N-th forms as the timecode and the lower left,
    # so all four corners sit on one grid.
    filters.append(
        "drawtext=text='%s':x=w-%d-tw:y=h-%d-th:fontsize=%d:fontcolor=white:box=1:boxcolor=black@0.4:boxborderw=4"
        % (esc(upper_centre), margin, margin, font_size)
    )

    # Upper RIGHT: SOURCE timecode, anchored to start_tc and auto-incremented
    # by drawtext per output frame. Editorial-accurate source TC, NOT elapsed
    # playback time. A space 'text' is required alongside the timecode option
    # on many ffmpeg builds.
    tc_esc = start_tc.replace(":", r"\:")
    filters.append(
        "drawtext=timecode='%s':timecode_rate=%d:text=' ':x=w-%d-tw:y=%d"
        ":fontsize=%d:fontcolor=white:box=1:boxcolor=black@0.4:boxborderw=4"
        % (tc_esc, FPS, margin, margin, font_size)
    )

    # Lower left
    filters.append(
        "drawtext=text='%s':x=%d:y=h-%d-th:fontsize=%d:fontcolor=white:box=1:boxcolor=black@0.4:boxborderw=4"
        % (esc(lower_left), margin, margin, font_size)
    )

    # Bottom center: source frame number
    # n = ffmpeg's 0-based output frame index; add frame_offset to recover the
    # real source frame number (slate is at index 0, first image frame -> first).
    # STUDIO_QT_COUNTER_HANDLES_2026_10_28
    # White inside the flag's cut_in..cut_out (the edit), yellow outside it
    # (handles). fontcolor_expr builds 0xFFFFff / 0xFFFF00 per frame from the
    # same n + frame_offset the counter prints. No usable cut -> white.
    counter_color = "fontcolor=white"
    try:
        _cut_in, _cut_out = int(data.get("cut_in")), int(data.get("cut_out"))
    except (TypeError, ValueError):
        _cut_in = _cut_out = None
    if is_shot and _cut_in is not None and _cut_out >= _cut_in:
        counter_color = (
            "fontcolor_expr='0xFFFF%%{eif\\:between(n+%d\\,%d\\,%d)*255\\:x\\:2}'"
            % (frame_offset, _cut_in, _cut_out)
        )
    filters.append(
        "drawtext=text='%%{eif\\:n+%d\\:d\\:4}':x=(w-tw)/2:y=h-%d-th:fontsize=%d"
        ":%s:box=1:boxcolor=black@0.4:boxborderw=4"
        % (frame_offset, margin, font_size, counter_color)
    )

    # CDL / Show LUT status dots: a subtle row of small colored squares
    # right-aligned to the same margin as the timecode. Fixed pixel math off
    # DELIVERY_WIDTH/HEIGHT (every QT is that size) rather
    # than ffmpeg's dynamic tw/th, since the dots are a constant size
    # regardless of what text renders alongside them. Order is pipeline
    # order [cdl, lut], rendered right-to-left so the LUT dot (or whichever
    # one remains, on asset turntables) sits closest to the timecode/margin.
    #
    # These sit directly BELOW the timecode, having followed it to the top
    # right - they annotate the timecode block, and would read as stray
    # marks if left behind at the bottom of frame.
    active_dots = [s for s in (cdl_status, lut_status) if s is not None]
    if active_dots:
        dot_row_top_y = margin + font_size + STATUS_DOT_Y_GAP
        n = len(active_dots)
        for idx, status in enumerate(active_dots):
            slot_from_right = n - 1 - idx
            dot_x = (
                DELIVERY_WIDTH - margin - STATUS_DOT_SIZE
                - slot_from_right * (STATUS_DOT_SIZE + STATUS_DOT_GAP)
            )
            color = STATUS_DOT_COLORS[status]
            # 1px dark outline behind each dot so it stays legible against
            # any footage color (including footage close to the dot color).
            filters.append(
                "drawbox=x=%d:y=%d:w=%d:h=%d:color=black@0.6:t=fill"
                % (dot_x - 1, dot_row_top_y - 1, STATUS_DOT_SIZE + 2, STATUS_DOT_SIZE + 2)
            )
            filters.append(
                "drawbox=x=%d:y=%d:w=%d:h=%d:color=%s:t=fill"
                % (dot_x, dot_row_top_y, STATUS_DOT_SIZE, STATUS_DOT_SIZE, color)
            )

    # Hold everything above off the slate, in one place, so no burn-in can be
    # added later and quietly land on it. drawtext and drawbox both support
    # timeline editing, so this is a gate on the output frame index rather
    # than a separate encode for the slate. The comma is escaped and the
    # expression quoted - unquoted it reads as the start of the next filter.
    if burnin_first_frame > 0:
        gate = ":enable='gte(n\\,%d)'" % burnin_first_frame
        filters = [f + gate for f in filters]

    return ",".join(filters)


# ---------------------------------------------------------------------------
# Slate frame builder
# ---------------------------------------------------------------------------

def _esc_drawtext(s):
    """Escape a string for safe use inside an FFmpeg drawtext text= value."""
    return str(s).replace("\\", r"\\").replace(":", r"\:").replace("'", r"\'")


def build_slate_png(data, dst_path, first, last, start_tc, width, height,
                     tmpdir, exr_pattern, cdl_path, lut_path, desqueeze_to,
                     skip_color=False, apply_log_convert=True, apply_cdl=True,
                     apply_lut_stage=True, thumb_crop=None, source_space=None,
                     log_space=None):
    """
    Render a slate frame as a PNG: title + metadata text block over a black
    background, a row of three equal-size frame thumbnails (first/mid/last)
    below it, the show logo top right, and a grayscale + color bar reference
    strip along the bottom. The three thumbnails are run through the same
    color pipeline as the deliverable frames (ACEScg -> LogC4 -> CDL -> LUT
    -> Rec.709, including the apply_log_convert/apply_cdl/apply_lut_stage
    color_pipe toggles from Review Drop), so they match whatever look the
    deliverable frames actually got rather than showing raw/log plates.

    width/height are the OUTPUT dimensions - must match the (possibly
    de-squeezed) image frames so concat/append doesn't mismatch.

    tmpdir, exr_pattern, cdl_path, lut_path, desqueeze_to are passed
    through from bake_sequence() so the thumbnails can be baked with the
    exact same color decisions (CDL presence, LUT presence, de-squeeze)
    already resolved for the main bake - no re-deriving them here.
    """
    is_shot = is_shot_context(data)

    if is_shot:
        context_line = "%s / %s / %s" % (
            data.get("episode", ""),
            data.get("sequence") or data.get("scene", ""),
            data.get("shot_code", ""),
        )
    else:
        context_line = "%s / %s" % (
            data.get("asset_type", "Asset"),
            data.get("entity_name", ""),
        )

    lines = [
        context_line,
        "Step: %s   Version: v%03d" % (data.get("step", ""), data.get("version", 1)),
        "Artist: %s" % data.get("artist", ""),
        "Date: %s" % str(data.get("date", ""))[:10],
        "Frame Range: %s - %s" % (first, last),
        "Start TC: %s" % (start_tc if start_tc else "n/a"),
        "Submitted For: %s" % data.get("submitted_for", ""),
        "Description: %s" % data.get("description", ""),
    ]

    font_size = SLATE_FONT_SIZE
    line_height = SLATE_LINE_HEIGHT
    margin_x = 80
    # Pushed down from the old start_y=280 to clear the new title block
    # (TITLE_Y + TITLE_FONT_SIZE + breathing room).
    start_y = TITLE_Y + TITLE_FONT_SIZE + 60

    text_filters = []
    for i, line in enumerate(lines):
        y = start_y + i * line_height
        text_filters.append(
            "drawtext=text='%s':x=%d:y=%d:fontsize=%d:fontcolor=white"
            % (_esc_drawtext(line), margin_x, y, font_size)
        )

    # Title, using the explicit font file so it reads as a bold geometric
    # sans regardless of which default font fontconfig would otherwise pick.
    title_filter = (
        "drawtext=text='%s':fontfile='%s':x=%d:y=%d:fontsize=%d:fontcolor=white"
        % (_esc_drawtext(SLATE_TITLE), TITLE_FONT_PATH, TITLE_X, TITLE_Y, TITLE_FONT_SIZE)
    )

    # ── Bake the three thumbnails (first / mid / last), full color ─────────
    mid = (first + last) // 2

    def _nearest_existing(frame_num):
        """If the exact frame is missing on disk, nudge inward until one
        exists, so a single dropped frame doesn't take out the whole slate."""
        if os.path.exists(frame_path(exr_pattern, frame_num)):
            return frame_num
        for delta in range(1, (last - first) + 1):
            for candidate in (frame_num - delta, frame_num + delta):
                if first <= candidate <= last and os.path.exists(frame_path(exr_pattern, candidate)):
                    return candidate
        return None

    frame_first_actual = _nearest_existing(first)
    frame_mid_actual = _nearest_existing(mid)
    frame_last_actual = _nearest_existing(last)

    thumb1_png = os.path.join(tmpdir, "slate_thumb_1.png")
    thumb2_png = os.path.join(tmpdir, "slate_thumb_2.png")
    thumb3_png = os.path.join(tmpdir, "slate_thumb_3.png")

    have_thumbs = all(
        f is not None for f in (frame_first_actual, frame_mid_actual, frame_last_actual)
    )

    if have_thumbs:
        if skip_color:
            passthrough_thumbnail(
                frame_path(exr_pattern, frame_first_actual), thumb1_png,
                desqueeze_to, SBS_SIZE, crop_to=thumb_crop,
            )
            passthrough_thumbnail(
                frame_path(exr_pattern, frame_mid_actual), thumb2_png,
                desqueeze_to, SBS_SIZE, crop_to=thumb_crop,
            )
            passthrough_thumbnail(
                frame_path(exr_pattern, frame_last_actual), thumb3_png,
                desqueeze_to, SBS_SIZE, crop_to=thumb_crop,
            )
        else:
            bake_thumbnail(
                frame_path(exr_pattern, frame_first_actual), thumb1_png,
                cdl_path, lut_path, desqueeze_to, SBS_SIZE,
                crop_to=thumb_crop, source_space=source_space,
                log_space=log_space,
                apply_log_convert=apply_log_convert, apply_cdl=apply_cdl,
                apply_lut_stage=apply_lut_stage,
            )
            bake_thumbnail(
                frame_path(exr_pattern, frame_mid_actual), thumb2_png,
                cdl_path, lut_path, desqueeze_to, SBS_SIZE,
                crop_to=thumb_crop, source_space=source_space,
                log_space=log_space,
                apply_log_convert=apply_log_convert, apply_cdl=apply_cdl,
                apply_lut_stage=apply_lut_stage,
            )
            bake_thumbnail(
                frame_path(exr_pattern, frame_last_actual), thumb3_png,
                cdl_path, lut_path, desqueeze_to, SBS_SIZE,
                crop_to=thumb_crop, source_space=source_space,
                log_space=log_space,
                apply_log_convert=apply_log_convert, apply_cdl=apply_cdl,
                apply_lut_stage=apply_lut_stage,
            )
    else:
        print(
            "[qt_bake_oiio] WARNING: could not find all of first/mid/last "
            "frames on disk for the slate thumbnail row - skipping "
            "thumbnails, slate will show title/text/strip only."
        )

    # ── Composite: bg -> [3 side-by-side thumbnails] -> logo -> strip -> text ──
    inputs = [
        "-f", "lavfi", "-i", "color=black:size=%dx%d:rate=1" % (width, height),
    ]
    next_input_idx = 1  # input 0 is the lavfi black background
    filter_parts = []
    cur_label = "0:v"

    if have_thumbs:
        thumb_idx_1, thumb_idx_2, thumb_idx_3 = next_input_idx, next_input_idx + 1, next_input_idx + 2
        inputs += ["-i", thumb1_png, "-i", thumb2_png, "-i", thumb3_png]
        next_input_idx += 3

        x1 = SBS_MARGIN_X
        x2 = SBS_MARGIN_X + SBS_WIDTH + SBS_GAP
        x3 = SBS_MARGIN_X + 2 * (SBS_WIDTH + SBS_GAP)

        filter_parts.append("[0:v][%d:v]overlay=%d:%d[bg1]" % (thumb_idx_1, x1, SBS_Y))
        filter_parts.append("[bg1][%d:v]overlay=%d:%d[bg2]" % (thumb_idx_2, x2, SBS_Y))
        filter_parts.append("[bg2][%d:v]overlay=%d:%d[bg3]" % (thumb_idx_3, x3, SBS_Y))
        cur_label = "bg3"

    have_logo = os.path.exists(LOGO_PATH)
    if have_logo:
        logo_idx = next_input_idx
        inputs += ["-i", LOGO_PATH]
        next_input_idx += 1
        # Top right: ffmpeg's main_w/overlay_w expressions right-align the
        # logo regardless of its native pixel size, so LOGO_MARGIN alone
        # controls the gap from both edges.
        filter_parts.append(
            "[%s][%d:v]overlay=main_w-overlay_w-%d:%d[bg4]"
            % (cur_label, logo_idx, LOGO_MARGIN, LOGO_MARGIN)
        )
        cur_label = "bg4"

    # ── Bottom reference strip: grayscale row over a saturated color-bar row ──
    strip_filters = []
    strip_y_top = height - STRIP_HEIGHT
    strip_y_bottom = height - STRIP_ROW_HEIGHT
    gray_step_w = width / float(GRAYSCALE_STEPS)
    for i in range(GRAYSCALE_STEPS):
        # Evenly spaced black -> white steps, last step forced to pure white
        # so the ramp actually reaches 0xFFFFFF rather than stopping short.
        level = int(round(255 * i / (GRAYSCALE_STEPS - 1)))
        hexcol = "%02x%02x%02x" % (level, level, level)
        seg_x = int(round(i * gray_step_w))
        seg_w = int(round((i + 1) * gray_step_w)) - seg_x
        strip_filters.append(
            "drawbox=x=%d:y=%d:w=%d:h=%d:color=0x%s:t=fill"
            % (seg_x, strip_y_top, seg_w, STRIP_ROW_HEIGHT, hexcol)
        )
    bar_step_w = width / float(len(COLOR_BARS))
    for i, color in enumerate(COLOR_BARS):
        seg_x = int(round(i * bar_step_w))
        seg_w = int(round((i + 1) * bar_step_w)) - seg_x
        strip_filters.append(
            "drawbox=x=%d:y=%d:w=%d:h=%d:color=%s:t=fill"
            % (seg_x, strip_y_bottom, seg_w, STRIP_ROW_HEIGHT, color)
        )

    all_overlay_filters = strip_filters + [title_filter] + text_filters
    if filter_parts:
        # Chain the strip + drawtext onto the last labeled node, output [out].
        filter_parts[-1] += ";[%s]%s[out]" % (cur_label, ",".join(all_overlay_filters))
        filter_complex = ";".join(filter_parts)
    else:
        # No thumbnails, no logo: strip + drawtext chain straight on the bg.
        filter_complex = "[0:v]%s[out]" % ",".join(all_overlay_filters)

    cmd = [FFMPEG, "-y"] + inputs + [
        "-filter_complex", filter_complex,
        "-map", "[out]",
        "-vframes", "1", dst_path,
    ]
    run(cmd, label="Slate frame (title + thumbnails + strip + text)")


# ---------------------------------------------------------------------------
# Main bake pipeline
# ---------------------------------------------------------------------------

def bake_sequence(data, output_paths):
    """
    Full bake pipeline:
      1. Bake each EXR frame to a temp PNG with color transform
         (or, for skip_color movie sources, pass frames/movie through)
      2. Optionally build slate PNG
      3. Concatenate slate + frames via FFmpeg
      4. Add burn-ins
      5. Encode to ProRes QT for each output path

    Flag extras (optional, used by the Review Drop app):
      include_slate  - bool, default True
      skip_color     - bool, default False (MOV/QT sources)
      movie_path     - path to an existing .mov/.mp4 when skip_color is True
      color_pipe     - {log_convert, cdl, show_lut} stage toggles (default all on)
    """
    include_slate = data.get("include_slate", True)
    skip_color = data.get("skip_color", False)
    movie_path = data.get("movie_path")
    apply_log, apply_cdl_stage, apply_lut_stage = color_pipe_stages(data, skip_color)

    if skip_color and movie_path:
        bake_movie_passthrough(data, output_paths, movie_path, include_slate)
        return

    exr_pattern = data.get("exr_path") or data.get("exr_path_pattern", "")
    first, last = get_frame_range(data)

    # Resolve the source start timecode (flag -> EXR -> frame-derived).
    start_tc, tc_source = resolve_start_timecode(data, exr_pattern, first)
    print("[qt_bake_oiio] Start TC: %s (source: %s)" % (start_tc, tc_source))
    print(
        "[qt_bake_oiio] include_slate=%s skip_color=%s "
        "color_pipe={log_convert=%s, cdl=%s, show_lut=%s}"
        % (include_slate, skip_color, apply_log, apply_cdl_stage, apply_lut_stage)
    )

    # Source colourspace, resolved per flag and LOGGED. Getting this wrong is
    # invisible on neutrals and wrong on everything saturated, so it does not
    # get to be a silent constant. See source_colorspace().
    src_space, src_why = source_colorspace(data)
    # The CDL and LUT are applied in the CAMERA's log space (LogC4 for ARRI,
    # D-Log for DJI, ...) -- see CAMERA_LOG_SPACES. Logged for the same reason.
    log_space, log_why = resolve_log_space(data)
    print("[qt_bake_oiio] Source colourspace: %s (%s) -> %s (%s)"
          % (src_space, src_why, log_space, log_why))

    # CDL path (shots only — assets skip CDL). CDL is an optional creative
    # grade: if absent, skip it but log so it's visible that the QT is
    # ungraded. color_pipe.cdl=False forces skip even when a .cc exists.
    cdl_path = None
    if is_shot_context(data) and not skip_color and apply_cdl_stage:
        shot = data.get("shot_code", "")
        # Same plates/ folder the per-shot LUT comes from (see shot_plates_dir).
        plates_dir = shot_plates_dir(data)
        cdl_path = find_shot_cdl(plates_dir, shot)
        if cdl_path:
            print("[qt_bake_oiio] CDL: applying %s" % cdl_path)
        else:
            print(
                "[qt_bake_oiio] CDL: none found under %s for shot %s — baking UNGRADED"
                % (plates_dir, shot)
            )
    else:
        if skip_color:
            print("[qt_bake_oiio] CDL/LUT: skipped (skip_color)")
        elif not apply_cdl_stage:
            print("[qt_bake_oiio] CDL: skipped (color_pipe.cdl=false)")
        else:
            print("[qt_bake_oiio] CDL: skipped (asset turntable)")

    # LUT: decided once, here, so every frame + thumbnail in this bake uses
    # exactly the same one. Prefers the shot's own plates/<plate>.lut, falls
    # back to the global show LUT, and finally to a generic LogC4->Rec.709
    # display transform (viewable, roughly correct) rather than shipping flat
    # log. Every branch logs, since the look differs between them. The
    # resolution itself always runs (cheap) regardless of apply_lut_stage —
    # bake_frame/bake_thumbnail are what actually gate on the toggle — so the
    # status dot can still report whether a LUT WOULD have been found.
    if skip_color:
        lut_path = None
    else:
        lut_path = resolve_lut_path(data)
        if lut_path is None:
            show_lut, why = resolve_show_lut(data)
            if os.path.exists(show_lut):
                lut_path = show_lut
                print("[qt_bake_oiio] LUT: falling back to show LUT %s (%s)"
                      % (show_lut, why))
            else:
                print(
                    "[qt_bake_oiio] LUT: no per-shot LUT and show LUT NOT FOUND "
                    "at %s (%s) — falling back to display transform '%s' / '%s'. "
                    "Look will differ from final show look."
                    % (show_lut, why, OCIO_REC709_DISPLAY, OCIO_REC709_VIEW)
                )
        if not apply_lut_stage:
            print("[qt_bake_oiio] LUT: stage disabled (color_pipe.show_lut=false)")

    if not apply_log:
        print("[qt_bake_oiio] LogC4 convert: skipped (color_pipe.log_convert=false)")

    # Anamorphic de-squeeze + fixed delivery size. Read the pixel aspect
    # ratio and resolution ONCE from the first frame (a sequence shares one
    # PAR). If PAR != 1.0, de-squeeze by reducing height (new_height =
    # height / PAR), keeping width. Then EVERY frame is placed in the fixed
    # DELIVERY_WIDTH x DELIVERY_HEIGHT frame, so all QTs are 1920x1080
    # regardless of source resolution. The slate is always delivery size too.
    first_exr = frame_path(exr_pattern, first)
    src_w, src_h = read_resolution(first_exr)
    par = read_pixel_aspect(first_exr)
    desqueeze_to = None
    # De-squeeze and blow-up are decided together but separately - see
    # resolve_anamorphic(). If the decision itself fails, fall back to the
    # render's own PAR (the pre-2026-10-19 behaviour), and say so.
    try:
        anamorphic = resolve_anamorphic(data, src_w, src_h, par)
    except Exception as exc:
        print("[qt_bake_oiio] Anamorphic: ERROR deciding (%s) - falling back "
              "to the render PAR %.4f for both de-squeeze and blow-up"
              % (exc, par))
        anamorphic = {"squeeze": par, "anamorphic": abs(par - 1.0) > 1e-3,
                      "source": "render", "notes": [], "warn": True,
                      "plate": None}
    for line in anamorphic["notes"]:
        print("[qt_bake_oiio] Anamorphic: %s" % line)
    squeeze = anamorphic["squeeze"]
    if src_w is None or src_h is None:
        print("[qt_bake_oiio] Resolution: could not read; no de-squeeze applied")
    elif squeeze and abs(squeeze - 1.0) > 1e-3:
        new_h = int(round(src_h / squeeze))
        print(
            "[qt_bake_oiio] De-squeeze: %.4fx, %dx%d -> %dx%d "
            "(height/squeeze, Lanczos3)" % (squeeze, src_w, src_h, src_w, new_h)
        )
        desqueeze_to = (src_w, new_h)
    else:
        print("[qt_bake_oiio] De-squeeze: none (square pixels)")

    # All QTs deliver at this fixed size, filling it horizontally. The
    # geometry is decided once here (from the first frame, post-de-squeeze)
    # and the same oiiotool args are reused for every frame, so the whole
    # sequence is framed identically.
    out_w, out_h = DELIVERY_WIDTH, DELIVERY_HEIGHT
    frame_src_w, frame_src_h = desqueeze_to if desqueeze_to else (src_w, src_h)
    # Anamorphic shots only. Decided by resolve_anamorphic() from the camera
    # plate (or the flag's "anamorphic" override), NOT from whether a
    # de-squeeze happened: a render the artist already de-squeezed has square
    # pixels and still needs the blow-up.
    blowup = ANAMORPHIC_BLOWUP if anamorphic["anamorphic"] else 1.0
    frame_args, framing_note = framing_plan(
        frame_src_w, frame_src_h, out_w, out_h, blowup=blowup
    )
    # The same region, in source pixels, for the slate thumbnails. None when
    # there is no blow-up, which leaves those commands exactly as they were.
    thumb_crop = delivery_source_crop(
        frame_src_w, frame_src_h, out_w, out_h, blowup
    )
    print("[qt_bake_oiio] Delivery: %s" % framing_note)

    with tempfile.TemporaryDirectory(prefix="qt_bake_") as tmpdir:
        print("[qt_bake_oiio] Working in temp dir: %s" % tmpdir)

        # A .ccc or .cdl has to become a bare .cc before OCIO will load it
        # (see cdl_as_cc). Done here, inside the temp dir, so the extracted
        # file goes away with the bake and nothing is written beside the
        # plates. A failure to convert degrades to ungraded rather than
        # killing the QT.
        if cdl_path:
            cdl_path = cdl_as_cc(cdl_path, tmpdir)
            if not cdl_path:
                print("[qt_bake_oiio] CDL: conversion failed — baking UNGRADED")

        # ── 1. Bake each frame ────────────────────────────────────────────────
        # STUDIO_QT_PARALLEL_FRAMES_2026_12_18: frames are baked in parallel. The job list is
        # built in frame order (and missing frames reported) exactly as the
        # serial loop did; the pool only changes when each one runs.
        jobs = []
        for frame_num in range(first, last + 1):
            src = frame_path(exr_pattern, frame_num)
            if not os.path.exists(src):
                print("[qt_bake_oiio] WARNING: missing frame %s" % src)
                continue
            jobs.append((src, os.path.join(tmpdir, "frame_%04d.png" % frame_num)))

        def _bake_one(job):
            src, dst = job
            if skip_color:
                passthrough_frame(
                    src, dst, desqueeze_to=desqueeze_to, frame_args=frame_args,
                )
            else:
                bake_frame(
                    src, dst, cdl_path=cdl_path, lut_path=lut_path,
                    desqueeze_to=desqueeze_to, frame_args=frame_args,
                    apply_log_convert=apply_log, apply_cdl=apply_cdl_stage,
                    apply_lut_stage=apply_lut_stage, source_space=src_space,
                    log_space=log_space,
                )
            if _progress[0] is not None:  # STUDIO_QT_STATUS_2026_12_18
                _progress[0].tick()
            return dst

        global _OIIO_THREAD_ARGS, _EARLY_CHANNEL_ARGS
        _progress = [_qt_status.Progress(_STATUS_KEY, len(jobs))
                     if (_qt_status is not None and _STATUS_KEY) else None]
        workers = min(bake_workers(), max(1, len(jobs)))
        cores = os.cpu_count() or 2
        _EARLY_CHANNEL_ARGS = early_channel_args(jobs[0][0]) if jobs else []
        _OIIO_THREAD_ARGS = (["--threads", str(max(1, cores // workers))]
                             if workers > 1 else [])
        print("[qt_bake_oiio] Frame bake: %d frames, %d at a time"
              % (len(jobs), workers))
        try:
            if workers == 1:
                baked_frames = [_bake_one(job) for job in jobs]
            else:
                with concurrent.futures.ThreadPoolExecutor(workers) as pool:
                    futures = [pool.submit(_bake_one, job) for job in jobs]
                    try:
                        baked_frames = [f.result() for f in futures]
                    except BaseException:
                        for f in futures:
                            f.cancel()
                        raise
        finally:
            _OIIO_THREAD_ARGS = []
            _EARLY_CHANNEL_ARGS = []

        if not baked_frames:
            raise RuntimeError("No frames were baked — check EXR path: %s" % exr_pattern)

        _status_stage("slate")  # STUDIO_QT_STATUS_2026_12_18
        # ── 2. Build slate (optional) ─────────────────────────────────────────
        slate_path = None
        if include_slate:
            slate_path = os.path.join(tmpdir, "slate.png")
            build_slate_png(
                data, slate_path, first, last, start_tc, out_w, out_h,
                tmpdir=tmpdir, exr_pattern=exr_pattern, cdl_path=cdl_path,
                lut_path=lut_path, desqueeze_to=desqueeze_to,
                thumb_crop=thumb_crop, source_space=src_space,
                log_space=log_space,
                skip_color=skip_color,
                apply_log_convert=apply_log, apply_cdl=apply_cdl_stage,
                apply_lut_stage=apply_lut_stage,
            )

        # ── 3. Build frame list for FFmpeg concat ─────────────────────────────
        # The trailing duplicate of the last file is required so the previous
        # duration= line actually applies — but ffmpeg also encodes that
        # duplicate as a real frame. Cap with -frames:v below so a single EXR
        # stays one image frame (plus optional slate), not two.
        concat_list = os.path.join(tmpdir, "frames.txt")
        with open(concat_list, "w") as f:
            if slate_path:
                f.write("file '%s'\n" % slate_path)
                f.write("duration %f\n" % PLAYBACK_FRAME_DURATION)
            for baked in baked_frames:
                f.write("file '%s'\n" % baked)
                f.write("duration %f\n" % PLAYBACK_FRAME_DURATION)
            if baked_frames:
                f.write("file '%s'\n" % baked_frames[-1])

        expected_frames = len(baked_frames) + (1 if slate_path else 0)

        if include_slate:
            # Slate at output index 0; first image frame at index 1.
            burnin_offset = first - 1
            start_tc_frames = tc_to_frames(start_tc)
            if start_tc_frames is not None:
                burnin_start_tc = frames_to_tc(start_tc_frames - 1)
            else:
                burnin_start_tc = start_tc
        else:
            burnin_offset = first
            burnin_start_tc = start_tc

        cdl_status, lut_status = compute_indicator_statuses(
            data, skip_color, cdl_path, apply_cdl_stage, apply_lut_stage, lut_path,
        )
        burnin_filters = build_drawtext_filters(
            data, burnin_offset, burnin_start_tc,
            cdl_status=cdl_status, lut_status=lut_status,
            # Slate sits at output index 0; mask and burn-ins start on the
            # first picture frame after it.
            burnin_first_frame=1 if slate_path else 0,
        )
        embed_tc = burnin_start_tc

        _status_stage("ProRes")  # STUDIO_QT_STATUS_2026_12_18
        # ── 4+5. Encode to ProRes QT with burn-ins and TC track ───────────────
        for out_path in output_paths:
            out_dir = os.path.dirname(out_path)
            if out_dir and not os.path.exists(out_dir):
                os.makedirs(out_dir)

            cmd = [
                FFMPEG, "-y",
                "-f", "concat",
                "-safe", "0",
                "-i", concat_list,
                "-vf", burnin_filters,
                "-frames:v", str(expected_frames),
                "-c:v", "prores_ks",
                "-profile:v", "3",        # ProRes 422 HQ
                "-vendor", "apl0",
                "-pix_fmt", "yuv422p10le",
                "-r", PLAYBACK_FPS,
            ]

            if embed_tc:
                cmd += ["-timecode", embed_tc]

            cmd.append(out_path)

            run(cmd, label="Encode QT: %s" % os.path.basename(out_path))
            print("[qt_bake_oiio] Written: %s" % out_path)

        # Web review proxy beside the PRIMARY output only - the editorial drop
        # wants ProRes and nothing else.
        if output_paths:
            _status_stage("H.264")  # STUDIO_QT_STATUS_2026_12_18
            write_review_proxy(data, output_paths[0], embed_tc)


def review_proxy_path(movie_path):
    """Path of the h264 review proxy that sits beside a baked QT.

    Pure string derivation, identical to qt_watcher's own helper - the two
    sides agree by convention rather than the bake having to report back.
    """
    return os.path.splitext(movie_path)[0] + REVIEW_PROXY_EXT


def write_review_proxy(data, src_movie, embed_tc=None):
    """Transcode a finished ProRes QT to a small h264 .mp4 for ShotGrid.

    Re-encodes the finished QT rather than re-running the whole frame bake:
    burn-ins, slate and color are already in the picture, so this is a single
    cheap pass, and the extra generation of h264 is immaterial for review.

    Never raises - the proxy is an optimisation, and a failure here must not
    cost the caller a ProRes deliverable that already wrote successfully.
    Returns the proxy path on success, else None.
    """
    if not data.get("review_proxy", REVIEW_PROXY_ENABLED_DEFAULT):
        print("[qt_bake_oiio] Review proxy: skipped (review_proxy=false)")
        return None

    dst = review_proxy_path(src_movie)
    if dst == src_movie:
        print("[qt_bake_oiio] Review proxy: source is already %s, skipping"
              % REVIEW_PROXY_EXT)
        return None

    cmd = [
        FFMPEG, "-y",
        "-i", src_movie,
        "-c:v", "libx264",
        "-preset", REVIEW_PROXY_PRESET,
        "-crf", REVIEW_PROXY_CRF,
        # Browser-playable chroma. 10-bit 4:2:2 will not decode in a web player.
        "-pix_fmt", "yuv420p",
        # h264 requires even dimensions; harmless when they already are.
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-movflags", "+faststart",
        "-r", PLAYBACK_FPS,
    ]
    if embed_tc:
        cmd += ["-timecode", embed_tc]
    cmd.append(dst)

    try:
        run(cmd, label="Review proxy (h264): %s" % os.path.basename(dst))
    except Exception as exc:
        print("[qt_bake_oiio] WARNING: review proxy failed (%s). The ProRes "
              "deliverable is unaffected; ShotGrid will fall back to "
              "uploading it." % exc)
        return None

    print("[qt_bake_oiio] Written: %s" % dst)
    return dst


def bake_movie_passthrough(data, output_paths, movie_path, include_slate):
    """Re-wrap an existing MOV/MP4 with burn-ins (and optional slate). No OCIO."""
    if not os.path.exists(movie_path):
        raise RuntimeError("movie_path not found: %s" % movie_path)

    print("[qt_bake_oiio] Movie passthrough (skip_color): %s" % movie_path)
    print("[qt_bake_oiio] include_slate=%s" % include_slate)

    first, last = get_frame_range(data)
    start_tc = data.get("start_timecode") or "00:00:00:00"

    fit = "scale=%d:%d:force_original_aspect_ratio=decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2" % (
        DELIVERY_WIDTH, DELIVERY_HEIGHT, DELIVERY_WIDTH, DELIVERY_HEIGHT
    )

    with tempfile.TemporaryDirectory(prefix="qt_bake_mov_") as tmpdir:
        slate_path = None
        if include_slate:
            slate_path = os.path.join(tmpdir, "slate.png")
            # Minimal slate without EXR thumbnails
            build_slate_png(
                data, slate_path, first, last, start_tc,
                DELIVERY_WIDTH, DELIVERY_HEIGHT,
                tmpdir=tmpdir, exr_pattern="", cdl_path=None,
                lut_path=None, desqueeze_to=None,
            )

        if include_slate:
            burnin_offset = first - 1
            start_tc_frames = tc_to_frames(start_tc)
            burnin_start_tc = (
                frames_to_tc(start_tc_frames - 1)
                if start_tc_frames is not None else start_tc
            )
        else:
            burnin_offset = first
            burnin_start_tc = start_tc

        burnin_filters = build_drawtext_filters(
            data, burnin_offset, burnin_start_tc,
            burnin_first_frame=1 if slate_path else 0,
        )
        vf = "%s,%s" % (fit, burnin_filters)

        for out_path in output_paths:
            out_dir = os.path.dirname(out_path)
            if out_dir and not os.path.exists(out_dir):
                os.makedirs(out_dir)

            if slate_path:
                # slate (1 frame) + movie
                cmd = [
                    FFMPEG, "-y",
                    "-loop", "1", "-t", str(PLAYBACK_FRAME_DURATION), "-i", slate_path,
                    "-i", movie_path,
                    "-filter_complex",
                    "[0:v]%s[slate];[1:v]%s[mov];[slate][mov]concat=n=2:v=1:a=0[out]"
                    % (fit, vf),
                    "-map", "[out]",
                    "-c:v", "prores_ks",
                    "-profile:v", "3",
                    "-vendor", "apl0",
                    "-pix_fmt", "yuv422p10le",
                    "-r", PLAYBACK_FPS,
                    "-timecode", burnin_start_tc,
                    out_path,
                ]
            else:
                cmd = [
                    FFMPEG, "-y",
                    "-i", movie_path,
                    "-vf", vf,
                    "-c:v", "prores_ks",
                    "-profile:v", "3",
                    "-vendor", "apl0",
                    "-pix_fmt", "yuv422p10le",
                    "-r", PLAYBACK_FPS,
                    "-timecode", burnin_start_tc,
                    out_path,
                ]

            run(cmd, label="Encode QT (movie passthrough): %s" % os.path.basename(out_path))
            print("[qt_bake_oiio] Written: %s" % out_path)

        if output_paths:
            write_review_proxy(data, output_paths[0], burnin_start_tc)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    if len(sys.argv) < 3:
        print("Usage: python3 qt_bake_oiio.py <flag_json> <output_path> [<output_path2> ...]")
        sys.exit(1)

    flag_path = sys.argv[1]
    output_paths = sys.argv[2:]
    global _STATUS_KEY  # STUDIO_QT_STATUS_2026_12_18
    if _qt_status is not None:
        _STATUS_KEY = _qt_status.key_from_flag(flag_path)

    print("[qt_bake_oiio] Reading flag: %s" % flag_path)
    with open(flag_path, "r") as f:
        data = json.load(f)

    bake_sequence(data, output_paths)
    print("[qt_bake_oiio] Done. Wrote %d output(s)." % len(output_paths))


if __name__ == "__main__":
    main()