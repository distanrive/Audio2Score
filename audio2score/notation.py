"""MIDI -> MusicXML.

v2 (M2 in progress):
  * detected tempo embedded as a MetronomeMark (no more 120 bpm)
  * time signature: auto-detect simple meters (3/4 vs 4/4), manual override for
    irregular meters (e.g. "17/8")
  * key signature: auto-estimate (Krumhansl-Schmuckler) or manual override
  * quantize note on/off to an eighth-note grid (beat-tracked + phase-aligned)
  * pitch-threshold hand split, cross-barline ties + rests, grand staff output

Still TODO:
  * adaptive quantization (tuplets), better hand split, note spelling, pedal marks
"""

import math
import os
import re
from pathlib import Path

import numpy as np
import pretty_midi
from music21 import (articulations, chord, clef, expressions, instrument, key, layout,
                     metadata, meter, note, spanner, stream, tie, tempo as tempo_mark)

from . import tempo as tempo_utils

# Krumhansl-Schmuckler pitch-class profiles for key estimation (tonic at C=0).
_MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
_MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
# pitch-class (C=0 .. B=11) -> music21 key name.
# For the two enharmonic ties (equal sharps/flats) the dict defaults to the *flat*
# spelling, which is the far more common choice in piano music:
#   pc 6 major  = Gb major (6 flats) over F# major (6 sharps)
#   pc 3 minor  = Eb minor (6 flats) over D# minor (6 sharps)
# A local passage in a sharp-key piece can still pick the sharp spelling via
# ``_estimate_key_signature(..., prefer="sharp")``.
_MAJOR_KEY = {0: "C", 1: "Db", 2: "D", 3: "Eb", 4: "E", 5: "F",
              6: "Gb", 7: "G", 8: "Ab", 9: "A", 10: "Bb", 11: "B"}
_MINOR_KEY = {0: "c", 1: "c#", 2: "d", 3: "eb", 4: "e", 5: "f",
              6: "f#", 7: "g", 8: "g#", 9: "a", 10: "bb", 11: "b"}

# A note onset within this many seconds *before* the first downbeat is treated as
# being on the downbeat (AMT + madmom both quantize to ~10 ms frames, so a note
# can land a couple ms early); anything earlier is a real pickup/anacrusis.
_PICKUP_EPS = 0.05


def midi_to_musicxml(midi_path, out_path, *, audio=None, sr=16000, hand_split=60,
                     subdiv=None, tempo=None, time_sig=None, key_spec=None,
                     downbeats=None, beats=None, beats_per_bar=None, hand_split_method="dp",
                     cluster_window=4.0, staccato=True, slurs=True,
                     split_half_bar=True, arpeggio=True, accents=False, dynamics_on=False,
                     ottava=False, clef_changes=False, octave_clef=False):
    """Convert a (transcribed) MIDI file to a grand-staff MusicXML score.

    ``tempo`` (bpm), ``time_sig`` (int => ``N/4``, or ``"N/D"`` e.g. ``"17/8"``)
    and ``key_spec`` (int sharps/flats, or a key name like ``"D"``/``"b"``) are
    detected when omitted; pass them to override.

    ``subdiv`` (2 => eighths, 4 => sixteenths) is auto-detected when omitted:
    sixteenths are used only where the music actually has them.

    ``hand_split_method`` picks the LH/RH split: ``"dp"`` (default) is the
    chord-aware time-varying-register split; ``"cluster"`` is the local k-means
    (same time-varying idea, but the split point per chord is a 2-means cut over
    the pitches of the chords within ``cluster_window`` measures of it).
    """
    pm = pretty_midi.PrettyMIDI(str(midi_path))
    events = [(n.start, n.end, n.pitch, n.velocity)
              for inst in pm.instruments for n in inst.notes]
    if not events:
        raise ValueError(f"No notes found in MIDI: {midi_path}")

    raw_events = events

    onsets = sorted(set(n.start for inst in pm.instruments for n in inst.notes))

    # tempo
    if tempo is None:
        if audio is not None and len(audio) > 0:
            bpm = tempo_utils.estimate_tempo(audio, sr, onsets)
        else:
            bpm = tempo_utils.refine_tempo(onsets, pm.estimate_tempo())
    else:
        bpm = float(tempo)

    # time signature
    numerator, denominator = _parse_time_sig(time_sig) if time_sig is not None \
        else tempo_utils.detect_meter(onsets, bpm)
    # madmom's downbeat tracker is more reliable than onset autocorrelation for
    # the meter numerator; correct octave mis-detections (e.g. 8/4 -> 4/4).
    # Only applies in *auto* mode: an explicit --time-sig (CLI) / 拍号 (GUI) must
    # win over the detected beats-per-bar.
    if time_sig is None and beats_per_bar is not None and 2 <= beats_per_bar <= 12:
        numerator = int(beats_per_bar)

    # compound meter (6/8 etc.): auto-set denominator 8 when onsets subdivide the
    # beat in triplets (best-effort; --time-sig always overrides). Manual override
    # stays reliable for 9/8 / 12/8 where the beat count is ambiguous.
    if time_sig is None and downbeats is not None and len(downbeats) >= 2:
        if tempo_utils.detect_compound(onsets, downbeats, numerator, bpm):
            denominator = 8

    # key signature
    ks = _resolve_key(key_spec) if key_spec is not None \
        else _estimate_key_signature([e[2] for e in raw_events], [e[1] - e[0] for e in raw_events])

    # Beat/downbeat alignment + tempo-drift/rubato re-anchor. Each anchor is
    # mapped to a fixed grid step: with ``beats`` every beat gets its own anchor
    # (so tempo drift *inside* a bar is cancelled too, not just at barlines);
    # without beats we fall back to the downbeats (one anchor per measure).
    beat_len = 60.0 / bpm
    # One *measure* is ``numerator * 4/denominator`` quarter notes -- the
    # denominator is not always 4! Using ``numerator * beat_len`` (== numerator
    # quarters) is right for /4 but halves the measure for 2/2 and doubles it for
    # 6/8, which compresses/stretches the whole piece through ``_warp_to_grid``
    # (found by tools/asap_eval.py on Bach's 2/2 and 12/16 pieces: an entire
    # score came out 2x / 4x too short).
    measure_ql = numerator * 4.0 / denominator
    measure_sec = measure_ql * beat_len
    anchors = None
    step_sec = measure_sec
    if beats is not None and len(beats) >= 4:
        # sanity check: madmom occasionally reports beats at the wrong tempo
        # octave (2x / 0.5x). If the beat count does not match
        # downbeats x beats_per_bar, per-beat anchoring would compress or stretch
        # the whole piece -- fall back to the downbeats instead.
        trust = True
        if downbeats is not None and beats_per_bar and len(downbeats) >= 3:
            expected = (len(downbeats) - 1) * int(beats_per_bar) + 1
            trust = 0.85 * expected <= len(beats) <= 1.15 * expected
        if trust:
            beats = np.asarray(beats, dtype=float)
            # align on the first downbeat so measure 1 beat 1 is still time 0
            if downbeats is not None and len(downbeats) >= 1:
                i0 = int(np.argmin(np.abs(beats - float(downbeats[0]))))
            else:
                i0 = 0
            # ``_warp_to_grid`` already maps db[0] -> time 0 (and compares anchors
            # against the *raw* event times via searchsorted), so keep the anchors
            # in the same time frame as the events. Subtracting beats[i0] here
            # would shift every note by one (partial) beat and fold the anacrusis
            # into the first downbeat.
            anchors = beats[i0:]
            step_sec = (measure_sec / numerator)      # one beat on the output grid
    if anchors is None and downbeats is not None and len(downbeats) >= 2:
        # no usable per-beat anchors (no beats, or the beats trust check failed):
        # fall back to one anchor per measure.
        anchors = np.asarray(downbeats, dtype=float)

    if anchors is not None and len(anchors) >= 2:
        raw_events = _warp_to_grid(raw_events, anchors, step_sec)
        # A pickup (anacrusis) before the first downbeat warps to negative time;
        # shift the whole score forward by whole measures so it sits in a leading
        # measure (downbeats stay on measure boundaries, leading rests fill the
        # gap). A note within _PICKUP_EPS before the downbeat is really *on* it
        # (frame-resolution jitter), so clamp that to 0 instead. A true pickup
        # measure via Measure.paddingLeft could replace this.
        min_start = min(e[0] for e in raw_events)
        if min_start < -_PICKUP_EPS:
            n_lead = math.ceil(-min_start / measure_sec)
            raw_events = [(e[0] + n_lead * measure_sec, e[1] + n_lead * measure_sec,
                           e[2], e[3]) for e in raw_events]
        else:
            raw_events = [(max(0.0, e[0]), max(0.0, e[1]), e[2], e[3])
                          for e in raw_events if e[1] > 0.0]

    # Rolled chords (琶音): AMT emits a fast ascending/descending run (~40-60 ms
    # apart) for a rolled chord. Collapse each run onto its first onset so the
    # hand-split / chord-merge treat it as one chord, and remember which chords
    # should get an ArpeggioMark (see _detect_rolls).
    raw_events, roll_sigs = _detect_rolls(raw_events, beat_len) if arpeggio else (raw_events, set())

    # local key per measure for tonal spelling (modulation-aware). The written key
    # signature stays the global ``ks``; each note is spelled against its own
    # measure's key so a modulated passage reads correctly.
    local_keys = _estimate_local_keys(raw_events, measure_sec, ks)

    # quantization grid: 2/4/8 steps per quarter (eighth/sixteenth/32nd), with
    # triplets handled by the tuplet map (see _detect_tuplets). A literal 1/24
    # grid was tried (T28) but is not notatable: 24th-note durations and the
    # slivers it leaves between notes cannot be written to MusicXML.
    if subdiv is None:
        subdiv = _detect_subdiv(raw_events, bpm)

    # Split hands first, then clip offsets *within each hand* (a held LH chord
    # under an RH melody is not clipped by the melody), quantize and merge.
    # longest sensible held note = one full measure (3 beats in 3/4, 4 in 4/4)
    max_dur_sec = (numerator * 4.0 / denominator) * 60.0 / bpm
    grid_sec = (60.0 / bpm) / subdiv
    # global typical note length (independent of hand split) for the tail cap
    global_onsets = sorted(set(round(e[0], 4) for e in raw_events))
    _gaps = np.diff(global_onsets)
    _gaps = _gaps[_gaps > 1e-6]
    typical_sec = float(np.median(_gaps)) if len(_gaps) else max_dur_sec

    measure_grid = numerator * subdiv

    def process(hand_events):
        tie_info = _tie_candidates(hand_events, measure_sec, grid_sec, max_dur_sec)
        clipped = _clip_offsets(hand_events, max_dur_sec, grid_sec, typical_sec, measure_grid)
        tuplet_map = _detect_tuplets(clipped, beat_len, subdiv)
        chords = _chord_merge(_quantize(clipped, bpm, subdiv, tuplet_map))
        evs = _apply_ties(chords, tie_info, beat_len, subdiv, measure_ql)
        if split_half_bar and numerator % 2 == 0:
            evs = _split_at_half_bar(evs, measure_ql, 1.0 / subdiv)
        return evs

    if hand_split_method == "cluster":
        rh_raw, lh_raw = _split_hands_cluster_local(raw_events, cluster_window * measure_sec)
    else:
        rh_raw, lh_raw = _split_hands(raw_events, hand_split)
    rh = process(rh_raw)
    lh = process(lh_raw)

    # 踏板已禁用（AMT 踏板抖动噪声大、踩点不落音符、位置不可靠，待重写后再开）
    # pedal_events = [(cc.time, cc.value) for inst in pm.instruments
    #                 for cc in inst.control_changes if cc.number == 64]
    # pedal_segments = _pedal_segments(pedal_events, bpm, subdiv=subdiv) if pedal_events else []
    pedal_segments = []

    score = _assemble_score(rh, lh, ks, numerator, denominator, bpm, pedal_segments,
                            local_keys, measure_ql, Path(midi_path).stem,
                            staccato=staccato, slurs=slurs,
                            accents=accents, dynamics_on=dynamics_on, ottava=ottava,
                            clef_changes=clef_changes, octave_clef=octave_clef,
                            roll_sigs=roll_sigs)
    # 原子写出：先写同目录临时文件再 os.replace，避免目标文件被占用（MuseScore 打开中）时
    # 留下半截乐谱；``_strip_pedal_numbers`` 的「读回再写」也合并到同一次写出里。
    out_path = Path(out_path)
    tmp_path = out_path.with_name(out_path.name + ".tmp")
    score.write("musicxml", fp=str(tmp_path))
    _strip_pedal_numbers(str(tmp_path))
    _dedup_arpeggios(str(tmp_path))
    os.replace(str(tmp_path), str(out_path))
    return str(out_path)


