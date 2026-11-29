"""Compare an estimated score (MusicXML or MIDI) against a reference.

Why: note-F1 on the transcribed MIDI says nothing about whether the *score* is
right (onsets, written durations, hands/staff, ties, tuplets). This tool gives a
differential diagnosis per stage:

    python tools/score_diff.py --ref testcases/case01/reference.mid \
                               --est testcases/case01/input.mid        # AMT stage
    python tools/score_diff.py --ref testcases/case01/reference.musicxml \
                               --est testcases/case01/input.musicxml   # notation stage

Both files may be .mid / .midi or .musicxml / .xml, and formats may be mixed.
Everything is compared in **seconds** (each file's own tempo is used for the
QL -> s conversion), so the AMT's half/double-tempo errors and the notation
stage's uniform-tempo grid do not distort the comparison.

Metrics
-------
* notes / matched : how many notes exist, how many pair up (same pitch, onset
                    within --tol seconds, greedy nearest)
* missing / extra : ref notes with no counterpart / est notes with no counterpart
* onset err       : onset delta of matched notes (median, % within one 32nd)
* dur err         : written-duration delta of matched notes (median, % exact)
* part err        : matched notes whose part/staff label differs (hand split)
* per-measure     : missing/extra/part errors bucketed by reference measure
* notation        : measure fullness, ties, tuplets, hidden rests, pedal, beams
                    (estimated file only, MusicXML only)

A global onset offset is searched automatically (a pickup measure shift or a
different leading-rest convention otherwise makes two identical scores look
unrelated); pass --no-align to disable.

Exit code is 0 unless the files cannot be read; the numbers are for humans and
for before/after comparison, not for CI thresholds.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter, defaultdict
from typing import Iterable

import numpy as np


# --------------------------------------------------------------------------
# loading (seconds, pitch, part index, file tempo)
# --------------------------------------------------------------------------
def load_notes(path: str):
    """Return (notes, bpm) where notes = [(onset_s, dur_s, pitch, part_idx)]."""
    low = path.lower()
    if low.endswith((".mid", ".midi")):
        return _load_midi(path)
    return _load_musicxml(path)


def _load_midi(path: str):
    import pretty_midi

    pm = pretty_midi.PrettyMIDI(path)
    tempi = pm.get_tempo_changes()
    bpm = float(tempi[1][0]) if len(tempi[1]) else 120.0
    out = []
    for pi, inst in enumerate(pm.instruments):
        for n in inst.notes:
            out.append((float(n.start), float(n.end - n.start), int(n.pitch), pi))
    return out, bpm


def _load_musicxml(path: str):
    from music21 import chord, converter, note, tempo

    score = converter.parse(path)
    bpm = 120.0
    mms = score.parts[0].flatten().getElementsByClass(tempo.MetronomeMark) \
        if score.parts else []
    if mms:
        bpm = float(mms[0].number or 120.0)
    ql2s = 60.0 / bpm
    out = []
    for pi, part in enumerate(score.parts):
        for el in part.flatten().getElementsByClass([note.Note, chord.Chord]):
            onset = float(el.offset) * ql2s
            dur = float(el.duration.quarterLength) * ql2s
            pitches = [el.pitch.midi] if isinstance(el, note.Note) else \
                      [p.midi for p in el.pitches]
            for p in pitches:
                out.append((onset, dur, int(p), pi))
    return out, bpm


# --------------------------------------------------------------------------
# matching
# --------------------------------------------------------------------------
def match(ref, est, tol=0.08):
    """Greedy nearest-onset match within each pitch. Returns (pairs, missing, extra)."""
    by_pitch = defaultdict(list)
    for i, (on, _du, p, _part) in enumerate(est):
        by_pitch[p].append(i)
    for v in by_pitch.values():
        v.sort(key=lambda i: est[i][0])

    used = np.zeros(len(est), dtype=bool)
    pairs, missing = [], []
    for ri, (ron, _rdu, rp, _rpart) in enumerate(ref):
        best, best_d = None, tol + 1e-9
        for ei in by_pitch.get(rp, ()):
            if used[ei]:
                continue
            d = abs(est[ei][0] - ron)
            if d < best_d:
                best, best_d = ei, d
            elif est[ei][0] > ron + tol:
                break
        if best is None:
            missing.append(ri)
        else:
            used[best] = True
            pairs.append((ri, best))
    extra = [i for i in range(len(est)) if not used[i]]
    return pairs, missing, extra


def align_offset(ref, est, tol=0.08, top_k=10):
    """Best global onset shift (s) for ``est`` against ``ref``; returns (shift, hits).

    ``votes`` records ``est_onset - ref_onset`` (how far ahead the estimate is),
    so the shift to try is its *negative* -- adding the vote would double the
    error instead of cancelling it.
    """
    votes = Counter()
    by_pitch = defaultdict(list)
    for on, _du, p, _part in est:
        by_pitch[p].append(on)
    for on, _du, p, _part in ref:
        for eon in by_pitch.get(p, ()):
            votes[round(eon - on, 3)] += 1
    if not votes:
        return 0.0, 0.0
    best_d, best_hits = 0.0, -1
    for v, _n in votes.most_common(top_k):
        d = -float(v)
        shifted = [(on + d, du, p, part) for on, du, p, part in est]
        pairs, _mi, _ex = match(ref, shifted, tol)
        if len(pairs) > best_hits:
            best_d, best_hits = d, len(pairs)
    return best_d, float(best_hits) / max(len(ref), 1)


def shift(est, d):
    return [(on + d, du, p, part) for on, du, p, part in est]


# --------------------------------------------------------------------------
# reporting
# --------------------------------------------------------------------------
def _pct(a, b):
    return 100.0 * a / b if b else 0.0


def _med(x):
    return float(np.median(x)) if len(x) else 0.0


def report(ref, est, gold_dur, tol=0.08, ignore_part=False):
    pairs, missing, extra = match(ref, est, tol)
    r = {
        "ref_notes": len(ref),
        "est_notes": len(est),
        "matched": len(pairs),
        "missing": len(missing),
        "extra": len(extra),
    }
    r["recall_pct"] = _pct(len(pairs), len(ref))
    r["precision_pct"] = _pct(len(pairs), len(est))

    onset_err = [abs(est[ei][0] - ref[ri][0]) for ri, ei in pairs]
    dur_err = [abs(est[ei][1] - ref[ri][1]) for ri, ei in pairs]
    r["onset_exact_pct"] = _pct(sum(e < 1e-3 for e in onset_err), len(pairs))
    r["onset_within_32nd_pct"] = _pct(sum(e < gold_dur / 8.0 for e in onset_err), len(pairs))
    r["onset_err_med_ms"] = 1000.0 * _med(onset_err)
    r["dur_err_med_ms"] = 1000.0 * _med(dur_err)
    r["dur_exact_pct"] = _pct(sum(e < 1e-3 for e in dur_err), len(pairs))

    part_err = [(ri, ei) for ri, ei in pairs if ref[ri][3] != est[ei][3]]
    r["part_mismatch"] = 0 if ignore_part else len(part_err)
    if not ignore_part:
        r["part_accuracy_pct"] = _pct(len(pairs) - len(part_err), len(pairs))

    r["_pairs"], r["_missing"], r["_extra"] = pairs, missing, extra
    r["_part_err"] = part_err
    return r


def per_measure(ref, est, r, measure_sec, top=12):
    """Bucket missing/extra/part errors by the reference note's measure (1-based)."""
    rows = defaultdict(Counter)
    for ri in r["_missing"]:
        rows[int(ref[ri][0] // measure_sec) + 1]["missing"] += 1
    for ei in r["_extra"]:
        rows[int(est[ei][0] // measure_sec) + 1]["extra"] += 1
    for ri, _ei in r["_part_err"]:
        rows[int(ref[ri][0] // measure_sec) + 1]["part"] += 1
    return sorted(rows.items(), key=lambda kv: -sum(kv[1].values()))[:top]


def notation_stats(path: str):
    """Cheap engraving sanity numbers for a MusicXML file."""
    from music21 import converter

    s = converter.parse(path)
    overfull = 0
    measures = 0
    for part in s.parts:
        for m in part.getElementsByClass("Measure"):
            measures += 1
            if m.duration.quarterLength and m.highestTime > m.duration.quarterLength + 1e-6:
                overfull += 1
    text = open(path, encoding="utf-8").read()
    return {
        "measures": measures,
        "overfull": overfull,
        "ties": text.count("<tie "),
        "tuplets": text.count("<time-modification>"),
        "hidden_rests": text.count('print-object="no"'),
        "pedal_marks": text.count("<pedal "),
        "beam_groups": text.count("<beam "),
        "slurs": text.count("<slur "),
        # <staccato/> and <staccatissimo/> differ after "staccat", so count both
        "staccato": text.count("staccat"),
        "dynamics": text.count("<dynamics"),
    }


# --------------------------------------------------------------------------
def main(argv: Iterable[str] | None = None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ref", required=True, help="reference .mid or .musicxml")
    ap.add_argument("--est", required=True, help="estimated .mid or .musicxml")
    ap.add_argument("--tol", type=float, default=0.08,
                    help="onset match tolerance in seconds (default 0.08)")
    ap.add_argument("--measure-ql", type=float, default=3.0,
                    help="measure length in quarter lengths (default 3.0 = 3/4)")
    ap.add_argument("--ignore-part", action="store_true",
                    help="do not score hand/staff agreement (e.g. AMT MIDI has 1 track)")
    ap.add_argument("--no-align", action="store_true",
                    help="skip the global onset-offset search")
    ap.add_argument("--top", type=int, default=12, help="show N worst measures")
    a = ap.parse_args(list(argv) if argv is not None else None)

    ref, ref_bpm = load_notes(a.ref)
    est, est_bpm = load_notes(a.est)
    if not ref or not est:
        print(f"no notes parsed: ref={len(ref)} est={len(est)}", file=sys.stderr)
        return 2
    measure_sec = a.measure_ql * 60.0 / ref_bpm
    gold_dur = 60.0 / ref_bpm

    offset = 0.0
    if not a.no_align:
        d, _frac = align_offset(ref, est, tol=a.tol)
        if d != 0.0:
            offset, est = d, shift(est, d)

    r = report(ref, est, gold_dur, tol=a.tol, ignore_part=a.ignore_part)
    print(f"ref: {a.ref}  ({ref_bpm:.1f} bpm)\nest: {a.est}  ({est_bpm:.1f} bpm)")
    if offset:
        print(f"  (est shifted by {offset:+.3f} s for alignment)")
    print()
    order = ["ref_notes", "est_notes", "matched", "missing", "extra",
             "recall_pct", "precision_pct", "onset_exact_pct",
             "onset_within_32nd_pct", "onset_err_med_ms", "dur_err_med_ms",
             "dur_exact_pct", "part_mismatch", "part_accuracy_pct"]
    for k in order:
        if k in r:
            v = r[k]
            print(f"  {k:<24} {v:.2f}" if isinstance(v, float) else f"  {k:<24} {v}")

    rows = per_measure(ref, est, r, measure_sec, top=a.top)
    if rows:
        print("\n  worst measures (1-based):")
        for mi, c in rows:
            print(f"    m{mi:<4} " + "  ".join(f"{k}={v}" for k, v in sorted(c.items())))

    if a.est.lower().endswith((".musicxml", ".xml")):
        print("\n  notation stats (est):", notation_stats(a.est))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
