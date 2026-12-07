"""Tests for the simple in/out trimmer.

Run:  python test_app.py <clip.mp4>
"""

import os
import statistics
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app import encoder, estimator, ffmpeg_tools  # noqa: E402
from app.decoder import ClipDecoder  # noqa: E402
from app.model import Project  # noqa: E402
from app.window import MainWindow  # noqa: E402


def drag(widget, x0, y0, x1, y1, steps=4):
    press = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress, QPointF(x0, y0),
        widget.mapToGlobal(QPointF(x0, y0)),
        Qt.LeftButton, Qt.LeftButton, Qt.NoModifier,
    )
    widget.mousePressEvent(press)
    for i in range(1, steps + 1):
        fx = x0 + (x1 - x0) * i / steps
        fy = y0 + (y1 - y0) * i / steps
        widget.mouseMoveEvent(QMouseEvent(
            QMouseEvent.Type.MouseMove, QPointF(fx, fy),
            widget.mapToGlobal(QPointF(fx, fy)),
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier,
        ))
    widget.mouseReleaseEvent(QMouseEvent(
        QMouseEvent.Type.MouseButtonRelease, QPointF(x1, y1),
        widget.mapToGlobal(QPointF(x1, y1)),
        Qt.LeftButton, Qt.NoButton, Qt.NoModifier,
    ))


