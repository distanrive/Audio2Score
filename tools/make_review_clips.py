"""Cut short audio snippets around every disputed spot between two scores.

Reference scores are often human-made and can themselves be wrong, so a
"difference" is only a *candidate* error. This tool dumps, for each difference,
the 2.2 s of audio around it plus a manifest, so the notes can be adjudicated by
ear in a couple of minutes instead of trusting either side.

    python tools/make_review_clips.py \
        --ref testcases/case01/reference.musicxml \
        --est testcases/case01/input.musicxml \
        --audio testcases/case01/input.wav \
        --out review/case01 --measure-ql 3

Writes ``<out>/NN_<kind>_<measure-beat>_<note>.wav`` and ``<out>/manifest.json``.
Note that hand/staff differences are *not* audio-adjudicable (they are a
notation choice, not an acoustic fact), so they are listed in the manifest but
not given a clip.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tools.score_diff import load_notes, match  # noqa: E402


def name_of(midi: int) -> str:
    from music21 import pitch

    return pitch.Pitch(midi=int(midi)).nameWithOctave


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--ref", required=True)
    ap.add_argument("--est", required=True)
    ap.add_argument("--audio", required=True)
    ap.add_argument("--out", default="review/out")
    ap.add_argument("--measure-ql", type=float, default=3.0)
    ap.add_argument("--tol", type=float, default=0.08)
    ap.add_argument("--pre", type=float, default=0.6, help="seconds before the note")
    ap.add_argument("--post", type=float, default=1.6, help="seconds after the note")
    ap.add_argument("--max-dur-items", type=int, default=8)
    a = ap.parse_args(list(argv) if argv is not None else None)

    ref, ref_bpm = load_notes(a.ref)
    est, _est_bpm = load_notes(a.est)
    beat_sec = a.measure_ql * 60.0 / ref_bpm
    measure_sec = a.measure_ql * beat_sec / a.measure_ql * a.measure_ql  # == beat*measure_ql
    measure_sec = a.measure_ql * 60.0 / ref_bpm
    beat_one = measure_sec / a.measure_ql

    def loc(t: float) -> str:
        m = int(t // measure_sec) + 1
        b = (t % measure_sec) / beat_one + 1
        return f"m{m}-b{b:.2f}"

    pairs, missing, extra = match(ref, est, a.tol)

    items = []
    for i in missing:
        items.append(("AMT-missing", ref[i][0], name_of(ref[i][2]),
                      f"参考谱有 {ref[i][1]:.2f}s，我们没写"))
    for i in extra:
        items.append(("AMT-extra", est[i][0], name_of(est[i][2]),
                      f"我们写了 {est[i][1]:.2f}s，参考谱没有"))
    dur = sorted(((abs(est[e][1] - ref[r][1]), r, e) for r, e in pairs), reverse=True)
    for _d, r, e in dur[: a.max_dur_items]:
        items.append(("duration", ref[r][0], name_of(ref[r][2]),
                      f"参考 {ref[r][1]:.2f}s / 我们 {est[e][1]:.2f}s"))

    import soundfile as sf

    y, sr = sf.read(a.audio, dtype="float32")
    if getattr(y, "ndim", 1) > 1:
        y = y.mean(axis=1)
    if sr != 44100:
        import librosa

        y = librosa.resample(y, orig_sr=sr, target_sr=44100)
        sr = 44100

    os.makedirs(a.out, exist_ok=True)
    rows = []
    for k, (kind, t, note, desc) in enumerate(items, 1):
        lo = max(0.0, t - a.pre)
        hi = min(len(y) / sr, t + a.post)
        fn = os.path.join(a.out, f"{k:02d}_{kind}_{loc(t)}_{note.replace('#', 's')}.wav")
        sf.write(fn, y[int(lo * sr):int(hi * sr)], sr)
        rows.append({"n": k, "kind": kind, "measure_beat": loc(t), "note": note,
                     "detail": desc, "audio": fn.replace("\\", "/"),
                     "t_sec": round(float(t), 2)})

    # hand/staff differences: listed, no clip (no acoustic answer)
    hands = [{"measure_beat": loc(ref[r][0]), "note": name_of(ref[r][2]),
              "reference_part": ref[r][3] + 1, "our_part": est[e][3] + 1}
             for r, e in pairs if ref[r][3] != est[e][3]]
    json.dump({"clips": rows, "hand_diffs": hands},
              open(os.path.join(a.out, "manifest.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    for r in rows:
        print(r["n"], r["kind"], r["measure_beat"], r["note"], "|", r["detail"])
    print(f"\n{len(rows)} clips + {len(hands)} hand diffs -> {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