def _parse_time_sig(time_sig):
    if isinstance(time_sig, int):
        return time_sig, 4
    s = str(time_sig).strip()
    if "/" in s:
        n, d = s.split("/")
        return int(n), int(d)
    return int(s), 4


def _resolve_key(key_spec):
    """key_spec: int (sharps count, negative => flats) or a key name string."""
    try:
        return int(key_spec)
    except (TypeError, ValueError):
        return key.Key(str(key_spec)).sharps


# A fixed pitch cut (e.g. 60 = C4) fails hand-crossing at *both* ends: a LH
# chord can reach up to ~66 under a 71+ melody, and an RH melody can dip to
# ~57 over a 44-54 bass. So the split point is estimated per chord and allowed
# to move over time, via an EM-style loop that tracks each hand's local pitch
# register (a time-weighted centroid). Measured on case01/reference.mid this
# recovers ~2.5x fewer crossing errors than the old greedy threshold (10 vs 13,
# i.e. 94.2% vs 92.4% note accuracy).
_CHORD_TOL = 0.03          # onset jitter (s) still treated as simultaneous
_REGISTER_WIN = 4.0        # time window (s) for each hand's local register
_N_EM_ITERS = 3


def _split_hands(events, threshold=60):
    """Split note events into (RH, LH) with a time-varying split point.

    Notes are grouped into chords (near-simultaneous onsets); each chord is
    split monotonically (all notes below the split -> LH, above -> RH). The
    split point is not a fixed pitch: an EM loop estimates each hand's local
    register and re-splits every chord to minimise deviation from it, so the
    split tracks the music (low under a low RH melody, high under a high LH
    chord). ``threshold`` is only the initial register prior / fallback, not a
    hard cut.
    """
    if not events:
        return [], []

    # group near-simultaneous notes into chords
    ev = sorted(events, key=lambda e: (e[0], e[2]))
    chords = []
    for e in ev:
        if chords and e[0] - chords[-1][0] <= _CHORD_TOL:
            chords[-1][1].append(e)
        else:
            chords.append((e[0], [e]))
    pitches = [sorted(n[2] for n in notes) for _, notes in chords]
    onsets = [t for t, _ in chords]

    # EM: initial split -> registers -> re-split, repeat
    assign = _init_split(pitches, threshold)
    for _ in range(_N_EM_ITERS):
        lo_c, hi_c = _hand_registers(pitches, assign, onsets, threshold)
        assign = _resplit(pitches, lo_c, hi_c)

    rh, lh = [], []
    for (_, notes), lab in zip(chords, assign):
        # ``lab`` is aligned to pitch-sorted order (see _init_split/_resplit),
        # so sort this chord's notes by pitch before pairing.
        for n, h in zip(sorted(notes, key=lambda e: e[2]), lab):
            (rh if h == "RH" else lh).append(n)
    return rh, lh


def _init_split(pitches, threshold):
    """Coarse initial split: single notes by threshold, chords at the largest gap."""
    assign = []
    for ps in pitches:
        k = len(ps)
        if k == 1:
            assign.append(["LH" if ps[0] < threshold else "RH"])
        else:
            bi = max(range(k - 1), key=lambda i: ps[i + 1] - ps[i])
            assign.append(["LH" if j <= bi else "RH" for j in range(k)])
    return assign


def _hand_registers(pitches, assign, onsets, threshold):
    """Per-chord LH/RH registers: time-weighted centroid of each hand's notes."""
    T = np.asarray(onsets, dtype=float)
    lo_c, hi_c = [], []
    for t in T:
        w = np.exp(-0.5 * ((T - t) / (_REGISTER_WIN / 3.0)) ** 2)
        lo_p, lo_w, hi_p, hi_w = [], [], [], []
        for j, ps in enumerate(pitches):
            for p, h in zip(ps, assign[j]):
                (lo_p if h == "LH" else hi_p).append(p)
                (lo_w if h == "LH" else hi_w).append(w[j])
        lo_c.append(float(np.average(lo_p, weights=lo_w)) if lo_p else threshold - 10.0)
        hi_c.append(float(np.average(hi_p, weights=hi_w)) if hi_p else threshold + 10.0)
    return lo_c, hi_c


def _resplit(pitches, lo_c, hi_c):
    """Monotone split of each chord minimising squared deviation from registers."""
    assign = []
    for ps, cl, cr in zip(pitches, lo_c, hi_c):
        k = len(ps)
        if k == 1:
            p = ps[0]
            assign.append(["LH" if abs(p - cl) <= abs(p - cr) else "RH"])
        else:
            best = min(range(k + 1),
                       key=lambda bi: sum((p - cl) ** 2 for p in ps[:bi])
                                       + sum((p - cr) ** 2 for p in ps[bi:]))
            assign.append(["LH" if j < best else "RH" for j in range(k)])
    return assign


