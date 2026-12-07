"""Output-size math.

One direction: you give a target size, this solves for the video bitrate that
lands on it (after subtracting audio and container overhead). Two-pass encoding
then hits that target within about 2%.

The target is a ceiling. Below it, the export aims at the bitrate that keeps
the source's own quality (`source_quality_bitrate`); `quality_for` then rates
the chosen bitrate against that.
"""

# Decimal, not binary: upload limits on the web are quoted in decimal MB,
# so a 12 MB cap means 12,000,000 bytes. Treating it as binary would put an
# 11.5 MB target at 12,058,624 bytes - over the cap, and rejected.
MB = 1_000_000

# Container/muxing overhead for MP4 - roughly 0.5% plus a fixed header cost.
MUX_OVERHEAD = 0.005
MUX_FIXED_BYTES = 8 * 1024

def audio_bits(duration, audio_kbps, has_audio):
    """Total audio payload in bits for `duration` seconds."""
    if not has_audio or audio_kbps <= 0:
        return 0
    return audio_kbps * 1000 * duration


def bitrate_for_target(target_bytes, duration, audio_kbps=0, has_audio=False):
    """Video bitrate (bits/sec) needed to land a `target_bytes` file.

    Subtracts audio and container overhead first, so the video budget is what
    is actually left over.
    """
    if duration <= 0:
        return 0

    usable = target_bytes * (1.0 - MUX_OVERHEAD) - MUX_FIXED_BYTES
    total_bits = max(0.0, usable) * 8
    video_bits = total_bits - audio_bits(duration, audio_kbps, has_audio)
    if video_bits <= 0:
        return 0
    return video_bits / duration


def size_for_bitrate(video_bps, duration, audio_kbps=0, has_audio=False):
    """Inverse of `bitrate_for_target` - predicted bytes on disk."""
    if duration <= 0:
        return 0
    total_bits = video_bps * duration + audio_bits(duration, audio_kbps, has_audio)
    payload = total_bits / 8
    # The fixed header is inside the overhead, not added after it, so that
    # this is the exact inverse of bitrate_for_target.
    return int((payload + MUX_FIXED_BYTES) / (1.0 - MUX_OVERHEAD))


# -- source-quality bitrate ----------------------------------------------------
# The export aims to keep the SOURCE's quality, so the bitrate it wants is
# read from how hard the source itself is encoded over the selected range.

# Re-encoding headroom over the source rate: a re-encode at 1x the source
# rate still visibly loses detail (generation loss), 2x keeps it.
REENCODE_FACTOR = 2.0
# HEVC / VP9 / AV1 sources pack ~1.5x more quality per bit than the H.264 we
# write, so matching them needs more headroom.
EFFICIENT_CODEC_FACTOR = 3.0
EFFICIENT_CODECS = ("hevc", "h265", "vp9", "av1", "libdav1d", "libaom-av1")
# Bits needed scale sub-linearly with pixel rate (larger frames compress
# better per pixel), so a downscale or crop saves less than its pixel ratio.
PIXEL_RATE_EXPONENT = 0.75
# Sanity ceiling in bits per pixel per frame of the OUTPUT: past this H.264
# gains nothing visible. Stops ProRes / intra-only sources asking for 100s
# of Mb/s.
MAX_BPP = 0.50
# Fallback when the source bitrate is unknown: bits per pixel per frame at
# which H.264 is effectively transparent at web sizes.
TRANSPARENT_BPP = 0.150


def bits_per_pixel(video_bps, width, height, fps):
    """Bitrate normalised by frame size and rate."""
    pixels_per_sec = max(1.0, width * height * max(fps, 1.0))
    return video_bps / pixels_per_sec


def source_quality_bitrate(src_bps, src_codec, src_w, src_h, src_fps,
                           out_w, out_h, out_fps):
    """Video bitrate (bits/sec) that keeps the source's quality in the export.

    `src_bps` is the source video bitrate over the selected range (0 if
    unknown). The output keeps the source fps under a speed change, so speed
    does not enter here; a crop, downscale or lower fps does, through the
    pixel-rate ratio.
    """
    out_rate = max(1.0, out_w * out_h * max(out_fps, 1.0))
    if src_bps <= 0:
        return TRANSPARENT_BPP * out_rate

    codec = (src_codec or "").lower()
    factor = (EFFICIENT_CODEC_FACTOR if codec in EFFICIENT_CODECS
              else REENCODE_FACTOR)
    src_rate = max(1.0, src_w * src_h * max(src_fps, 1.0))
    ratio = min(1.0, out_rate / src_rate)
    want = factor * src_bps * ratio ** PIXEL_RATE_EXPONENT
    return min(want, MAX_BPP * out_rate)


# How close the chosen bitrate gets to the source-quality bitrate, as
# (minimum ratio, label, note). window.py maps the labels to colours.
QUALITY_BANDS = (
    (0.98, "excellent", "matches the source"),
    (0.70, "very good", "very close to the source"),
    (0.45, "good", "slightly softer than the source"),
    (0.25, "fair", "visibly softer on motion and detail"),
    (0.00, "poor", "shorten the cut or drop the resolution"),
)


def quality_for(video_bps, width, height, fps, want_bps=0):
    """How the chosen bitrate will look against the source. Dict for the UI.

    Rated as a fraction of `want_bps` (the source-quality bitrate); without
    one, against the fixed transparent rate for this geometry.
    """
    if video_bps <= 0 or width <= 0 or height <= 0:
        return None

    bpp = bits_per_pixel(video_bps, width, height, fps)
    if want_bps <= 0:
        want_bps = TRANSPARENT_BPP * width * height * max(fps, 1.0)
    ratio = video_bps / want_bps
    for threshold, label, note in QUALITY_BANDS:
        if ratio >= threshold:
            break

    score = max(0, min(100, int(round(ratio * 100))))
    return {"bpp": bpp, "label": label, "note": note, "score": score}


def fmt_size(num_bytes):
    """Human-readable byte count."""
    if num_bytes <= 0:
        return "0 MB"
    if num_bytes < 1000:
        return f"{num_bytes} B"
    if num_bytes < MB:
        return f"{num_bytes / 1000:.0f} KB"
    return f"{num_bytes / MB:.2f} MB"


def fmt_bitrate(bps):
    """Human-readable bitrate."""
    if bps <= 0:
        return "-"
    if bps < 1_000_000:
        return f"{bps / 1000:.0f} kb/s"
    return f"{bps / 1_000_000:.2f} Mb/s"


def fmt_time(seconds):
    """Seconds -> MM:SS.mmm, the display format used throughout."""
    if seconds is None or seconds < 0:
        seconds = 0
    total_ms = int(round(seconds * 1000))
    minutes, rem = divmod(total_ms, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{minutes:02d}:{secs:02d}.{ms:03d}"