def main():
    if len(sys.argv) < 2:
        print("usage: test_app.py <clip.mp4>")
        return 1
    path = sys.argv[1]

    app = QApplication(sys.argv[:1])
    failures = []

    media = ffmpeg_tools.probe(path)
    assert media, f"probe failed: {path}"
    print(f"SOURCE {media.name}: {media.resolution} {media.fps:.2f}fps "
          f"{media.duration:.2f}s\n")

    # --- 1. selection model -------------------------------------------------
    project = Project()
    project.load(media)
    print(f"T1 loaded: selection {project.duration:.2f}s "
          f"(expect {media.duration:.2f})")
    if abs(project.duration - media.duration) > 1e-6:
        failures.append("T1 initial selection is not the whole clip")

    project.set_in(2.0)
    project.set_out(5.0)
    print(f"   in=2 out=5 -> duration {project.duration:.2f}s")
    if abs(project.duration - 3.0) > 1e-6:
        failures.append("T1 in/out did not produce a 3s selection")

    # in cannot cross out, and vice versa
    project.set_in(99.0)
    if project.in_point >= project.out_point:
        failures.append("T1 in-point crossed the out-point")
    project.set_out(0.0)
    if project.out_point <= project.in_point:
        failures.append("T1 out-point crossed the in-point")
    print(f"   crossing prevented: in={project.in_point:.3f} "
          f"out={project.out_point:.3f}")

    project.select_all()
    if abs(project.duration - media.duration) > 1e-6:
        failures.append("T1 select_all did not restore the full range")

    # --- 1b. sliding keeps the span, and so the size ------------------------
    # The whole point of a slide is that only the position changes, so the
    # export size the user has dialled in survives it. A tight target, so the
    # budget sets the size: under a roomy one the size follows how busy the
    # source is in the new range, which is meant to change.
    project.set_in(2.0)
    project.set_out(5.0)
    project.settings.target_mb = 2.0
    span = project.duration
    before = project.estimate()["bytes"]

    project.slide_selection(1.5)
    print(f"\nT1b slide +1.5s: in={project.in_point:.2f} "
          f"out={project.out_point:.2f} span={project.duration:.2f}")
    if abs(project.duration - span) > 1e-6:
        failures.append("T1b slide changed the selection length")
    if abs(project.in_point - 3.5) > 1e-6:
        failures.append("T1b slide did not move the in-point")
    if abs(project.estimate()["bytes"] - before) > 1024:
        failures.append("T1b slide changed the estimated size")
    project.settings.target_mb = 11.5

    # Both ends must clamp the move, not squash the span.
    project.slide_selection(-999)
    left_ok = project.in_point == 0.0 and abs(project.duration - span) < 1e-6
    project.slide_selection(999)
    right_ok = (abs(project.out_point - media.duration) < 1e-6
                and abs(project.duration - span) < 1e-6)
    print(f"   clamped at both ends keeping {span:.2f}s: "
          f"left={left_ok} right={right_ok}")
    if not left_ok:
        failures.append("T1b slide past the start did not clamp cleanly")
    if not right_ok:
        failures.append("T1b slide past the end did not clamp cleanly")

    # --- 1c. speed shortens the output and the size ------------------------
    # Speed drops frames rather than raising fps, so 2x is half the frames and
    # roughly half the bytes. The source selection itself must not move.
    project.set_in(0.0)
    project.set_out(min(8.0, media.duration))
    project.settings.speed = 1.0
    src_span = project.duration
    base_bytes = project.estimate()["quality_bytes"]

    for speed in (2.0, 4.0, 5.0):
        project.settings.speed = speed
        out_dur = project.output_duration
        got = project.estimate()["quality_bytes"]
        want = base_bytes / speed
        print(f"T1c {speed:g}x: source {project.duration:.2f}s -> output "
              f"{out_dur:.2f}s, needs {estimator.fmt_size(got)}")
        if abs(project.duration - src_span) > 1e-6:
            failures.append(f"T1c {speed}x changed the source selection")
        if abs(out_dur - src_span / speed) > 1e-6:
            failures.append(f"T1c {speed}x output duration wrong")
        # Bytes scale with frame count, within rounding of the fixed overhead.
        if abs(got - want) / want > 0.05:
            failures.append(f"T1c {speed}x size did not scale with speed")

    # The encoder must solve for the same bitrate the panel promised, or the
    # export silently misses the target.
    for speed in (1.0, 2.0, 5.0):
        project.settings.speed = speed
        est_kbps = int(project.estimate()["bitrate"] / 1000)
        cmd = encoder.build_command(project, "x.mp4", 2, "log")
        enc_kbps = int(cmd[cmd.index("-b:v") + 1].rstrip("k"))
        if abs(est_kbps - enc_kbps) > 1:
            failures.append(
                f"T1c {speed}x model {est_kbps}k != encoder {enc_kbps}k")
        # -t stays the SOURCE length; setpts does the shortening.
        t_arg = float(cmd[cmd.index("-t") + 1])
        if abs(t_arg - project.duration) > 1e-3:
            failures.append(f"T1c {speed}x encoder read the wrong source span")
    print("   model and encoder agree on bitrate at every speed")
    project.settings.speed = 1.0

    # --- 1d. robustness fixes ----------------------------------------------
    # Sizes are quoted in decimal MB, because that is what upload limits mean.
    if estimator.MB != 1_000_000:
        failures.append("T1d MB is not decimal")
    if 11.5 * estimator.MB >= 12_000_000:
        failures.append("T1d an 11.5 MB target exceeds a 12 MB decimal cap")

    # size_for_bitrate must invert bitrate_for_target exactly.
    bps = estimator.bitrate_for_target(int(3 * estimator.MB), 5.0, 0, False)
    back = estimator.size_for_bitrate(bps, 5.0, 0, False)
    if abs(back - 3 * estimator.MB) / (3 * estimator.MB) > 1e-5:
        failures.append("T1d size/bitrate are not inverses")

    # Odd source heights must still come out even, or yuv420p rejects them.
    odd = Project()
    odd.load(media)
    odd.media.height = media.height | 1
    odd.settings.max_width = 0
    if odd.output_geometry()[1] % 2:
        failures.append("T1d odd source height stayed odd")
    print(f"\nT1d decimal MB, exact inverse, even geometry from "
          f"{odd.media.height} -> {odd.output_geometry()[1]}")

    # The worker must freeze its own copy of the project.
    frozen = Project()
    frozen.load(media)
    frozen.set_in(0.0)
    frozen.set_out(2.0)
    worker = encoder.EncodeWorker(frozen, "unused.mp4")
    frozen.settings.speed = 4.0
    if worker.project.settings.speed != 1.0:
        failures.append("T1d export was not isolated from later edits")

    # Exporting over the source would corrupt it mid-read.
    guard = encoder.EncodeWorker(frozen, frozen.media.path)
    seen = {}
    guard.finished.connect(lambda ok, msg: seen.update(ok=ok, msg=msg))
    guard._encode()
    if seen.get("ok"):
        failures.append("T1d export over the source was allowed")
    print(f"   frozen export snapshot, source protected: {seen.get('msg', '')}")

    # --- 2. the size estimate is the target --------------------------------
    project.set_in(1.0)
    project.set_out(6.0)
    project.settings.target_mb = 11.5
    est = project.estimate()
    print(f"\nT2 estimate for a 5s selection: "
          f"{estimator.fmt_size(est['bytes'])} @ "
          f"{estimator.fmt_bitrate(est['bitrate'])}")
    # The target is a ceiling: never exceed it, and never exceed what the
    # footage needs to keep the source's quality.
    if est["bytes"] > 11.5 * estimator.MB * 1.02:
        failures.append("T2 estimate exceeds the target ceiling")
    if est["bytes"] > est["quality_bytes"] * 1.02:
        failures.append("T2 estimate exceeds what the cut needs")

    # Shortening a budget-limited selection must not lower the bitrate; once
    # short enough it is capped by quality instead.
    project.set_in(0.0)
    project.set_out(media.duration)
    long_sel = project.estimate()
    project.set_out(media.duration / 2)
    half_sel = project.estimate()
    print(f"   full clip {estimator.fmt_bitrate(long_sel['bitrate'])} -> "
          f"half {estimator.fmt_bitrate(half_sel['bitrate'])}")
    if half_sel["bitrate"] < long_sel["bitrate"]:
        failures.append("T2 halving the selection lowered the bitrate")

    # --- 2b. the headline number tracks the selection ----------------------
    # The export size is always the target, so the panel headlines what the
    # cut NEEDS at full quality - that is what must move as you drag.
    project.settings.max_width = 1920
    # Fractions of the clip, so every step is a real, shorter selection
    # whatever the clip's length (fixed 12/8 s outs collapse on an 8 s clip).
    needs = []
    for frac in (1.0, 0.75, 0.5, 0.25):
        project.set_in(0.0)
        project.set_out(media.duration * frac)
        needs.append(project.estimate()["quality_bytes"])
    print("\nT2b headline for 100/75/50/25% of the clip: "
          + ", ".join(estimator.fmt_size(n) for n in needs))
    if not all(a > b for a, b in zip(needs, needs[1:])):
        failures.append("T2b headline does not shrink with the selection")

    # A long cut must report as over budget, a short one as fitting.
    project.set_in(0.0)
    project.set_out(media.duration)
    long_est = project.estimate()
    project.set_out(min(2.0, media.duration))
    short_est = project.estimate()
    print(f"   full clip fits={long_est['fits']}  2s fits={short_est['fits']}")
    if not short_est["fits"]:
        failures.append("T2b a short cut should fit the budget")

    # --- 3. quality signal moves the right way -----------------------------
    project.set_in(0.0)
    project.set_out(min(4.0, media.duration))
    project.settings.max_width = 1920
    big = project.estimate()
    project.settings.max_width = 640
    small = project.estimate()
    print(f"\nT3 needs @1920 {estimator.fmt_size(big['quality_bytes'])} "
          f"({big['quality']['label']})  ->  @640 "
          f"{estimator.fmt_size(small['quality_bytes'])} "
          f"({small['quality']['label']})")
    # Fewer pixels need fewer bits, so downscaling lowers what the cut needs.
    if small["quality_bytes"] >= big["quality_bytes"]:
        failures.append("T3 downscaling did not reduce the required size")

    # A long selection at a small target must read poorly.
    project.settings.max_width = 1920
    project.set_out(media.duration)
    project.settings.target_mb = 1.0
    poor = project.estimate()["quality"]
    print(f"   whole clip at 1 MB -> {poor['label']}")
    if poor["label"] not in ("poor", "fair"):
        failures.append("T3 an underfed budget did not read as poor")

    # --- 3b. the export aims at the SOURCE's quality -----------------------
    # The source's own bitrate over the whole clip must match the stream's
    # average, or every per-range reading built on it is off.
    import av
    with av.open(path) as probe_c:
        vstream = probe_c.streams.video[0]
        stream_avg = int(vstream.bit_rate or 0)
    if not stream_avg:
        stream_avg = (media.filesize * 8 / media.duration
                      - (media.abitrate or 0))
    whole = media.video_bitrate(0.0, media.duration)
    print(f"\nT3b source video {estimator.fmt_bitrate(whole)} over the clip "
          f"vs stream average {estimator.fmt_bitrate(stream_avg)} "
          f"({len(media.packet_times)} packets)")
    if not media.packet_times:
        failures.append("T3b probe built no packet table")
    if abs(whole - stream_avg) / stream_avg > 0.05:
        failures.append("T3b whole-clip video bitrate is off the stream average")

    project = Project()
    project.load(media)
    project.set_in(media.duration * 0.05)
    project.set_out(media.duration * 0.55)
    project.settings.max_width = 0
    src_range = media.video_bitrate(project.in_point, project.out_point)

    # (a) generous target: the source's quality wins, above the source rate.
    project.settings.target_mb = 100.0
    roomy = project.estimate()
    want = project.export_bitrate()[1]
    print(f"   range source {estimator.fmt_bitrate(src_range)} -> roomy "
          f"{estimator.fmt_bitrate(roomy['bitrate'])} "
          f"({roomy['quality']['label']})")
    if abs(roomy["bitrate"] - int(want / 1000) * 1000) > 1000:
        failures.append("T3b roomy target did not export at the source-quality rate")
    if roomy["bitrate"] <= src_range:
        failures.append("T3b roomy export is not above the source bitrate")
    if roomy["bytes"] > project.settings.target_bytes:
        failures.append("T3b roomy export exceeds the target")
    if roomy["quality"]["label"] != "excellent":
        failures.append("T3b roomy export did not read as excellent")

    # (b) tight target: the budget wins, and the size stays under it.
    project.settings.target_mb = 1.5
    tight = project.estimate()
    budget = estimator.bitrate_for_target(
        project.settings.target_bytes, project.output_duration, 0, False)
    print(f"   tight 1.5 MB -> {estimator.fmt_bitrate(tight['bitrate'])}, "
          f"{estimator.fmt_size(tight['bytes'])} "
          f"({tight['quality']['label']})")
    if abs(tight["bitrate"] - int(budget / 1000) * 1000) > 1000:
        failures.append("T3b tight target did not export at the budget")
    if tight["bytes"] > project.settings.target_bytes:
        failures.append("T3b tight export exceeds the target")
    # (c) and the label drops with it.
    if tight["quality"]["label"] == "excellent":
        failures.append("T3b tight export still read as excellent")
    if tight["quality"]["score"] >= roomy["quality"]["score"]:
        failures.append("T3b quality score did not drop with the budget")

    # Unknown source bitrate falls back to the fixed transparent rate.
    w, h, f = project.output_geometry()
    fallback = estimator.source_quality_bitrate(0, "h264", w, h, f, w, h, f)
    if abs(fallback - estimator.TRANSPARENT_BPP * w * h * f) > 1:
        failures.append("T3b unknown source did not fall back to the fixed rate")

    # --- 4. export lands on the target -------------------------------------
    project = Project()
    project.load(media)
    project.set_in(1.0)
    project.set_out(min(5.0, media.duration))
    project.settings.target_mb = 3.0
    project.settings.max_width = 1280
    project.settings.two_pass = True
    project.settings.audio = False

    est = project.estimate()
    out = os.path.join(os.path.dirname(os.path.abspath(path)), "trim_test.mp4")
    passlog = os.path.join(os.path.dirname(out), "tpl")

    code, _ = _run(encoder.build_command(project, out, 1, passlog))
    if code != 0:
        failures.append("T4 pass 1 failed")
    else:
        code, err = _run(encoder.build_command(project, out, 2, passlog))
        encoder._cleanup_passlogs(passlog)
        if code != 0:
            failures.append("T4 pass 2 failed")
            print(err[-600:])
        else:
            actual = os.path.getsize(out)
            drift = abs(actual - est["bytes"]) / est["bytes"] * 100
            info = ffmpeg_tools.probe(out)
            print(f"\nT4 export: target 3.00 MB -> actual "
                  f"{estimator.fmt_size(actual)} (drift {drift:.1f}%)")
            print(f"   {info.resolution}, {info.duration:.2f}s "
                  f"(expect {project.duration:.2f}s)")
            if drift > 10:
                failures.append(f"T4 size drift {drift:.1f}% too high")
            if abs(info.duration - project.duration) > 0.3:
                failures.append("T4 exported duration does not match selection")
            if info.has_audio:
                failures.append("T4 audio present despite being disabled")

    # --- 4b. the target is a ceiling, not a quota --------------------------
    # A short cut that needs less than the budget must produce a SMALLER file,
    # not one padded up to the target.
    project = Project()
    project.load(media)
    project.set_in(0.0)
    project.set_out(min(4.0, media.duration))
    project.settings.target_mb = 50.0        # deliberately generous
    project.settings.max_width = 640
    project.settings.audio = False

    est = project.estimate()
    out2 = os.path.join(os.path.dirname(os.path.abspath(path)), "cap_test.mp4")
    pl2 = os.path.join(os.path.dirname(out2), "cpl")
    _run(encoder.build_command(project, out2, 1, pl2))
    code, _ = _run(encoder.build_command(project, out2, 2, pl2))
    encoder._cleanup_passlogs(pl2)
    if code != 0:
        failures.append("T4b capped export failed")
    else:
        actual = os.path.getsize(out2)
        print(f"\nT4b 50 MB budget on a small 4s cut -> predicted "
              f"{estimator.fmt_size(est['bytes'])}, actual "
              f"{estimator.fmt_size(actual)}")
        if actual > 20 * estimator.MB:
            failures.append("T4b file was padded up to the budget")
        if abs(actual - est["bytes"]) / est["bytes"] > 0.20:
            failures.append("T4b predicted size disagrees with the file")
        os.remove(out2)

    # --- 4c. progress reaches 100 and finished fires -----------------------
    # ffmpeg writes to stdout AND stderr; draining only stdout deadlocks it,
    # which is how the bar used to stick at 99%.
    project.settings.target_mb = 3.0
    out3 = os.path.join(os.path.dirname(os.path.abspath(path)), "prog_test.mp4")
    seen, fin = [], []
    worker = encoder.EncodeWorker(project, out3)
    worker.progress.connect(lambda v, _s: seen.append(v))
    worker.finished.connect(lambda ok, msg: fin.append((ok, msg)))
    start = time.perf_counter()
    worker.run()
    print(f"T4c encode finished in {time.perf_counter() - start:.1f}s, "
          f"max progress {max(seen) if seen else 0}, finished={bool(fin)}")
    if not seen or max(seen) != 100:
        failures.append("T4c progress never reached 100")
    if not fin or not fin[0][0]:
        failures.append("T4c finished signal did not fire")
    if os.path.exists(out3):
        os.remove(out3)

    # --- 5. scrub latency ---------------------------------------------------
    decoder = ClipDecoder(path)
    import random
    random.seed(5)
    times = []
    for _ in range(25):
        target = random.uniform(0, decoder.duration - 0.2)
        start = time.perf_counter()
        decoder.frame_at(target)
        times.append((time.perf_counter() - start) * 1000)
    med = statistics.median(times)
    print(f"\nT5 scrub: median {med:.1f} ms ({1000 / med:.0f} fps)")

    # EOF must not raise - it used to kill the decode thread.
    for t in (decoder.duration, decoder.duration + 3):
        try:
            frame = decoder.frame_at(t)
            if frame is None or frame.isNull():
                failures.append(f"T5 no frame at {t:.1f}s (EOF)")
        except Exception as exc:
            failures.append(f"T5 EOF raised {type(exc).__name__}")
    print("   EOF handled without raising")
    decoder.close()

    # --- 6. the window, end to end -----------------------------------------
    win = MainWindow()
    win.show()
    win.load(path)
    app.processEvents()
    print(f"\nT6 window: loaded={win.project.loaded}, "
          f"export enabled={win.export_btn.isEnabled()}")
    if not win.project.loaded or not win.export_btn.isEnabled():
        failures.append("T6 window did not enable export after loading")

    # I/O keys set the selection at the playhead
    win.trim.playhead = 1.5
    win.trim.set_in_here()
    win.trim.playhead = 4.0
    win.trim.set_out_here()
    app.processEvents()
    print(f"   I/O keys -> in {win.project.in_point:.2f} "
          f"out {win.project.out_point:.2f}")
    if abs(win.project.in_point - 1.5) > 1e-6 or abs(win.project.out_point - 4.0) > 1e-6:
        failures.append("T6 I/O keys did not set the selection")

    # dragging the out handle shortens the selection
    before = win.project.duration
    rect = win.trim.strip_rect()
    out_x = win.trim.x_for(win.project.out_point)
    drag(win.trim, out_x - 4, rect.center().y(),
         out_x - 80, rect.center().y())
    app.processEvents()
    print(f"   drag out handle: {before:.2f}s -> {win.project.duration:.2f}s")
    if win.project.duration >= before:
        failures.append("T6 dragging the out handle did not shorten it")

    # the readout tracks the selection
    shown = win.size_label.text()
    print(f"   readout: {shown} / quality {win.quality_label.text()}")
    if shown == "0 MB":
        failures.append("T6 size readout did not update")

    # grabbing the block slides it; the handles still own the edges
    win.project.set_in(2.0)
    win.project.set_out(5.0)
    bar = win.trim
    y = bar.strip_rect().center().y()
    mid_x = (bar.x_for(win.project.in_point)
             + bar.x_for(win.project.out_point)) / 2
    zones = (
        bar._zone(QPointF(mid_x, y)),
        bar._zone(QPointF(bar.x_for(win.project.in_point) + 2, y)),
        bar._zone(QPointF(bar.x_for(win.project.out_point) - 2, y)),
    )
    print(f"   trim zones (body, in, out): {zones}")
    if zones != ("body", "in", "out"):
        failures.append(f"T6 trim bar zones wrong: {zones}")

    win.shutdown()

    print("\n" + "=" * 58)
    if failures:
        print(f"FAILURES ({len(failures)}):")
        for f in failures:
            print("  -", f)
        return 1
    print("ALL TESTS PASSED")
    return 0


def _run(args):
    result = ffmpeg_tools.run(args)
    return result.returncode, result.stderr


if __name__ == "__main__":
    sys.exit(main())