def _kmeans_threshold(pitches):
    """2-means on 1-D pitches; return the midpoint of the two cluster means."""
    pitches = np.asarray(sorted(set(pitches)), dtype=float)
    if pitches.size < 2:
        return float(pitches[0]) if pitches.size else 0.0
    lo, hi = np.percentile(pitches, [25, 75])
    if lo == hi:
        lo, hi = pitches[0], pitches[-1]
    for _ in range(200):
        in_lo = (pitches - lo) ** 2 <= (pitches - hi) ** 2
        new_lo = float(pitches[in_lo].mean()) if in_lo.any() else lo
        new_hi = float(pitches[~in_lo].mean()) if (~in_lo).any() else hi
        if new_lo == lo and new_hi == hi:
            break
        lo, hi = new_lo, new_hi
    return (lo + hi) / 2.0


def _split_hands_cluster_local(events, window_sec):
    """Dynamic hand split: k-means within a sliding time window (chord-aware).

    Each chord is split at a threshold estimated by k-means on the pitches of all
    chords within ``window_sec`` of it -- a *time-varying* threshold (high under a
    high LH chord, low under a low RH melody). This is '聚类' with the same
    time-varying-register idea the DP split implements via EM.
    """
    ev = sorted(events, key=lambda e: (e[0], e[2]))
    global_threshold = _kmeans_threshold([e[2] for e in ev])
    chords = []
    for e in ev:
        if chords and e[0] - chords[-1][0] <= _CHORD_TOL:
            chords[-1][1].append(e)
        else:
            chords.append((e[0], [e]))
    rh, lh = [], []
    for t, notes in chords:
        local = [n for tj, nj in chords if abs(tj - t) <= window_sec for n in nj]
        pitches = sorted({n[2] for n in local})
        threshold = _kmeans_threshold(pitches) if len(pitches) >= 2 else global_threshold
        for n in notes:
            (rh if n[2] > threshold else lh).append(n)
    return rh, lh


def _warp_to_grid(events, db, measure_sec):
    """Re-anchor ``events`` onto a uniform grid keyed to the downbeats ``db``.

    Maps downbeat ``db[k]`` to grid time ``k*measure_sec``, piecewise linear
    between consecutive downbeats, so tempo drift / rubato between downbeats is
    cancelled -- a note on a downbeat always lands on a measure boundary. The
    first downbeat ``db[0]`` maps to time 0 (measure 1 beat 1); notes before it
    (a pickup/anacrusis) map to negative time and are shifted forward by whole
    measures by the caller. Outside ``[db[0], db[-1]]`` it extrapolates by the
    boundary measure's tempo.
    """

    def t_to_grid(t):
        k = int(np.searchsorted(db, t, side="right")) - 1
        if k < 0:  # pickup before the first downbeat
            span = db[1] - db[0]
            return (t - db[0]) / span * measure_sec
        if k >= len(db) - 1:  # tail after the last downbeat
            span = db[-1] - db[-2]
            return (len(db) - 1 + (t - db[-1]) / span) * measure_sec
        frac = (t - db[k]) / (db[k + 1] - db[k])
        return (k + frac) * measure_sec

    return [(t_to_grid(s), t_to_grid(e), p, v) for s, e, p, v in events]


# Rolled-chord (arpeggio) detection. AMT reports a rolled chord as a fast run of
# notes a few tens of ms apart; the quantization grid cannot express that, so it
# currently degrades into "a 16th + the rest as longer notes". Instead, collapse
# the run onto one onset so the existing hand-split / chord-merge produce a single
# chord, and flag it for an ArpeggioMark (a wavy line) in the engraving.
# The gap window is *relative to the beat*: a roll is faster than ~a 64th note
# (beat/12), which a broken-chord figuration in real 32nds/16ths (e.g. Bach
# preludes) never reaches. A fixed 0.10 s ceiling used to swallow those.
_ROLL_GAP_LO = 0.025      # s: below this the notes are essentially simultaneous (a chord)
_ROLL_MAX_LEAP = 13       # semitones: a roll steps within ~an octave; bigger = register jump
_ROLL_MIN_NOTES = 3
_ROLL_MIN_SPAN = 5        # semitones: a rolled *chord* spans >= a 4th; a trill/mordent spans ~2


def _detect_rolls(events, beat_len):
    """Collapse rolled chords; return ``(events, roll_sigs)``.

    ``roll_sigs`` is a set of ``(onset_sec, frozenset(pitches))`` -- the collapsed
    onset and the chord's pitch set -- so the engraver can attach an ArpeggioMark
    to whatever merged chord those notes end up in.
    """
    if len(events) < _ROLL_MIN_NOTES:
        return events, set()
    gap_hi = min(0.10, max(0.03, beat_len / 12.0))
    ev = sorted(events, key=lambda e: (e[0], e[2]))
    out = list(ev)
    sigs = set()
    n = len(ev)
    i = 0
    while i < n:
        j = i
        while j + 1 < n:
            gap = ev[j + 1][0] - ev[j][0]
            leap = abs(ev[j + 1][2] - ev[j][2])
            if _ROLL_GAP_LO <= gap <= gap_hi and leap <= _ROLL_MAX_LEAP:
                j += 1
            else:
                break
        if j - i + 1 >= _ROLL_MIN_NOTES:
            pitches = [ev[k][2] for k in range(i, j + 1)]
            diffs = [pitches[k + 1] - pitches[k] for k in range(len(pitches) - 1)]
            span = max(pitches) - min(pitches)
            if (all(d >= 0 for d in diffs) or all(d <= 0 for d in diffs)) \
                    and len(set(pitches)) >= _ROLL_MIN_NOTES and span >= _ROLL_MIN_SPAN:
                t0 = ev[i][0]
                sigs.add((round(t0, 3), frozenset(pitches)))
                for k in range(i, j + 1):
                    out[k] = (t0, ev[k][1], ev[k][2], ev[k][3])
                i = j + 1
                continue
        i += 1
    return out, sigs


