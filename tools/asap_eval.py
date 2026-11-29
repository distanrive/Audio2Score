"""Evaluate the notation stage against real engraved scores from (n)ASAP.

Two modes (see docs/accuracy-roadmap.md T1-T3):

* ``--mode quick``  -- a fixed set of 8 pieces covering 4/4, 3/4, 2/2, 3/8+pickup,
  6/8, 9/8, 12/16 and one long piece. Runs in under a minute. Use while editing
  code: it prints every metric next to its delta against the baseline.
* ``--mode full``   -- every usable piece (skips meter changes, non-2-part
  scores and very long pieces; the skip list is printed). This is the version
  check: run it before committing and diff the CSV against the previous run.

Baseline / regression gate: ``--save-baseline`` writes ``<out>/baseline.json``;
later runs load it automatically and warn when
  * an aggregate metric drops more than ``--tolerance`` (default 1.0 pp), or
  * a single piece drops more than ``--piece-tolerance`` (default 3.0 pp), or
  * a piece that had 0 overfull measures now has some.
Exit code is 1 when the gate trips, so it can be wired into CI.

What is *given* from the reference (meter info only, never notes): time
signature, key signature, pickup length. Everything else -- note onsets,
durations, ties, staff assignment -- is our prediction.

    python tools/asap_eval.py --asap D:\\python_file\\asap-dataset --mode quick
    python tools/asap_eval.py --asap D:\\python_file\\asap-dataset --mode full --save-baseline

License: (n)ASAP is CC BY-NC-SA 4.0 -- evaluation only, do not redistribute.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tools.score_diff import (align_offset, load_notes, notation_stats,  # noqa: E402
                              report, shift)

# pretty_midi warns about tempo/key events on non-first tracks; harmless here and
# it would otherwise turn the process exit code into a "failure" on Windows.
import warnings  # noqa: E402
warnings.filterwarnings("ignore")

# T1: fixed quick set -- one per meter/structure, sizes 600-2600 notes.
QUICK = [
    "Bach/Prelude/bwv_866",   # 4/4 638   baseline
    "Bach/Prelude/bwv_862",   # 3/4 695   simple triple
    "Bach/Fugue/bwv_876",     # 2/2 750   denominator != 4
    "Bach/Fugue/bwv_856",     # 3/8 794   pickup measure
    "Bach/Prelude/bwv_863",   # 6/8 611   compound
    "Bach/Prelude/bwv_865",   # 9/8 648   compound 9
    "Bach/Fugue/bwv_873",     # 12/16 1465 complex denominator
    "Bach/Fugue/bwv_865",     # 4/4 2548  long piece
]
METRICS = ("recall_pct", "precision_pct", "dur_exact_pct", "hand_acc_pct")


def piece_meta(xml_path):
    """Return (numerator, denominator, sharps, pickup_ql, n_measures) or None."""
    from music21 import converter, key, meter

    s = converter.parse(xml_path)
    if len(s.parts) != 2:
        return None
    flat = s.parts[0].flatten()
    ts = flat.getElementsByClass(meter.TimeSignature)
    ks = flat.getElementsByClass(key.KeySignature)
    if not ts or not ks:
        return None
    num, den = ts[0].numerator, ts[0].denominator
    measure_ql = num * 4.0 / den
    measures = s.parts[0].getElementsByClass("Measure")
    if not measures:
        return None
    pickup = 0.0
    d = float(measures[0].duration.quarterLength or 0.0)
    if d and d < measure_ql - 1e-6:
        pickup = d
    return num, den, int(ks[0].sharps), pickup, len(measures)


def _multi_meter(xml_path) -> bool:
    """True if the reference changes time signature within the piece."""
    from music21 import converter, meter

    s = converter.parse(xml_path)
    tss = {(t.numerator, t.denominator)
           for t in s.parts[0].flatten().getElementsByClass(meter.TimeSignature)}
    return len(tss) > 1


def single_tempo(midi_path):
    import pretty_midi

    pm = pretty_midi.PrettyMIDI(midi_path)
    tempi = pm.get_tempo_changes()
    if len(tempi[1]) == 0:
        return None, None
    return pm, float(tempi[1][0])


def evaluate_one(asap, row, out_dir, max_notes):
    """Run one piece; returns (result_dict, None) or (None, skip_reason)."""
    from audio2score.notation import midi_to_musicxml

    xml = os.path.join(asap, row["xml_score"])
    mid = os.path.join(asap, row["midi_score"])
    if not (os.path.exists(xml) and os.path.exists(mid)):
        return None, "missing files"
    # cheap early skip: parsing a 4000-note score costs more than the whole run
    try:
        with open(xml, encoding="utf-8", errors="replace") as fh:
            if fh.read().count("<note") > max_notes * 1.15:
                return None, f"more than {max_notes} notes"
    except OSError:
        return None, "unreadable"
    meta = piece_meta(xml)
    if meta is None:
        return None, "not a 2-part piano score"
    num, den, sharps, pickup, n_meas = meta
    if _multi_meter(xml):
        return None, "meter change"
    pm, bpm = single_tempo(mid)
    if bpm is None:
        return None, "no tempo"
    if len(pm.get_tempo_changes()[1]) != 1:
        return None, "tempo changes"
    ql_sec = 60.0 / bpm
    measure_sec = (num * 4.0 / den) * ql_sec
    end = pm.get_end_time()
    k0 = int(np.floor((end - pickup * ql_sec) / measure_sec)) + 2
    db = pickup * ql_sec + np.arange(max(k0, 2)) * measure_sec
    out_xml = os.path.join(out_dir, row["folder"].replace("/", "_") + ".musicxml")
    midi_to_musicxml(mid, out_xml, tempo=bpm, time_sig=f"{num}/{den}",
                     key_spec=sharps, downbeats=db, beats_per_bar=num)
    ref, _ = load_notes(xml)
    est, _ = load_notes(out_xml)
    if not ref or not est:
        return None, "unparsable"
    if len(ref) > max_notes:
        return None, f"{len(ref)} notes > max"
    d, _frac = align_offset(ref, est, tol=0.08)
    if d:
        est = shift(est, d)
    rep = report(ref, est, ql_sec, tol=0.08)
    ns = notation_stats(out_xml)
    return {
        "folder": row["folder"], "measures": n_meas, "pickup_ql": round(pickup, 2),
        "ts": f"{num}/{den}", "ref_notes": rep["ref_notes"],
        "est_notes": rep["est_notes"], "recall_pct": round(rep["recall_pct"], 1),
        "precision_pct": round(rep["precision_pct"], 1),
        "dur_exact_pct": round(rep["dur_exact_pct"], 1),
        "hand_acc_pct": round(rep.get("part_accuracy_pct", 0.0), 1),
        "overfull": ns["overfull"], "hidden_rests": ns["hidden_rests"],
        "ties": ns["ties"], "tuplets": ns["tuplets"],
        "slurs": ns["slurs"], "staccato": ns["staccato"],
    }, None


def load_baseline(path):
    if not path or not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--asap", required=True, help="path to the asap-dataset clone")
    ap.add_argument("--mode", choices=("quick", "full"), default="quick")
    ap.add_argument("--limit", type=int, default=0, help="cap pieces (0 = no cap)")
    ap.add_argument("--out", default="review/asap")
    ap.add_argument("--max-notes", type=int, default=4000)
    ap.add_argument("--baseline", default=None,
                    help="baseline JSON (default: <out>/baseline.json if present)")
    ap.add_argument("--save-baseline", action="store_true")
    ap.add_argument("--tolerance", type=float, default=1.0,
                    help="aggregate drop that trips the gate, in pp")
    ap.add_argument("--piece-tolerance", type=float, default=3.0,
                    help="per-piece drop that trips the gate, in pp")
    a = ap.parse_args(list(argv) if argv is not None else None)

    os.makedirs(a.out, exist_ok=True)
    rows = list(csv.DictReader(open(os.path.join(a.asap, "metadata.csv"), encoding="utf-8")))
    by_folder = {}
    for r in rows:                      # metadata.csv has one row per performance
        by_folder.setdefault(r["folder"], r)
    if a.mode == "quick":
        selected = [by_folder[f] for f in QUICK if f in by_folder]
        missing = [f for f in QUICK if f not in by_folder]
        if missing:
            print("missing quick pieces:", ", ".join(missing))
    else:
        selected = list(by_folder.values())
        if a.limit:
            selected = selected[: a.limit]

    t0 = time.time()
    results, skipped, errors = [], [], []
    for r in selected:
        try:
            res, why = evaluate_one(a.asap, r, a.out, a.max_notes)
        except Exception as e:            # one bad piece must not kill the run
            errors.append((r["folder"], f"{type(e).__name__}: {str(e)[:70]}"))
            continue
        if res is None:
            skipped.append((r["folder"], why))
            continue
        results.append(res)
        print(f"{r['folder']:<42} ref{res['ref_notes']:>5} est{res['est_notes']:>5} "
              f"R{res['recall_pct']:>5.1f} P{res['precision_pct']:>5.1f} "
              f"dur{res['dur_exact_pct']:>5.1f} hand{res['hand_acc_pct']:>5.1f} "
              f"over{res['overfull']:>3}")

    if not results:
        print("no pieces evaluated")
        return 1

    # a piece below this recall is a *structural* failure (repeats, meter
    # changes, anacrusis we cannot express) rather than a notation error; mixing
    # it into the average makes the whole number meaningless
    ok = [x for x in results if x["recall_pct"] >= 50.0]
    bad = [x for x in results if x["recall_pct"] < 50.0]
    agg = {k: float(np.mean([x[k] for x in ok])) for k in METRICS} if ok else \
          {k: 0.0 for k in METRICS}
    # one baseline per mode: quick (8 fixed pieces) and full (the whole corpus)
    # measure different things, so comparing them would always look like a
    # regression
    base_path = a.baseline or os.path.join(a.out, f"baseline_{a.mode}.json")
    base = load_baseline(base_path)
    base_agg = base["aggregate"] if base else None
    base_pieces = {p["folder"]: p for p in base["pieces"]} if base else {}

    print()
    print(f"{a.mode}  {time.strftime('%Y-%m-%d %H:%M')}  {len(results)} pieces  "
          f"({time.time() - t0:.0f}s)   averaged over {len(ok)} "
          f"({len(bad)} structural failures excluded)")
    for k in METRICS:
        line = f"  {k:<16} {agg[k]:6.1f}"
        if base_agg:
            line += f"   d {agg[k] - base_agg[k]:+5.1f}"
        print(line)
    print(f"  {'overfull':<16} {sum(x['overfull'] for x in results):6d}")
    if bad:
        print("  structural: " + ", ".join(f"{x['folder']} {x['recall_pct']:.0f}%"
                                           for x in bad[:8]))

    # ---- regression gate -------------------------------------------------
    # aggregate numbers are only comparable when the two runs cover the same
    # pieces (a --max-notes change alters the set); per-piece deltas always apply
    same_set = bool(base) and ({p["folder"] for p in base.get("pieces", [])}
                               == {x["folder"] for x in results})
    problems = []
    if base_agg and same_set:
        for k in METRICS:
            if agg[k] < base_agg[k] - a.tolerance:
                problems.append(f"aggregate {k} {agg[k]:.1f} < {base_agg[k]:.1f} - {a.tolerance}")
    for x in results:
        b = base_pieces.get(x["folder"])
        if not b:
            continue
        for k in METRICS:
            if x[k] < b[k] - a.piece_tolerance:
                problems.append(f"{x['folder']}: {k} {x[k]:.1f} (was {b[k]:.1f})")
        if b.get("overfull", 0) == 0 and x["overfull"] > 0:
            problems.append(f"{x['folder']}: overfull 0 -> {x['overfull']}")
    if problems:
        print("\nREGRESSION")
        for p in problems[:20]:
            print("  -", p)
    elif base_agg and not same_set:
        print("\naggregate not comparable (piece set changed); per-piece gate passed")
    elif base_agg:
        print("\nno regression vs baseline")

    tag = a.mode if a.mode == "quick" else "full"
    with open(os.path.join(a.out, f"{tag}.json"), "w", encoding="utf-8") as f:
        json.dump({"mode": a.mode, "when": time.strftime("%Y-%m-%d %H:%M"),
                   "aggregate": agg, "pieces": results,
                   "skipped": skipped, "errors": errors}, f, ensure_ascii=False, indent=1)
    with open(os.path.join(a.out, f"{tag}.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(results[0].keys()))
        w.writeheader()
        w.writerows(results)
    if a.save_baseline:
        with open(base_path, "w", encoding="utf-8") as f:
            json.dump({"mode": a.mode, "when": time.strftime("%Y-%m-%d %H:%M"),
                       "aggregate": agg, "pieces": results}, f,
                      ensure_ascii=False, indent=1)
        print(f"\nbaseline saved -> {base_path}")

    if skipped:
        print(f"\nskipped {len(skipped)}: " + ", ".join(f"{f} ({w})" for f, w in skipped[:10]))
    if errors:
        print(f"errors {len(errors)}: " + ", ".join(f"{f} ({w})" for f, w in errors[:5]))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
