"""Tempo, beat-grid phase and meter estimation."""

import numpy as np
import librosa


def estimate_tempo(audio, sr, onsets=None):
    """Estimate BPM: ``librosa.feature.tempo`` prior, refined against onsets."""
    prior = float(np.asarray(librosa.feature.tempo(y=audio, sr=sr)).ravel()[0])
    if onsets is not None and len(onsets) >= 4:
        return refine_tempo(onsets, prior)
    return prior


def refine_tempo(onsets, prior, tol=0.15):
    """Refine a tempo prior to the beat period that best aligns onsets to an
    eighth-note grid. Returns BPM."""
    onsets = np.asarray(onsets, dtype=float)
    prior_period = 60.0 / prior
    best_period, best_err = None, np.inf
    for period in np.arange(prior_period * (1 - tol),
                            prior_period * (1 + tol),
                            prior_period * 0.005):
        grid = period / 2.0
        err = float(np.mean((onsets - np.round(onsets / grid) * grid) ** 2))
        if err < best_err:
            best_err, best_period = err, period
    return 60.0 / best_period if best_period else prior


def detect_meter(onsets, bpm):
    """Detect (numerator, denominator) from note-onset accents.

    Handles simple meters (2/4, 3/4, 4/4, 5/4, ...) and compound (6/8, 9/8,
    12/8). Falls back to (4, 4).
    """
    onsets = np.asarray(onsets, dtype=float)
    if len(onsets) < 16:
        return 4, 4
    beat_len = 60.0 / bpm
    beat_idx = np.round((onsets - onsets[0]) / beat_len).astype(int)
    n_beats = int(beat_idx.max()) + 1
    accent = np.zeros(n_beats)
    for b in beat_idx:
        if 0 <= b < n_beats:
            accent[b] += 1
    x = accent - accent.mean()
    scores = {}
    for lag in range(2, 9):
        if lag > n_beats // 2:
            break
        a, b = x[:-lag], x[lag:]
        denom = np.linalg.norm(a) * np.linalg.norm(b)
        scores[lag] = float(np.dot(a, b) / denom) if denom > 0 else 0.0
    best_lag = max(scores, key=scores.get) if scores else 4
    # octave-error disambiguation: 8/4 is usually 4/4 doubled, 6/4 -> 3/4, etc.
    while (best_lag % 2 == 0 and (best_lag // 2) in scores
           and scores[best_lag // 2] > 0.8 * scores[best_lag]):
        best_lag //= 2
    # 复合拍（/8）不自动检测：曾按 onset 三连音占比判复合拍，对 tempo 敏感
    # （八分音符 0.25/0.75 会被误判为三连音 1/3/2/3），已弃用，复合拍靠 --time-sig 手动指定。
    return best_lag, 4


def detect_downbeats(audio, sr, bpm):
    """Detect downbeat times [s], beats-per-bar and tempo from mono audio.

    Uses ``madmom_infer`` (pure-numpy reimplementation of madmom). The beat
    tracker runs *free* (no tempo constraint) so it finds the true tempo --
    this also corrects AMT's occasional double/half-tempo errors (e.g. a piece
    at 79 bpm mis-detected as 158). Returns ``(downbeats, beats_per_bar,
    tempo)``; on failure returns ``(empty, None, None)`` and the caller falls
    back to its own tempo/meter estimates.

    NOTE: ``audio`` must be 44.1kHz -- madmom-infer's ``RNNDownBeatProcessor``
    hard-codes ``sample_rate=44100`` and does not resample.
    """
    try:
        from madmom_infer.features.downbeats import (
            DBNDownBeatTrackingProcessor, RNNDownBeatProcessor)
    except Exception:
        return np.empty(0), None, None, np.empty(0)
    try:
        act = np.asarray(RNNDownBeatProcessor()(audio))
        dbn = DBNDownBeatTrackingProcessor(beats_per_bar=[2, 3, 4, 6], fps=100)
        beats = np.asarray(dbn(act))
    except Exception:
        return np.empty(0), None, None, np.empty(0)
    if beats.size == 0:
        return np.empty(0), None, None, np.empty(0)

    # 3/4 vs 6/4 disambiguation: a 6-beat bar is two 3-beat groups, so madmom's
    # 6/4 is often a *doubled* 3/4 (its onset/HMM fit can't tell the two apart).
    # When madmom reports 6 beats, re-decode as 3/4 and keep it if the downbeats
    # land on clearly stronger beats -- the downbeat/non-downbeat activation
    # separation is higher for the true meter (e.g. With All Your Heart: 1.82 for
    # 3/4 vs 1.58 for 6/4). Manual ``--time-sig 6/4`` still overrides.
    beats_per_bar = int(beats[:, 1].max())
    if beats_per_bar == 6:
        beats3 = np.asarray(DBNDownBeatTrackingProcessor(
            beats_per_bar=[3], fps=100)(act))
        if _downbeat_separation(act, beats3) > _downbeat_separation(act, beats):
            beats = beats3
            beats_per_bar = 3

    downbeats = beats[beats[:, 1] == 1, 0]

    # Tempo from the *downbeat* spacing, not the median inter-beat interval: the
    # latter carries a small systematic bias (~1.3% on With All Your Heart, 157.9
    # vs true ~160) that accumulates over a long piece into several beats of
    # drift, pushing notes off measure boundaries and leaving spurious rests.
    # A linear fit of the downbeat times recovers the steady tempo and cancels
    # that drift (the fixed output grid has to be a single constant tempo).
    if len(downbeats) >= 3:
        measure_period = float(np.polyfit(np.arange(len(downbeats)), downbeats, 1)[0])
        tempo = 60.0 * beats_per_bar / measure_period if measure_period > 0 else None
    else:
        ibi = np.diff(beats[:, 0])
        ibi = ibi[ibi > 0]
        tempo = 60.0 / float(np.median(ibi)) if len(ibi) else None
    return downbeats, beats_per_bar, tempo, beats[:, 0]


def _downbeat_separation(act, beats, fps=100):
    """Mean downbeat-activation at downbeats / at non-downbeats.

    Higher = the downbeats land on stronger beats, i.e. the meter interpretation
    is a better fit to the RNN's downbeat curve. Used to disambiguate 3/4 vs 6/4.
    """
    if beats.size == 0:
        return -1.0
    idx = lambda ts: np.clip((np.asarray(ts) * fps).astype(int), 0, act.shape[0] - 1)
    dbs = beats[beats[:, 1] == 1, 0]
    non = beats[beats[:, 1] != 1, 0]
    if len(dbs) == 0 or len(non) == 0:
        return 0.0
    a_db = float(act[idx(dbs), 1].mean())
    a_non = float(act[idx(non), 1].mean())
    return a_db / max(a_non, 1e-9)


def detect_downbeats_beatthis(audio, sr):
    """Detect downbeat times [s], beats-per-bar and tempo via BeatThis.

    BeatThis (CPJKU, ISMIR 2024) is a neural beat/downbeat tracker -- MIT license
    (code + weights, unlike madmom's CC BY-NC-SA weights), installs cleanly on
    Python 3.11 / numpy 2, and resamples any input sample rate internally (no
    44.1 kHz hard-code). Returns ``(downbeats, beats_per_bar, tempo)``; on
    failure returns ``(empty, None, None)`` so the caller falls back to
    madmom-infer / librosa.
    """
    try:
        import torch as _torch
        from beat_this.inference import Audio2Beats
    except Exception:
        return np.empty(0), None, None, np.empty(0)
    try:
        device = "cuda" if _torch.cuda.is_available() else "cpu"
        a2b = Audio2Beats(checkpoint_path="final0", device=device)
        beats, downbeats = a2b(audio, sr)
        beats = np.asarray(beats, dtype=float)
        downbeats = np.asarray(downbeats, dtype=float)
    except Exception:
        return np.empty(0), None, None, np.empty(0)
    if downbeats.size < 2:
        return np.empty(0), None, None, np.empty(0)

    bpb = _beats_per_bar(beats, downbeats)
    if downbeats.size >= 3:
        measure_period = float(np.polyfit(np.arange(len(downbeats)), downbeats, 1)[0])
        tempo = 60.0 * bpb / measure_period if measure_period > 0 else None
    else:
        ibi = np.diff(beats)
        tempo = 60.0 / float(np.median(ibi)) if len(ibi) else None
    return downbeats, bpb, tempo, beats


def _beats_per_bar(beats, downbeats):
    """Median number of beats between consecutive downbeats (rounded to int)."""
    counts = []
    for i in range(len(downbeats) - 1):
        c = int(np.sum((beats >= downbeats[i] - 1e-6) & (beats < downbeats[i + 1] - 1e-6)))
        if c > 0:
            counts.append(c)
    if not counts:
        return 4
    return int(round(float(np.median(counts))))


def detect_compound(onsets, downbeats, bpb, tempo):
    """Best-effort compound-meter (denominator 8) detection.

    Reconstructs beat positions from the downbeats and tests whether note onsets
    cluster at 1/3 and 2/3 of a beat (triplet / compound subdivision) rather
    than at 1/2 (simple / duple). Conservative: returns True only when the
    triplet subdivision clearly dominates, so it should not fire on simple
    meters. Not validated on a real 6/8 sample; ``--time-sig 6/8`` remains the
    reliable path (and always overrides).
    """
    if downbeats is None or len(downbeats) < 2 or not tempo or not bpb:
        return False
    onsets = np.asarray(onsets, dtype=float)
    downbeats = np.asarray(downbeats, dtype=float)
    beat_starts = []
    for i in range(len(downbeats) - 1):
        t0, t1 = downbeats[i], downbeats[i + 1]
        step = (t1 - t0) / bpb
        for j in range(bpb):
            beat_starts.append(t0 + j * step)
    beat_starts = np.asarray(beat_starts)
    if len(beat_starts) < 8:
        return False
    fracs = []
    for o in onsets:
        idx = int(np.searchsorted(beat_starts, o, side="right")) - 1
        if idx < 0 or idx >= len(beat_starts) - 1:
            continue
        span = beat_starts[idx + 1] - beat_starts[idx]
        if span <= 1e-9:
            continue
        fracs.append((o - beat_starts[idx]) / span)
    if len(fracs) < 16:
        return False
    fracs = np.asarray(fracs)
    triplet = ((np.abs(fracs - 1 / 3) < 0.12) | (np.abs(fracs - 2 / 3) < 0.12)).mean()
    duple = (np.abs(fracs - 0.5) < 0.12).mean()
    return triplet > 0.30 and triplet > 2.0 * duple