def _clip_offsets(events, max_dur_sec, grid_sec, typical_sec=None, measure_grid=None):
    """Clip each note's offset to the next *quantized* onset and a max.

    Onsets are snapped to an integer grid index first, so near-simultaneous
    (spurious) notes share an onset and don't clip each other. Then each note
    is capped to the next grid onset (preventing overlap) and a max (handling
    reverb tails). Integer indices avoid float round-off making a note's own
    onset look like its "next" onset.

    ``typical_sec`` caps the last note (no next onset); if omitted it's the
    median gap between distinct onsets in ``events``.
    """
    events = sorted(events, key=lambda e: e[0])
    grid_idx = lambda t: round(t / grid_sec)
    distinct = sorted(set(grid_idx(e[0]) for e in events))
    if typical_sec is None:
        distinct_starts = sorted(set(round(e[0], 4) for e in events))
        gaps = np.diff(distinct_starts)
        gaps = gaps[gaps > 1e-6]
        typical_sec = float(np.median(gaps)) if len(gaps) else max_dur_sec
    out = []
    for start, end, pitch, vel in events:
        # performed length *before* clipping: staccato / slur / grace decisions
        # need it, and clipping below would otherwise destroy it (T5)
        perf = max(end - start, 0.0)
        s_idx = grid_idx(start)
        nxt_idx = next((i for i in distinct if i > s_idx), None)
        if measure_grid:
            # cap at the next measure boundary (s_idx // measure_grid is the
            # measure index; +1 is the first grid step of the following bar)
            cap = ((s_idx // measure_grid) + 1) * measure_grid * grid_sec
        else:
            cap = s_idx * grid_sec + max_dur_sec
        if nxt_idx is not None:
            cap = min(cap, nxt_idx * grid_sec)
        else:
            cap = min(cap, s_idx * grid_sec + typical_sec)  # last note: typical length
        end = min(end, cap)
        if end - start < 0.05:
            end = start + 0.05
        out.append((start, end, pitch, vel, perf))
    return out


def _detect_subdiv(raw_events, bpm):
    """Choose the quantization grid: 2 (eighths), 4 (sixteenths) or 8 (32nds).

    Sixteenths are needed when a non-negligible share of inter-onset gaps is
    clearly shorter than an eighth note (i.e. around a sixteenth). Those are
    exactly the gaps an eighth-note grid would merge at slow tempi. 32nds are
    rare (mostly ornaments) and only warrant the finest grid when several appear
    together.
    """
    onsets = sorted({round(e[0], 4) for e in raw_events})
    if len(onsets) < 2:
        return 2
    beat = 60.0 / bpm
    gaps = np.diff(onsets)
    # 32nd notes: a 32nd gap is ~beat/8. Checked on the raw gaps (before the
    # chord filter) because a 32nd is only ~1.3x a chord-artifact gap; require
    # >=3 gaps (a 4-note run) to avoid AMT near-duplicate artifacts.
    n_32 = int(np.sum((gaps > beat * 0.1) & (gaps < beat * 0.18)))
    if n_32 >= 3:
        return 8
    # drop near-simultaneous (chord) artifacts and unmusically long silences
    gaps = gaps[(gaps > beat * 0.15) & (gaps < beat * 1.5)]
    if gaps.size == 0:
        return 2
    # a sixteenth-note gap is ~beat/4; an eighth is ~beat/2. Anything under
    # 0.375 beat (1.5 sixteenths) is unrepresentable on an eighth grid.
    n_16 = int(np.sum(gaps < beat * 0.375))
    # A real sixteenth figure (>=2 sixteenth gaps, i.e. a 3-note run) is enough
    # to warrant the finer grid. The old ratio floor (>=8%) missed *sparse*
    # sixteenths: a single fast arpeggio/ornament in an otherwise eighth/quarter
    # piece (ratio ~0.4%) was snapped to the eighth grid and merged. Since the
    # sixteenth grid is a strict superset of the eighth grid, switching the whole
    # piece to it loses nothing -- subdiv 2 vs 4 produce identical output on
    # eighth-heavy pieces, and only the genuine sixteenths change.
    return 4 if n_16 >= 2 else 2


# Tuplet specs: (n_notes, n_beats, gap_lo, gap_hi). A tuplet is n notes in the
# time of m beats, so each note lasts m/n beats and consecutive onsets are m/n
# beats apart. gap_lo/gap_hi are the tolerance window (in beats) around m/n,
# chosen to avoid the binary grid (1/2, 1/4, ...) and each other. Ordered
# longest-first so a full quintuplet/sextuplet run is claimed before a sub-run
# that a shorter tuplet could also match.
_TUPLETS = [
    (6, 1, 0.145, 0.19),    # sextuplet: 6 in 1 beat (gap 1/6)
    (5, 1, 0.185, 0.215),   # quintuplet: 5 in 1 beat (gap 1/5)
    (5, 2, 0.37, 0.43),     # quintuplet: 5 in 2 beats (gap 2/5)
    (3, 1, 0.28, 0.42),     # eighth-note triplet: 3 in 1 beat (gap 1/3)
    (3, 2, 0.62, 0.72),     # quarter-note triplet: 3 in 2 beats (gap 2/3)
]


def _detect_tuplets(events, beat_len, subdiv):
    """Detect equal-note tuplets (eighth/quarter triplets, quintuplets, sextuplets).

    Returns ``{rounded_onset_sec -> (quantized_ql, dur_ql)}`` for every tuplet
    note. The onset is the *warped* grid-time (in seconds); ``quantized_ql`` is
    the note's QL position anchored at the nearest ``subdiv`` grid position and
    stepping by ``m/n``; ``dur_ql`` is the exact ``m/n`` quarter-length. Both use
    exact fractions (not rounded) -- rounding 1/3 to 0.3333 makes music21 treat
    the duration as 'inexpressible'. A binary grid (8th/16th) can't represent
    these, so they are split out before regular quantization snaps them to 1/4
    or 1/2.
    """
    distinct = sorted({round(e[0], 4) for e in events})
    if len(distinct) < 3:
        return {}
    gaps = np.diff(distinct) / beat_len
    result = {}
    used = set()
    for n, m, lo, hi in sorted(_TUPLETS, key=lambda s: -s[0]):
        i = 0
        while i <= len(distinct) - n:
            idxs = range(i, i + n)
            if any(j in used for j in idxs):
                i += 1
                continue
            gs = gaps[i:i + n - 1]
            if all(lo <= g <= hi for g in gs):
                anchor_ql = round(distinct[i] / beat_len * subdiv) / subdiv
                for k in range(n):
                    key = round(distinct[i + k], 4)
                    # exact m/n fraction (not rounded) -- see docstring
                    result[key] = (anchor_ql + k * (m / n), m / n)
                    used.add(i + k)
                i += n
            else:
                i += 1
    return result


def _quantize(events, bpm, subdiv=2, tuplet_map=None):
    """Snap (start, end, pitch, vel, perf) to a ``subdiv``-steps-per-quarter grid.

    ``subdiv`` is 2 (eighths), 4 (sixteenths) or 8 (32nds), chosen by
    :func:`_detect_subdiv`; those binary grids yield directly-notatable durations.
    Notes covered by ``tuplet_map`` (triplets/quintuplets/septuplets, from
    :func:`_detect_tuplets`) keep their exact fractional position and length.
    """
    beat_len = 60.0 / bpm
    grid = beat_len / subdiv
    tuplet_map = tuplet_map or {}
    out = []
    for start, end, pitch, _vel, perf in events:
        key = round(start, 4)
        if key in tuplet_map:
            # tuplet note: exact fractional position and length (rounding 1/3 to
            # 0.3333 makes music21 treat the duration as 'inexpressible')
            onset_ql, dur_ql = tuplet_map[key]
        else:
            onset_ql = round(start / grid) * grid / beat_len
            offset_ql = round(end / grid) * grid / beat_len
            dur_ql = offset_ql - onset_ql
            if dur_ql < 1.0 / subdiv:
                dur_ql = 1.0 / subdiv
            onset_ql = round(max(0.0, onset_ql), 4)
            dur_ql = round(dur_ql, 4)
        out.append((onset_ql, dur_ql, pitch, perf / beat_len, _vel))
    return out


def _estimate_key_signature(pitches, durs, prefer=None):
    """Estimate a key signature (sharps count) by Krumhansl-Schmuckler correlation.

    ``prefer`` ("flat" / "sharp" / None) resolves the two enharmonic ties --
    Gb/F# major (6♭ vs 6♯) and Eb/D# minor (6♭ vs 6♯) -- toward the surrounding
    key's direction. Without it the flat spelling is used (the common piano
    choice). This is what keeps a flat-key piece from being mis-spelled in sharps.
    """
    hist = np.zeros(12)
    for p, d in zip(pitches, durs):
        hist[int(round(p)) % 12] += max(d, 1e-6)
    if hist.sum() == 0:
        return 0
    hist = hist / hist.sum()
    best_corr, best = -2.0, None
    for tonic in range(12):
        for mode, prof in (("major", _MAJOR), ("minor", _MINOR)):
            corr = np.corrcoef(hist, np.roll(prof, tonic))[0, 1]
            if corr > best_corr:
                best_corr, best = corr, (tonic, mode)
    tonic, mode = best
    name = _MAJOR_KEY[tonic] if mode == "major" else _MINOR_KEY[tonic]
    if mode == "major" and tonic == 6:
        name = {"flat": "Gb", "sharp": "F#"}.get(prefer, "Gb")
    elif mode == "minor" and tonic == 3:
        name = {"flat": "eb", "sharp": "d#"}.get(prefer, "eb")
    k = key.Key(name)
    return k.sharps


def _estimate_local_keys(raw_events, measure_sec, global_sharps=0):
    """Estimate a local key (sharps) per measure via a sliding window.

    Returns a list of length ``n_measures``; entry ``i`` is the sharps count for
    measure ``i``'s key, or ``None`` when that measure has too few notes to
    estimate. The caller spells each note with its own measure's key (falling
    back to the global key), which lets a modulated passage be spelled correctly
    even though the score's written key signature stays the global one. A window
    of this measure ± one measure smooths the estimate.
    """
    if not raw_events:
        return []
    prefer = "flat" if global_sharps < 0 else ("sharp" if global_sharps > 0 else None)
    max_end = max(e[1] for e in raw_events)
    n_measures = int(max_end // measure_sec) + 1
    keys = []
    for mi in range(n_measures):
        lo, hi = mi * measure_sec, (mi + 1) * measure_sec
        win_lo, win_hi = max(0.0, lo - measure_sec), hi + measure_sec
        sel = [(e[2], max(e[1] - e[0], 1e-6)) for e in raw_events if win_lo <= e[0] < win_hi]
        est = (_estimate_key_signature([p for p, _ in sel], [d for _, d in sel],
                                       prefer=prefer)
               if len(sel) >= 4 else None)
        # Modulation sanity: a real local key is within a tritone (7 fifths) of the
        # global key. Anything farther is almost certainly a wrong estimate (e.g. a
        # D-flat passage read as F# major), so fall back to the global key rather
        # than mis-spell a whole passage.
        if est is not None and abs(est - global_sharps) > 7:
            est = None
        keys.append(est)
    return keys


def _chord_merge(qevents):
    """Merge simultaneous notes (same quantized onset) into chords.

    Each pitch keeps its own *performed* length (for articulation decisions in
    T6/T8); the chord's written duration is the longest one, capped so a short
    note under a long chord cannot stretch the chord over the next onset (T23).
    """
    d = {}
    for onset, dur, pitch, perf, vel in qevents:
        k = round(onset, 2)
        if k not in d:
            d[k] = [onset, dur, []]
        d[k][1] = max(d[k][1], dur)
        d[k][2].append((pitch, perf, vel))
    items = sorted(d.values(), key=lambda v: v[0])
    onsets = [v[0] for v in items]
    out = []
    for i, (onset, dur, pitches) in enumerate(items):
        if i + 1 < len(onsets):
            dur = min(dur, onsets[i + 1] - onset)   # never overrun the next chord
        out.append((onset, max(dur, 0.0), sorted(pitches)))
    return out


def _tie_candidates(events, measure_sec, grid_sec, max_dur_sec):
    """Find notes that should be tied across a barline.

    Returns ``{grid_idx: correct_end_sec}`` for notes whose offset runs past the
    next barline and whose next same-hand onset is at/after that barline. These
    are exactly the notes :func:`_clip_offsets` truncates at the barline (losing
    their tail); instead of dropping the tail, the caller splits them into a tied
    pair. A note whose next same-hand onset lands *before* the barline is not a
    candidate -- ``_clip_offsets`` already caps it there, so it never crosses.

    ``correct_end_sec`` is the true held end capped at the next onset and at one
    measure (``max_dur_sec``), so the tied continuation never overlaps the next
    note. Keys are quantization grid indices (``round(start / grid_sec)``) so
    they match the grid indices :func:`_quantize` produces.
    """
    events = sorted(events, key=lambda e: e[0])
    onsets = sorted(set(round(e[0], 4) for e in events))
    ties = {}
    for start, end, pitch, vel in events:
        nxt_bar = math.ceil((start + 1e-9) / measure_sec) * measure_sec
        if end <= nxt_bar + 1e-9:
            continue  # does not cross the barline
        nxt = next((o for o in onsets if o > start + 1e-9), None)
        if nxt is not None and nxt < nxt_bar - 1e-9:
            continue  # a next note starts before the barline -> cap there, no tie
        correct_end = min(end, start + max_dur_sec)
        if nxt is not None:
            correct_end = min(correct_end, nxt)
        if correct_end <= nxt_bar + 1e-9:
            continue  # after capping it no longer crosses
        key = round(start / grid_sec)  # quantization grid index (matches _quantize)
        ties[key] = max(ties.get(key, correct_end), correct_end)
    return ties


def _apply_ties(chords, tie_info, beat_len, subdiv, measure_ql):
    """Split tie-candidate chords at the barline into tied (start/stop) segments.

    ``chords`` is a list of ``(onset_ql, dur_ql, [pitches])``; the output appends
    a tie mark (``None`` / ``'start'`` / ``'stop'``) so the engraver joins the
    two halves with a tie. A continuation shorter than one grid step is dropped.
    """
    grid = beat_len / subdiv
    min_ql = 1.0 / subdiv
    out = []
    for onset, dur, pitches in chords:
        key = round(onset * subdiv)  # quantization grid index (matches _tie_candidates)
        if key not in tie_info:
            out.append((onset, dur, pitches, None))
            continue
        full_end_ql = round(tie_info[key] / grid) * grid / beat_len
        nxt_bar_ql = math.ceil((onset + 1e-9) / measure_ql) * measure_ql
        first_dur = nxt_bar_ql - onset
        rest_dur = full_end_ql - nxt_bar_ql
        if first_dur <= 1e-9 or rest_dur < min_ql:
            out.append((onset, dur, pitches, None))  # keep the truncated note, no tie
        else:
            out.append((onset, first_dur, pitches, "start"))
            out.append((nxt_bar_ql, rest_dur, pitches, "stop"))
    return out


def _slur_segments(events, max_gap_ql=0.3, max_leap=5, max_repeat=True,
                   min_notes=3, max_notes=6, max_span_ql=8.0):
    """Index ranges ``(i0, i1)`` over ``events`` that look like one legato phrase.

    A phrase breaks on a real gap (the next note does not start before the
    previous one ends, plus ``max_gap_ql``), on a leap over ``max_leap``
    semitones, on a repeated top note (a new articulation, not a slur), after
    ``max_notes`` notes, or after ``max_span_ql`` quarter lengths. Tied
    continuations are skipped -- a tie is already a line across the barline and
    must not become a slur.

    ``events`` are ``(onset_ql, dur_ql, [(pitch, perf_ql), ...], tie_mark)``.
    """
    idx = [i for i, e in enumerate(events) if e[3] is None]
    if len(idx) < min_notes:
        return []
    top = lambda e: max(p for p, _perf, _vel in e[2])
    gap = lambda a, b: b[0] - (a[0] + a[1])

    segs, start = [], 0
    for k in range(1, len(idx)):
        prev, cur = events[idx[k - 1]], events[idx[k]]
        span = cur[0] - events[idx[start]][0]
        step = abs(top(cur) - top(prev))
        broke = (gap(prev, cur) > max_gap_ql or step > max_leap
                 or (max_repeat and top(cur) == top(prev))
                 or (k - start) >= max_notes or span > max_span_ql)
        if broke:
            if k - start >= min_notes:
                segs.append((idx[start], idx[k - 1]))
            start = k
    if len(idx) - start >= min_notes:
        segs.append((idx[start], idx[-1]))
    return segs


def _split_at_half_bar(events, measure_ql, min_ql):
    """Split notes that hide the middle of an even-meter bar into tied halves.

    A note that starts in the first half of a 4/4 (2/2, 6/8, 12/16...) bar and
    ends in the second half hides the mid-bar beat, which no engraver does. Odd
    meters (3/4, 3/8, 5/4) have no such convention, so they are left alone.

    Tie marks are rewritten so the split stays musically correct: a plain note
    becomes start/stop, a note that was already the start of a barline tie
    becomes start/continue, and its continuation becomes continue/stop.
    """
    half = measure_ql / 2.0
    out = []
    for onset, dur, pitches, tie_mark in events:
        end = onset + dur
        # mid-bar boundary strictly inside the note
        k = int(onset // measure_ql)
        cut = k * measure_ql + half
        if cut <= onset + 1e-6:
            cut += measure_ql
        if not (onset + 1e-6 < cut < end - 1e-6) or min(cut - onset, end - cut) < min_ql:
            out.append((onset, dur, pitches, tie_mark))
            continue
        first_tie = {None: "start", "start": "start", "stop": "continue",
                     "continue": "continue"}[tie_mark]
        last_tie = {None: "stop", "stop": "stop", "start": "continue",
                    "continue": "continue"}[tie_mark]
        out.append((onset, cut - onset, pitches, first_tie))
        out.append((cut, end - cut, pitches, last_tie))
    return out


# MuseScore's default 8th-note beam groups where music21's default differs (decoded
# from MuseScore's ``libmscore/groups.cpp`` ``Groups::beamMode``). Each value is the
# number of 8th notes per group, left to right across one bar. 16ths/32nds and all
# other meters already match music21's default, so they are left alone.
_BEAM_GROUPS_8TH = {
    (4, 4): (4, 4),      # 4/4: half-bar (4+4), not per-beat (2+2+2+2)
    (5, 4): (6, 4),      # 5/4: 3+2 beats (MuseScore), music21 does 2+3
    (5, 8): (3, 2),      # 5/8: 3+2 (MuseScore), music21 does 2+3
    (7, 8): (3, 2, 2),   # 7/8: 3+2+2 (MuseScore), music21 does 2+2+3
}


def _rebeam_eighths(part):
    """Re-beam 8th notes to match MuseScore's default groups for their meter.

    music21's ``makeBeams`` groups 8ths per beat in most meters; MuseScore's
    "reset beams" groups them by the metre (e.g. 4/4 -> half-bar 4+4, 6/8 -> 3+3,
    5/8 -> 3+2). The table :data:`_BEAM_GROUPS_8TH` covers the meters where the
    two differ; everywhere else music21 already matches, so nothing changes.
    Only contiguous 8ths within one group are joined -- rests and longer/shorter
    notes still break the beam.
    """
    for m in part.getElementsByClass(stream.Measure):
        ts = m.timeSignature or m.getContextByClass(meter.TimeSignature)
        groups = _BEAM_GROUPS_8TH.get((ts.numerator, ts.denominator)) if ts else None
        if not groups:
            continue
        # cumulative group boundaries in quarter lengths (each group is N 8ths)
        bounds = [0.0]
        for g in groups:
            bounds.append(bounds[-1] + g * 0.5)
        buckets = {}
        for el in m.notes:
            # only notes makeBeams actually beamed (skips tied/otherwise-unbeamed
            # notes, which must not be re-grouped and have no beam to set)
            if getattr(el, 'quarterLength', None) != 0.5 or not el.beams.beamsList:
                continue
            gi = next((k for k in range(len(groups))
                       if bounds[k] <= el.offset < bounds[k + 1]), None)
            if gi is not None:
                buckets.setdefault(gi, []).append(el)
        for els in buckets.values():
            els.sort(key=lambda e: e.offset)
            run = []
            for el in els:
                if run and el.offset - (run[-1].offset + run[-1].quarterLength) > 1e-6:
                    _apply_beam_run(run)
                    run = []
                run.append(el)
            _apply_beam_run(run)


def _apply_beam_run(run):
    """Set beam-1 types (start/continue/stop) on a contiguous run of notes."""
    n = len(run)
    if n < 2:
        return
    for i, el in enumerate(run):
        if i == 0:
            el.beams.setByNumber(1, 'start')
        elif i == n - 1:
            el.beams.setByNumber(1, 'stop')
        else:
            el.beams.setByNumber(1, 'continue')


def _assemble_score(rh, lh, ks, numerator, denominator, bpm, pedal_segments=None,
                    local_keys=None, measure_ql=None, title=None,
                    staccato=True, slurs=True,
                    accents=False, dynamics_on=False, ottava=False, clef_changes=False,
                    octave_clef=False, roll_sigs=None):
    score = stream.Score()
    # 标题：去掉 music21 默认的 "Music21 Fragment"，用音频文件名（预览图 / MuseScore 里显示）
    if title:
        md = metadata.Metadata()
        md.movementName = title
        md.composer = ""
        score.insert(0, md)

    rh_ps, rh_notes = _make_part_staff(rh, ks, numerator, denominator, bpm,
                                       clef.TrebleClef(), local_keys, measure_ql,
                                       staccato, accents, dynamics_on, ottava,
                                       bass_staff=False, clef_changes=clef_changes,
                                       octave_clef=octave_clef, roll_sigs=roll_sigs)
    lh_ps, lh_notes = _make_part_staff(lh, ks, numerator, denominator, bpm,
                                       clef.BassClef(), local_keys, measure_ql,
                                       staccato, accents,
                                       False,          # dynamics go on the top staff only
                                       ottava,
                                       bass_staff=True, clef_changes=clef_changes,
                                       octave_clef=octave_clef, roll_sigs=roll_sigs)

    if slurs:
        for ps, evs, ns in ((rh_ps, rh, rh_notes), (lh_ps, lh, lh_notes)):
            for i0, i1 in _slur_segments(evs):
                sl = spanner.Slur()
                sl.addSpannedElements(ns[i0][1], ns[i1][1])
                ps.insert(0, sl)

    if pedal_segments:
        _add_pedals(lh_ps, lh_notes, pedal_segments, numerator * 4.0 / denominator)

    rh_ps.makeMeasures(inPlace=True)
    lh_ps.makeMeasures(inPlace=True)

    # Fill gaps with visible rests. Without this, m21ToXml emits leading/trailing
    # rests (e.g. before a pickup) as print-object="no" placeholders that
    # MuseScore hides. fillGaps handles interior gaps; timeRangeFromBarDuration
    # extends the fill to the full measure (barDuration), so the tail after the
    # last note is a visible rest too, not a hidden export-time balancing rest.
    for m in rh_ps.getElementsByClass(stream.Measure):
        m.makeRests(fillGaps=True, timeRangeFromBarDuration=True,
                    hideRests=False, inPlace=True)
    for m in lh_ps.getElementsByClass(stream.Measure):
        m.makeRests(fillGaps=True, timeRangeFromBarDuration=True,
                    hideRests=False, inPlace=True)

    # Beams: music21's default groups 8ths per beat (2+2+2+2 in 4/4); MuseScore's
    # "reset beams" groups them by the metre (4/4 -> 4+4, 6/8 -> 3+3, 5/8 -> 3+2).
    # Do the default beaming first (correct for 16ths/32nds), then re-beam the 8ths.
    rh_ps.makeBeams(inPlace=True)
    lh_ps.makeBeams(inPlace=True)
    _rebeam_eighths(rh_ps)
    _rebeam_eighths(lh_ps)

    score.append(rh_ps)
    score.append(lh_ps)
    score.append(layout.StaffGroup(rh_ps, lh_ps, symbol="brace", barTogether=True))
    return score


def _make_part_staff(events, ks, numerator, denominator, bpm, clef_obj,
                     local_keys=None, measure_ql=None, staccato=True,
                     accents=False, dynamics_on=False, ottava=False, bass_staff=False,
                     clef_changes=False, octave_clef=False, roll_sigs=None):
    """Build a flat PartStaff (notes at global offsets) plus its note objects.

    ``makeMeasures`` is applied by the caller so pedal marks can be added first.
    Each note is spelled with the local key of its measure when available, else
    the global ``ks``.

    Optional notation layers (all off by default, driven by the GUI switches):
    ``accents`` (velocity peaks), ``dynamics_on`` (p/mp/mf/f per section) and
    ``ottava`` (8va for a sustained high passage).
    """
    ps = stream.PartStaff()
    ps.partName = "Piano"
    ps.insert(0, instrument.Piano())

    # Unified clef plan (measure-level): a passage that sits in another clef's
    # range -- or far above/below the staff -- is re-clefed at *barline* boundaries
    # only, never mid-measure. ``octave_clef`` widens the ladder to 8va/8vb/15ma/15mb.
    clef_plan = []
    if clef_changes and events and measure_ql:
        clef_plan = _clef_plan(events, measure_ql, bass_staff, allow_octave=octave_clef)
        if clef_plan and clef_plan[0][0] == 0:
            # the first measure already needs another clef: fold it into the
            # initial clef (a second clef at offset 0 would collide and be dropped).
            clef_obj = _octave_clef(*clef_plan[0][1])

    # anchors at offset 0 (before any note)
    ps.insert(0, tempo_mark.MetronomeMark(number=int(round(bpm))))
    ps.insert(0, clef_obj)
    ps.insert(0, meter.TimeSignature(f"{numerator}/{denominator}"))
    ps.insert(0, key.KeySignature(ks))

    # per-measure high-velocity threshold for the accent rule. The AMT's velocity
    # range is narrow (case01: 64-86), so a fixed multiple of the median never
    # fires; a per-bar 85th percentile plus an on-beat requirement is stable.
    measure_vel = {}
    if accents and measure_ql:
        buckets = {}
        for onset, _dur, pitches, _tie in events:
            mi = int(onset // measure_ql)
            buckets.setdefault(mi, []).extend(v for _p, _perf, v in pitches)
        measure_vel = {mi: float(np.percentile(v, 85)) for mi, v in buckets.items()
                       if len(v) >= 4}

    notes = []
    onsets = [e[0] for e in events]
    for i, (onset, dur, pitches, tie_mark) in enumerate(events):
        spell_ks = _local_key_at(onset, ks, local_keys, measure_ql)
        # The octave clef carries the octave change itself (clef-octave-change);
        # keep the note at its original pitch -- shifting it here would double up
        # with the renderer's own octave transposition.
        int_pitches = [p for p, _perf, _vel in pitches]
        perfs = [d for _p, d, _v in pitches]
        vels = [v for _p, _d, v in pitches]
        gap_ql = (onsets[i + 1] - onset) if i + 1 < len(onsets) else None
        n = _make_note(int_pitches, dur, spell_ks, tie_mark, perfs, staccato, gap_ql,
                       global_ks=ks)
        if roll_sigs and isinstance(n, chord.Chord) and len(n.notes) >= 2:
            onset_sec = onset * (60.0 / bpm)
            # ``roll_sigs`` stores the original pitch set from ``_detect_rolls``,
            # which matches the (un-transposed) ``pitches`` written here.
            cset = frozenset(p for p, _perf, _vel in pitches)
            for _sig_onset, sig_pitches in roll_sigs:
                if sig_pitches <= cset and abs(onset_sec - _sig_onset) < 0.2:
                    n.expressions.append(expressions.ArpeggioMark("normal"))
                    break
        if accents and measure_ql and tie_mark is None:
            thr = measure_vel.get(int(onset // measure_ql))
            on_beat = abs(onset - round(onset)) < 0.13
            if thr and on_beat and max(vels) >= thr:
                _add_accent(n)
        ps.insert(onset, n)
        notes.append((onset, n))

    if dynamics_on and measure_ql:
        _add_dynamics(ps, events, measure_ql)
    if ottava and notes:
        _add_ottava(ps, events, notes, bass_staff)
    if clef_changes and notes:
        for mi, spec in clef_plan:
            if mi > 0:
                ps.insert(mi * measure_ql, _octave_clef(*spec))
    return ps, notes


# Clef ladder: each rung is (sign, octave_change), sorted lowest -> highest
# sounding range. ``sign`` is "F" (bass) or "G" (treble); ``octave_change`` is
# +1 = 8va, -1 = 8vb, +2 = 15ma, -2 = 15mb.
_CLEF_SPECS = (
    ("F", -2), ("F", -1), ("F", 0),
    ("G", 0), ("G", 1), ("G", 2),
)


def _clef_comfort(sign, octave_change):
    """Sounding pitch range [lo, hi] written with at most 3 ledger lines."""
    if sign == "F":
        lo, hi = 33, 67          # A1 .. G4 (bass staff, 3 ledger lines each way)
    else:
        lo, hi = 53, 88          # F3 .. E6 (treble staff, 3 ledger lines each way)
    return lo + 12 * octave_change, hi + 12 * octave_change


def _pick_clef(lo, hi, current, allow_octave):
    """Choose ``(sign, octave_change)`` for a measure whose sounding range is
    ``[lo, hi]``, given the current ``(sign, octave_change)``.

    The whole ladder is scored (fewest ledger-line overflow, then mildest octave
    shift), so a bass passage on a treble staff (or a treble passage on a bass
    staff) falls back to the *other* clef with an octave shift as needed. The
    result is then accepted through hysteresis: a change is only kept when it
    reduces the ledger-line overflow by at least 2 semitones, or when the two
    candidates are both near-covered and the new one is a lighter octave. This
    keeps the clef from flapping on a threshold boundary without making an 8va
    "stick" after the line has come back down.
    """
    specs = _CLEF_SPECS if allow_octave else (("F", 0), ("G", 0))

    def overflow(c):
        clo, chi = _clef_comfort(*c)
        return max(0.0, clo - lo) + max(0.0, hi - chi)

    ideal = min(specs, key=lambda c: (overflow(c), abs(c[1])))
    if ideal == current:
        return current

    cur_ov = overflow(current)
    ideal_ov = overflow(ideal)
    if cur_ov - ideal_ov >= 2.0:
        return ideal                    # ledger lines clearly reduced
    if cur_ov <= 1.0 and ideal_ov <= 1.0 and abs(ideal[1]) < abs(current[1]):
        return ideal                    # both near-covered; drop the octave shift
    return current                      # hysteresis: keep the current clef


def _clef_plan(events, measure_ql, bass_staff, allow_octave, min_measures=4):
    """Measure-level clef changes: ``[(measure_index, (sign, octave_change)), ...]``.

    Each entry changes the clef at the *start* of that measure, so clefs only ever
    move at barline boundaries, never mid-measure; measure 0's change is folded
    into the initial clef by the caller. ``events`` are
    ``(onset_ql, dur_ql, [(pitch, perf, vel), ...], tie_mark)``.

    ``min_measures`` is a hard minimum hold: a candidate change is only *accepted*
    when the new clef would then last at least ``min_measures`` measures. A shorter
    excursion is treated as noise and folded back into the previous clef, so a line
    that dips or climbs for one or two bars does not trigger a brief clef swap.
    """
    current = ("F", 0) if bass_staff else ("G", 0)
    ranges = {}
    for onset, _dur, pitches, _tie in events:
        mi = int(onset // measure_ql)
        ps = [p for p, _perf, _vel in pitches]
        if not ps:
            continue
        lo, hi = min(ps), max(ps)
        if mi in ranges:
            lo = min(lo, ranges[mi][0])
            hi = max(hi, ranges[mi][1])
        ranges[mi] = (lo, hi)

    mis = sorted(ranges)
    # 1) candidate clef per measure, in order (carries _pick_clef's hysteresis)
    cand = {}
    cur = current
    for mi in mis:
        cand[mi] = _pick_clef(ranges[mi][0], ranges[mi][1], cur, allow_octave)
        cur = cand[mi]

    # 2) group consecutive measures with the same candidate into segments
    segs = []
    for mi in mis:
        c = cand[mi]
        if segs and segs[-1][2] == c:
            segs[-1] = (segs[-1][0], mi, c)
        else:
            segs.append((mi, mi, c))

    # 3) accept a segment only if it spans >= min_measures; a shorter segment folds
    #    back into the previous accepted clef (its candidate change is discarded).
    final = {}
    prev = current
    for k, (s, e, c) in enumerate(segs):
        nxt = segs[k + 1][0] if k + 1 < len(segs) else mis[-1] + 1
        held = nxt - s                 # measures until the next candidate change
        use = c if held >= min_measures else prev
        for mi in range(s, e + 1):
            final[mi] = use
        if held >= min_measures:
            prev = c

    plan = []
    cur = current
    for mi in mis:
        if final[mi] != cur:
            plan.append((mi, final[mi]))
            cur = final[mi]
    return plan


def _octave_clef(sign, octave_change):
    """Return a fresh octave-transposing clef.

    ``sign`` is ``"G"`` (treble) or ``"F"`` (bass); ``octave_change`` is how many
    octaves the clef shifts the *sounding* pitch relative to the written one
    (+1 = 8va, -1 = 8vb, +2 = 15ma, -2 = 15mb). music21 ships classes only for
    the single-octave cases (Treble8vaClef etc.), so the double-octave clefs are
    built by setting ``octaveChange`` on the plain clef.
    """
    from music21 import clef as m21clef

    if sign == "G":
        if octave_change == 1:
            return m21clef.Treble8vaClef()
        if octave_change == -1:
            return m21clef.Treble8vbClef()
        c = m21clef.TrebleClef()
    else:
        if octave_change == 1:
            return m21clef.Bass8vaClef()
        if octave_change == -1:
            return m21clef.Bass8vbClef()
        c = m21clef.BassClef()
    c.octaveChange = octave_change
    return c


def _add_accent(n):
    """Add an accent to a note or to every note of a chord."""
    targets = [n] if isinstance(n, note.Note) else list(n.notes)
    for t in targets:
        t.articulations.append(articulations.Accent())


def _add_dynamics(ps, events, measure_ql):
    """One dynamic mark per section (p/mp/mf/f), only where the level changes.

    The levels are the piece's own velocity quartiles, so the marks describe the
    performance's relative loudness -- which is all a normalized recording can
    support. A mark is only written when the new level lasts two measures, and
    never twice in a row, so the score does not fill up with hairpins.
    """
    from music21 import dynamics as m21dyn

    starts = sorted({int(e[0] // measure_ql) for e in events})
    if len(starts) < 2:
        return
    per_measure = {}
    for onset, _dur, pitches, _tie in events:
        mi = int(onset // measure_ql)
        per_measure.setdefault(mi, []).extend(v for _p, _perf, v in pitches)
    means = {mi: float(np.mean(v)) for mi, v in per_measure.items() if v}
    if not means:
        return
    vals = np.array(list(means.values()))
    q = np.percentile(vals, [25, 50, 75])
    level = lambda v: 0 if v <= q[0] else 1 if v <= q[1] else 2 if v <= q[2] else 3
    names = ["p", "mp", "mf", "f"]
    last, last_at = None, -99
    order = sorted(means)
    for idx, mi in enumerate(order):
        lv = level(means[mi])
        nxt = level(means[order[idx + 1]]) if idx + 1 < len(order) else lv
        if lv != nxt or lv == last:      # only when it settles into a new level
            continue
        if mi - last_at < 2:
            continue
        ps.insert(mi * measure_ql, m21dyn.Dynamic(names[lv]))
        last, last_at = lv, mi


def _add_ottava(ps, events, notes, bass_staff):
    """Mark a sustained high (or low) passage with 8va / 8vb.

    Only worth it when the passage would otherwise need three or more ledger
    lines; the threshold is A5 for the treble staff and C3 for the bass.
    """
    limit = 55 if bass_staff else 81       # C3 for 8vb, A5 for 8va
    if bass_staff:
        cond = lambda e: max(p for p, _perf, _v in e[2]) < limit
    else:
        cond = lambda e: min(p for p, _perf, _v in e[2]) > limit
    run = []
    segs = []
    for (ev, (_onset, nobj)) in zip(events, notes):
        if cond(ev):
            run.append((ev, nobj))
        else:
            if len(run) >= 4:
                segs.append(run)
            run = []
    if len(run) >= 4:
        segs.append(run)
    for seg in segs:
        first, last = seg[0][1], seg[-1][1]
        if last.offset - first.offset < 2.0:      # shorter than two beats: not worth it
            continue
        ott = spanner.Ottava(type="8vb" if bass_staff else "8va",
                             placement="below" if bass_staff else "above")
        ott.addSpannedElements(first, last)
        ps.insert(0, ott)


def _merge_pedal_segments(segments, max_gap=1.0):
    """Merge nearby pedal presses (AMT flutter) into single sustained presses.

    The AMT often emits a rapid down/up stutter where the player simply holds
    the pedal. Segments whose down follows the previous up by less than
    ``max_gap`` quarter lengths are merged, so the score shows one held pedal
    instead of a run of break/resume marks.
    """
    merged = []
    for down, up in segments:
        if merged and down - merged[-1][1] < max_gap:
            merged[-1] = (merged[-1][0], max(merged[-1][1], up))
        else:
            merged.append((down, up))
    return merged


def _add_pedals(lh_ps, notes, pedal_segments, measure_ql):
    """Add sustain-pedal marks aligned to whole measures.

    The AMT's raw pedal down/up times don't land on notes, and anchoring each
    press to the nearest LH note gave marks with wrong position and length. So
    instead snap each press to whole measures (down -> measure start, up ->
    measure end), merge contiguous measures, then anchor the result to the
    first/last LH note in range. This trades fine timing for clean alignment.
    """
    notes = sorted(notes, key=lambda x: x[0])
    onsets = [t for t, _ in notes]
    snapped = []
    for down, up in pedal_segments:
        d = math.floor(down / measure_ql) * measure_ql
        u = math.ceil(up / measure_ql) * measure_ql
        snapped.append((d, max(u, d + measure_ql)))
    for down, up in _merge_pedal_segments(snapped, max_gap=1e-6):
        # first note at/after the measure start, last note at/before the end
        di = next((i for i, t in enumerate(onsets) if t >= down - 1e-6), None)
        ui = next((i for i in range(len(onsets) - 1, -1, -1) if onsets[i] <= up + 1e-6), None)
        if di is None or ui is None or di > ui:
            continue
        pm = expressions.PedalMark()
        pm.pedalType = expressions.PedalType.Sustain
        pm.pedalForm = expressions.PedalForm.Line
        pm.addSpannedElements([notes[di][1], notes[ui][1]])
        lh_ps.insert(down, pm)


def _strip_pedal_numbers(xml_path):
    """Remove music21's per-spanner ``number`` attribute from ``<pedal>`` tags.

    music21 assigns a distinct ``number`` to every ``PedalMark`` spanner (1, 2,
    3...); MuseScore reads those as separate pedal lines and draws one line per
    press. A single sustain pedal should be one line, so strip the attribute
    (matching the reference, which omits it and falls back to the default 1).
    """
    text = Path(xml_path).read_text(encoding="utf-8")
    text = re.sub(r'(<pedal[^>]*?) number="\d+"', r"\1", text)
    Path(xml_path).write_text(text, encoding="utf-8")


def _dedup_arpeggios(xml_path):
    """Keep a single ``<arpeggiate/>`` per chord.

    music21 broadcasts a chord-level ArpeggioMark to *every* note of the chord
    (a 4-note chord exports four ``<arpeggiate/>`` tags), which MuseScore may read
    as overlapping wavy lines. Keep only the one on the first (bottom) note of
    each chord and drop the rest from the ``<chord/>`` continuation notes.
    """
    text = Path(xml_path).read_text(encoding="utf-8")

    def _keep_first(m):
        block = m.group(0)
        if "<chord" in block:
            block = re.sub(r"<arpeggiate[^>]*/>", "", block)
        return block

    text = re.sub(r"<note>.*?</note>", _keep_first, text, flags=re.S)
    Path(xml_path).write_text(text, encoding="utf-8")


def _pedal_segments(pedal_events, bpm, min_beat=0.25, subdiv=2):
    """Convert CC64 (time, value) events to quantized (down_ql, up_ql) segments.

    Endpoints are snapped to the subdiv grid so pedal marks align with notes.
    """
    beat_len = 60.0 / bpm
    grid = beat_len / subdiv
    segments = []
    down = None
    for time, value in sorted(pedal_events):
        if value >= 64 and down is None:
            down = time
        elif value < 64 and down is not None:
            if (time - down) / beat_len >= min_beat:
                d_ql = round(down / grid) * grid / beat_len
                u_ql = round(time / grid) * grid / beat_len
                if u_ql > d_ql:
                    segments.append((round(d_ql, 4), round(u_ql, 4)))
            down = None
    if down is not None:
        d_ql = round(down / grid) * grid / beat_len
        segments.append((round(d_ql, 4), round(d_ql + 1.0, 4)))
    return segments


_LETTERS = ["C", "D", "E", "F", "G", "A", "B"]
_NATURAL_PC = [0, 2, 4, 5, 7, 9, 11]      # natural pitch class of each letter
_SHARP_ORDER = [3, 0, 4, 1, 5, 2, 6]      # F C G D A E B (letter indices)
_FLAT_ORDER = [6, 2, 5, 1, 4, 0, 3]       # B E A D G C F


def _spell_note(midi, ks, global_ks=0):
    """Return a spelled note name (e.g. 'A#4') matching key signature ``ks``.

    ``ks`` is the sharps count of the (local) key (negative = flats); ``global_ks``
    is the piece's global key, used only to resolve the sharp/flat direction of a
    *neutral* local key. Spelling follows the same 'minimum printed accidentals on
    the line of fifths' principle as MuseScore's (Cambouropoulos) and Meredith's
    PS13 algorithms: a diatonic note prints no accidental; a chromatic note is
    spelled to print the mildest accidental (natural over sharp/flat, single over
    double, and an accidental agreeing with the key's direction over one against
    it). Returns None only if no candidate exists (cannot happen for +-2).
    """
    pc = midi % 12
    alters = [0] * 7
    if ks > 0:
        for i in range(min(ks, 7)):
            alters[_SHARP_ORDER[i]] = 1
    elif ks < 0:
        for i in range(min(-ks, 7)):
            alters[_FLAT_ORDER[i]] = -1

    best, best_cost = None, 1e9
    ksd = 1 if ks > 0 else (-1 if ks < 0 else 0)
    if ksd == 0:
        # A neutral local key (C major vs A minor, say) carries no sharp/flat
        # direction; fall back to the piece's global tonality so a passage in a
        # flat piece is not re-spelled in sharps (and vice versa). A neutral
        # *global* key then defaults to sharps (the minor leading-tone direction).
        ksd = 1 if global_ks > 0 else (-1 if global_ks < 0 else 0)
    for li in range(7):
        for a in (-2, -1, 0, 1, 2):
            if (_NATURAL_PC[li] + a) % 12 != pc:
                continue
            cost = _spell_cost(a, alters[li], ksd)
            if cost < best_cost:
                best_cost = cost
                best = (li, a)
    if best is None:
        return None
    li, a = best
    # octave from the spelled letter (not ``midi // 12 - 1``): an enharmonic like
    # B# (= C) or Cb (= B) crosses the C-based octave boundary.
    octave = (midi - _NATURAL_PC[li] - a) // 12 - 1
    acc = "#" * a if a > 0 else "b" * (-a) if a < 0 else ""
    return f"{_LETTERS[li]}{acc}{octave}"


def _spell_cost(acc, key_acc, ksd):
    """Cost of a spelling whose letter carries accidental ``acc``.

    ``key_acc`` is the letter's accidental in the key signature; ``ksd`` is the
    key's overall direction (+1 sharps, -1 flats, 0 neutral). ``acc``/``key_acc``
    are in {-2,-1,0,1,2} (bb,b,natural,#,##). Lower is better.

    Diatonic (``acc == key_acc``) prints nothing; a natural sign is mildest; a
    single accidental that agrees with the key's direction beats one against it
    (a flat in a flat key over a sharp, and vice versa); a double accidental is
    the worst.
    """
    if acc == key_acc:
        return 0
    if acc == 0:
        return 1                        # natural sign (cancels the key accidental)
    if acc == 1:
        return 2 if ksd >= 0 else 3     # sharp: prefer in sharp/neutral keys
    if acc == -1:
        return 2 if ksd <= 0 else 3     # flat: prefer in flat/neutral keys
    return 4                            # double sharp/flat


def _local_key_at(onset, ks, local_keys, measure_ql):
    """Key (sharps) to spell a note at ``onset`` (quarter-lengths).

    Uses the local key of the note's measure when it is confident (the same
    non-global key persists in a neighbouring measure), else the global ``ks``.
    The persistence check avoids single-measure estimate jitter flipping a note's
    spelling.
    """
    if not local_keys or measure_ql is None:
        return ks
    mi = int(onset // measure_ql)
    n = len(local_keys)
    if not (0 <= mi < n):
        return ks
    k = local_keys[mi]
    if k is None or k == ks:
        return ks
    prev = local_keys[mi - 1] if mi > 0 else None
    nxt = local_keys[mi + 1] if mi < n - 1 else None
    if (prev is not None and prev == k) or (nxt is not None and nxt == k):
        return k
    return ks


def _make_note(pitches, qlen, ks=0, tie_mark=None, perfs=None, staccato=False,
               gap_ql=None, global_ks=0):
    pitches = [int(p) for p in pitches]
    if len(pitches) == 1:
        name = _spell_note(pitches[0], ks, global_ks)
        n = note.Note(name) if name else note.Note(midi=pitches[0])
        if tie_mark:
            n.tie = tie.Tie(tie_mark)
    else:
        c = chord.Chord()
        for p in sorted(pitches):
            name = _spell_note(p, ks, global_ks)
            c.add(note.Note(name) if name else note.Note(midi=p))
        n = c
        if tie_mark:
            for nn in c.notes:
                nn.tie = tie.Tie(tie_mark)
    n.quarterLength = qlen
    if staccato and tie_mark is None and perfs:
        _mark_staccato(n, perfs, gap_ql)
    return n


def _mark_staccato(n, perfs, gap_ql):
    """Add a staccato dot when the note was released well before the next onset.

    The signal is *release ratio* -- performed length / distance to the next
    onset -- not performed/written. Written durations are grid-rounded (a 0.3
    quarter note becomes 0.25 or 0.5), which makes the written comparison
    meaningless, while the release ratio directly says "the key came up early".

    On ByteDance AMT output the ratio is ~1.0 for every note (the offsets are
    sustain-pedal lengths and always run to the next onset), so nothing is
    marked -- that is a property of the transcription, not of this rule. With a
    key-off model (or performance MIDI) the ratio drops for detached notes.
    """
    if not gap_ql or gap_ql <= 0:
        return
    ratio = (sum(perfs) / len(perfs)) / gap_ql
    if ratio >= 0.6:
        return
    cls = articulations.Staccatissimo if ratio < 0.38 else articulations.Staccato
    targets = [n] if isinstance(n, note.Note) else list(n.notes)
    for t in targets:
        t.articulations.append(cls())
