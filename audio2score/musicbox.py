"""Music-box audio -> MIDI transcription (spectral partial tracking).

Why this is separate from ``transcribe.py``: music-box tines are nearly *pure
tones* (no harmonic series), while the ByteDance piano AMT matches a "fundamental
+ harmonic template" assumption. Feed it a pure tone and it has no harmonic
series to latch onto -- which is exactly why "filter the audio then run ByteDance"
still transcribed badly. A struck tine shows up in the spectrum as a *single
isolated peak*; polyphony (two or more tines plucked together) is just several
peaks. So the right method is partial tracking: find spectral peaks, track their
onset/offset, quantize to notes. This mirrors ``librosa.piptrack``'s peak-picking
(STFT local maxima + parabolic interpolation), but with explicit onset/offset
thresholds for the music-box-specific post-processing below.

Music-box-specific post-processing (all of it is required, or the MIDI is dirty):

  * **Sympathetic resonance** -- striking one tine excites neighbouring tines at
    low amplitude and short length. Filtered with (a) a global amplitude floor,
    (b) a *co-occurrence* rule (a peak sounding within ``res_win`` of another
    peak ``>= res_db`` louder is treated as resonance), (c) a *minimum note
    length*, and (d) an *octave-overtone* rule (a peak exactly one/two octaves
    above a concurrent note and >= 6 dB quieter is that tine's 2f/4f partial).
  * **Long decay tails** -- a tine keeps ringing after the note has ended. The
    note's offset is taken when its envelope drops ``OFFSET_DB`` below its own
    peak, *not* when the peak finally vanishes.
  * **Pitch drift** -- high tines are often a few tens of cents sharp. Each
    note's pitch is the *median* frequency of its loud, stable segment, then
    rounded to the nearest 12-EDO semitone (i.e. within +/-50 cents), instead of
    snapping to a strict harmonic-template pitch.
  * **Movement fit** -- a 30-note movement is a *specific whitelist* of MIDI
    notes, not a continuous range (C3, D3, G3, A3, B3, C4, D4, then a full
    chromatic E4..C6 with the black keys, then D6, E6; the editor labels it in C
    major, black keys as sharps). Notes not on the movement are *deleted*. On/off
    times are *soft-quantized* (only notes already near a 16th-note grid line are
    snapped; arpeggios and rubato keep their real times) and same-pitch
    re-strikes merged -- a re-struck note is anchored at the envelope *trough*
    (the actual strike), not the recovery point. No transposition, no octave
    folding -- the pitch is kept exactly as transcribed or dropped.
"""

import numpy as np
import librosa
import pretty_midi

from . import audio as audio_utils
from . import tempo as tempo_utils

# STFT parameters. ``blackmanharris`` keeps side lobes ~-92 dB so the Hann
# side-lobes of a loud note never register as spurious "resonance" peaks; a pure
# tone's main lobe is still a single clean maximum.
N_FFT = 4096
HOP = 256                       # 16 ms at 16 kHz -> onset/offset resolution
WINDOW = "blackmanharris"

# Frequency range of interest: C3 (130.8 Hz, the movement's lowest note) .. well
# above E6 (1318.5 Hz, the highest). The floor sits below C3 with margin so the
# low-comb tines are picked up; the ceiling is generous and the whitelist drops
# anything above E6 anyway.
DEFAULT_FMIN = 120.0
DEFAULT_FMAX = 4000.0

# 30-note music-box movement: a *specific whitelist* of MIDI notes, not a
# continuous range. The editor (FairyMusicBox) labels it in C major, so naturals
# use the C-major letter names and black keys are spelled as sharps. The set is
# C3, D3, G3, A3, B3, C4, D4, then the *full chromatic* E4..C6 (black keys
# included), then D6, E6 -- 30 notes with gaps at the extremes (no C#3..F#3,
# no F6..B6). A note is kept only if it is in this set; anything else is deleted
# (never folded, never snapped).
DEFAULT_NOTE_WHITELIST = frozenset({
    48, 50,                       # C3, D3
    55, 57, 59,                   # G3, A3, B3
    60, 62,                       # C4, D4
    64, 65, 66, 67, 68, 69, 70, 71,     # E4 F4 F#4 G4 G#4 A4 A#4 B4
    72, 73, 74, 75, 76, 77, 78, 79,     # C5 C#5 D5 D#5 E5 F5 F#5 G5
    80, 81, 82, 83, 84,                 # G#5 A5 A#5 B5 C6
    86, 88,                       # D6, E6
})
DEFAULT_MIN_GAP_SEC = 0.05                   # merge same-pitch notes starting closer than this
DEFAULT_SUBDIV = 4                           # 16th-note quantization grid
DEFAULT_KEY_NUMBER = 0                       # MIDI key signature = C major (0 sharps/flats)

MAX_PEAKS_PER_FRAME = 16        # polyphony is small; cap per-frame candidates
GAP_FRAMES = 2                  # allow a peak to dip below threshold for 2 frames


class MusicBoxAMT:
    """Partial-tracking AMT for music boxes / celestas / glockenspiels.

    All thresholds are relative to the loudest peak in the clip, so the result
    does not depend on the recording's absolute level. Parameters are exposed on
    the constructor so the synthetic self-test can probe the filters directly.
    """

    def __init__(self, *, min_amp_db=-40.0, min_note_db=-30.0, res_db=15.0,
                 res_win=0.15, min_note_sec=0.06, offset_db=-25.0, reonset_db=8.0,
                 fmin=DEFAULT_FMIN, fmax=DEFAULT_FMAX,
                 note_whitelist=DEFAULT_NOTE_WHITELIST,
                 min_gap_sec=DEFAULT_MIN_GAP_SEC, subdiv=DEFAULT_SUBDIV,
                 snap_frac=0.2, key_number=DEFAULT_KEY_NUMBER):
        self.min_amp_db = min_amp_db      # peak-detection floor vs global peak
        self.min_note_db = min_note_db    # a *note* must be this loud vs global peak
        self.res_db = res_db              # resonance: quieter-than-concurrent gate (dB)
        self.res_win = float(res_win)     # resonance: onset window for that gate (s)
        self.min_note_sec = min_note_sec  # reject sympathetic blips
        self.offset_db = offset_db        # offset when envelope drops this far
        self.reonset_db = reonset_db      # envelope re-attack => new note
        self.fmin = fmin
        self.fmax = fmax
        # music-box movement fit: the set of playable MIDI notes (a whitelist with
        # gaps), the minimum re-strike gap, and the quantization grid.
        self.note_whitelist = frozenset(note_whitelist) if note_whitelist else None
        self.min_gap_sec = float(min_gap_sec) if min_gap_sec is not None else None
        self.subdiv = int(subdiv) if subdiv is not None else None
        self.snap_frac = float(snap_frac)  # soft-quantize: snap if within this fraction of a grid step
        # MIDI key signature (sharps/flats): 0 = C major. The movement's notes are
        # labelled in C major (sharps, no flats), so the meta says C.
        self.key_number = int(key_number)

    # ------------------------------------------------------------------
    def transcribe(self, y, sr=16000, midi_path=None, tempo=None):
        """Transcribe mono audio samples to note events (and optional MIDI).

        Returns ``{'note_events', 'tempo', 'time_sig'}``. ``note_events`` are
        dicts ``{'onset_time', 'offset_time', 'midi_note', 'velocity'}``; when a
        ``midi_path`` is given it also writes the MIDI plus a sidecar
        ``<stem>_timesig.txt`` with the detected meter, so the user can set the
        time signature manually in an editor that ignores the MIDI meta.
        """
        y = audio_utils.resample(y, sr)   # -> TARGET_SR (16 kHz)
        sr = audio_utils.TARGET_SR
        if y.ndim > 1:
            y = y.mean(axis=0)

        mag = np.abs(librosa.stft(y, n_fft=N_FFT, hop_length=HOP,
                                  window=WINDOW, center=True))
        freqs = librosa.fft_frequencies(sr=sr, n_fft=N_FFT)
        n_frames = mag.shape[1]
        times = librosa.frames_to_time(np.arange(n_frames), sr=sr, hop_length=HOP)

        global_peak = float(mag.max())
        if global_peak <= 1e-12:
            bpm = float(tempo) if tempo else 120.0
            if midi_path is not None:
                _write_midi([], midi_path, bpm, key_number=self.key_number)
                _write_timesig_file(midi_path, 4, 4, bpm)
            return {"note_events": [], "tempo": bpm, "time_sig": (4, 4)}

        amp_floor = 10 ** (self.min_amp_db / 20.0) * global_peak

        # 1) find peaks per frame -> 2) link into tracks -> 3) segment into notes
        frames_peaks = [
            _frame_peaks(mag[:, t], freqs, sr, amp_floor, self.fmin, self.fmax)
            for t in range(n_frames)
        ]
        tracks = _link_peaks(frames_peaks, sr)

        candidates = []
        for track in tracks:
            candidates.extend(_segment_track(track, mag, times, sr, self.offset_db,
                                             self.reonset_db, self.min_note_sec,
                                             self.fmin, self.fmax))

        note_events = _finalize(candidates, global_peak, self.min_note_db,
                                self.res_db, self.res_win)

        # tempo from the *raw* onsets, before quantization snaps them to a grid.
        onsets = [e["onset_time"] for e in note_events]
        bpm = tempo if tempo is not None else (
            tempo_utils.estimate_tempo(y, sr, onsets) if onsets else 120.0)

        note_events = _postprocess(note_events, self.note_whitelist,
                                   self.min_gap_sec, bpm, self.subdiv,
                                   self.snap_frac)

        numerator = denominator = 4
        if midi_path is not None:
            onsets_q = sorted({e["onset_time"] for e in note_events})
            numerator, denominator = tempo_utils.detect_meter(onsets_q, bpm)
            _write_midi(note_events, midi_path, bpm,
                        numerator=numerator, denominator=denominator,
                        key_number=self.key_number)
            _write_timesig_file(midi_path, numerator, denominator, bpm)

        return {"note_events": note_events, "tempo": bpm,
                "time_sig": (numerator, denominator)}

    def transcribe_file(self, audio_path, midi_path, tempo=None):
        y, sr = audio_utils.load_audio(audio_path)
        return self.transcribe(y, sr=sr, midi_path=midi_path, tempo=tempo)


# --------------------------------------------------------------------- peak picking

def _refine_freq(mag_col, k, freqs, sr):
    """Parabolic interpolation of a magnitude peak at bin ``k`` -> sub-bin Hz.

    Same idea as librosa's internal ``_parabolic_interpolation``: fit a parabola
    through the peak and its two neighbours; the vertex is the true peak.
    """
    if k <= 0 or k >= mag_col.shape[0] - 1:
        return float(freqs[k])
    a, b, c = mag_col[k - 1], mag_col[k], mag_col[k + 1]
    denom = a - 2.0 * b + c
    if abs(denom) < 1e-12:
        return float(freqs[k])
    shift = 0.5 * (a - c) / denom
    return float(freqs[k] + shift * (sr / N_FFT))


def _frame_peaks(mag_col, freqs, sr, amp_floor, fmin, fmax):
    """Local-maxima peaks of one STFT frame, above ``amp_floor``, in range."""
    n = mag_col.shape[0]
    if n < 3:
        return []
    is_peak = np.zeros(n, dtype=bool)
    is_peak[1:-1] = (mag_col[1:-1] > mag_col[:-2]) & (mag_col[1:-1] >= mag_col[2:])
    idx = np.nonzero(is_peak)[0]
    if idx.size == 0:
        return []
    f = freqs[idx]
    keep = (f >= fmin) & (f <= fmax) & (mag_col[idx] >= amp_floor)
    idx = idx[keep]
    if idx.size == 0:
        return []
    mags = mag_col[idx]
    order = np.argsort(mags)[::-1][:MAX_PEAKS_PER_FRAME]
    out = []
    for i in order:
        k = idx[i]
        out.append((_refine_freq(mag_col, k, freqs, sr), float(mag_col[k])))
    return out


# --------------------------------------------------------------------- tracking

def _link_peaks(frames_peaks, sr, gap_frames=GAP_FRAMES, rel_tol=0.02):
    """Greedily link per-frame peaks into time-continuous partial tracks.

    Each track is a list of ``(frame, freq_hz, mag)``. A peak joins the nearest
    open track within ``max(2 bins, rel_tol * freq)`` of its last frequency; the
    tolerance is loose enough for interpolation jitter but far below a semitone,
    so two distinct (diatonic) tines never merge.
    """
    tracks = []
    open_ids = []
    two_bins = 2.0 * (sr / N_FFT)
    for t, peaks in enumerate(frames_peaks):
        if not peaks:
            continue
        unmatched = list(range(len(peaks)))
        for ti in list(open_ids):
            tr = tracks[ti]
            lf, lfreq, lmag = tr[-1]
            if t - lf > gap_frames + 1:
                continue
            best_j, best_d = None, float("inf")
            for j in unmatched:
                d = abs(peaks[j][0] - lfreq)
                if d < best_d:
                    best_d, best_j = d, j
            if best_j is not None and best_d <= max(two_bins, rel_tol * lfreq):
                tr.append((t, peaks[best_j][0], peaks[best_j][1]))
                unmatched.remove(best_j)
        for j in unmatched:
            tracks.append([(t, peaks[j][0], peaks[j][1])])
            open_ids.append(len(tracks) - 1)
        open_ids = [ti for ti in open_ids if t - tracks[ti][-1][0] <= gap_frames + 1]
    return tracks


# --------------------------------------------------------------------- segmentation

def _midi_from_freq(freq):
    return int(round(69.0 + 12.0 * np.log2(max(freq, 1e-9) / 440.0)))


def _segment_track(track, mag, times, sr, offset_db, reonset_db, min_note_sec,
                   fmin, fmax):
    """Split one partial track into notes with onset/offset/re-onset.

    The track's *reference pitch* is the median frequency of its loud (stable)
    portion -- robust against the sharp high tines and any per-frame jitter. The
    note *offset* is read from the raw magnitude envelope at that frequency, so a
    long decay tail is cut at ``offset_db`` below the note's own peak rather than
    waiting for the peak to vanish. Re-struck repeated notes split on an envelope
    re-attack of ``reonset_db``.
    """
    frames = [p[0] for p in track]
    freqs = [p[1] for p in track]
    mags = [p[2] for p in track]
    peak_mag = max(mags)

    loud = [f for f, m in zip(freqs, mags) if m >= 0.5 * peak_mag]
    freq_ref = float(np.median(loud)) if loud else float(np.median(freqs))
    if not (fmin <= freq_ref <= fmax):
        return []
    midi_ref = _midi_from_freq(freq_ref)
    if midi_ref < 0 or midi_ref > 127:
        return []

    bin_ = int(round(freq_ref * N_FFT / sr))
    bin_ = int(min(max(bin_, 1), mag.shape[0] - 2))
    f0 = frames[0]
    # Bound the envelope to the track's *own* extent. A 1-2 frame "fragment" track
    # (attack-transient leakage) must not be allowed to sample a long tail -- if it
    # did, its bin would overlap a real note's decay and turn the fragment into a
    # full-length ghost note. The real note's -25 dB offset lies *above* the -40 dB
    # detection floor, so the track's matched frames already span it.
    f1 = frames[-1] + 1
    env = mag[bin_, f0:f1].astype(float)

    off_thr = peak_mag * 10 ** (offset_db / 20.0)
    reo_dip = 10 ** (-abs(reonset_db) / 20.0)     # how far below the running peak = a dip
    reo_attack = 10 ** (abs(reonset_db) / 20.0)   # how far above a trough = a re-attack

    # State machine over the envelope: a note opens on a rising edge above
    # ``off_thr``, closes when the envelope falls below ``off_thr``, and splits
    # into a new note on a *re-attack* (envelope dips reonset_db below its running
    # peak, then recovers reonset_db above the trough). The initial attack rise
    # never dips, so it stays a single onset -- unlike a naive "rose vs last few
    # frames" test, which fires once per frame while the window is still filling.
    notes = []
    n = len(env)
    i = 0
    while i < n:
        if env[i] < off_thr:
            i += 1
            continue
        onset = i
        peak = env[i]
        trough = None
        i += 1
        while i < n and env[i] >= off_thr:
            v = env[i]
            if v > peak:
                peak = v
            if trough is None:
                if v < peak * reo_dip:
                    trough = i
            else:
                if v < env[trough]:
                    trough = i
                elif v >= env[trough] * reo_attack:
                    seg_peak = float(env[onset:trough + 1].max())
                    if (trough - onset + 1) * HOP / sr >= min_note_sec:
                        notes.append((onset, trough, seg_peak))
                    # the re-strike happens at the dip's *trough*, not at the
                    # recovery point (which is reonset_db above it and arrives
                    # many frames later). Anchoring to the trough keeps re-struck
                    # repeated notes on time instead of ~50-70ms late.
                    onset = trough
                    peak = v
                    trough = None
            i += 1
        offset = max(i - 1, onset)
        seg_peak = float(env[onset:offset + 1].max())
        if (offset - onset + 1) * HOP / sr >= min_note_sec:
            notes.append((onset, offset, seg_peak))

    out = []
    for onset, offset, seg_peak in notes:
        onset_sec = float(times[f0 + onset])
        offset_sec = float(times[f0 + offset]) + HOP / sr
        out.append((onset_sec, offset_sec, midi_ref, seg_peak, freq_ref))
    return out


# --------------------------------------------------------------------- filtering

def _velocity(peak, global_peak):
    """Map a note's peak magnitude to a MIDI velocity (log, 40..127)."""
    ratio = peak / max(global_peak, 1e-12)
    vel = 104.0 + 20.0 * np.log10(max(ratio, 1e-6))
    return int(round(float(np.clip(vel, 40.0, 127.0))))


def _postprocess(events, note_whitelist, min_gap_sec, bpm, subdiv, snap_frac=0.2):
    """Fit raw note events to the music-box movement before writing the MIDI.

    The playable set is a *whitelist of MIDI notes* (with gaps), so a note is kept
    only if its pitch is in ``note_whitelist``. Anything else is *deleted* (never
    folded to a nearby note, never re-pitched). On/off times are then soft-
    quantized onto a grid and close re-strikes merged.
    """
    if not events:
        return events

    out = []
    for e in events:
        m = int(e["midi_note"])
        if note_whitelist is not None and m not in note_whitelist:
            continue                      # not on the movement -> delete
        out.append(dict(e))

    out = _quantize(out, bpm, subdiv, snap_frac)
    return _merge_close_notes(out, min_gap_sec)


def _quantize(events, bpm, subdiv, snap_frac=0.2):
    """Soft-quantize note on/off times to a ``subdiv``-steps-per-quarter grid.

    Only notes whose onset is already within ``snap_frac`` of a grid step are
    snapped; everything else keeps its raw time. Music boxes play arpeggios
    (rolled chords) and rubato that are legitimately *off* the grid, so hard-
    snapping all notes corrupts them. The grid is anchored to the earliest onset.
    """
    if not events or not bpm or subdiv is None:
        return events
    grid = (60.0 / bpm) / subdiv
    t0 = min(e["onset_time"] for e in events)
    tol = snap_frac * grid

    out = []
    for e in events:
        on = e["onset_time"]
        off = e["offset_time"]
        k = round((on - t0) / grid)
        snap = k * grid + t0
        if abs(snap - on) <= tol:
            on = snap
            off = round((e["offset_time"] - t0) / grid) * grid + t0
            if off - on < grid:
                off = on + grid
        out.append(dict(e, onset_time=round(on, 4), offset_time=round(off, 4)))

    # never overrun the next onset (keep the earlier note from overlapping)
    out.sort(key=lambda e: e["onset_time"])
    for i in range(len(out) - 1):
        if out[i]["offset_time"] > out[i + 1]["onset_time"]:
            out[i]["offset_time"] = out[i + 1]["onset_time"]
    return out


def _merge_close_notes(events, min_gap_sec):
    """Merge same-pitch notes that start closer than ``min_gap_sec`` apart.

    A repeated tine strike can show up as two onsets a frame or two apart; the
    music box cannot physically re-strike that fast, so keep the earlier onset
    and the later offset (the louder velocity wins).
    """
    if not events or min_gap_sec is None:
        return events
    events = sorted(events, key=lambda e: (e["onset_time"], e["midi_note"]))
    merged = []
    for e in events:
        if (merged and merged[-1]["midi_note"] == e["midi_note"]
                and e["onset_time"] - merged[-1]["onset_time"] < min_gap_sec):
            merged[-1]["offset_time"] = max(merged[-1]["offset_time"], e["offset_time"])
            merged[-1]["velocity"] = max(merged[-1]["velocity"], e["velocity"])
        else:
            merged.append(dict(e))
    return merged


def _finalize(candidates, global_peak, min_note_db, res_db, res_win=0.15):
    """Apply the note-level amplitude gate + resonance gate and build note dicts."""
    if not candidates:
        return []
    note_floor = 10 ** (min_note_db / 20.0) * global_peak
    res_lin = 10 ** (res_db / 20.0)
    oct_lin = 10 ** (6.0 / 20.0)   # octave overtone: drop if 6 dB quieter than the fundamental
    align_win = float(res_win)    # onset window for the quieter-than-concurrent gate

    cands = sorted(candidates, key=lambda c: c[0])
    n = len(cands)
    keep = [True] * n
    for i, (onset, offset, midi, peak, freq_ref) in enumerate(cands):
        if peak < note_floor:
            keep[i] = False
            continue
        # sympathetic resonance: a peak sounding at (nearly) the same time as a
        # peak >= res_db louder is the quieter tine being excited, not a struck note.
        concurrent = 0.0
        oct_below = 0.0
        for j, (o2, e2, m2, p2, _f2) in enumerate(cands):
            if j == i:
                continue
            if abs(o2 - onset) <= align_win:
                if p2 > concurrent:
                    concurrent = p2
                # octave overtone: track the loudest note exactly one/two octaves
                # below this one (the tine rings its 2f/4f partial).
                if m2 in (midi - 12, midi - 24) and p2 > oct_below:
                    oct_below = p2
        if concurrent > 0.0 and peak * res_lin < concurrent:
            keep[i] = False
        elif oct_below > 0.0 and peak * oct_lin < oct_below:
            keep[i] = False

    events = []
    for i, (onset, offset, midi, peak, freq_ref) in enumerate(cands):
        if not keep[i]:
            continue
        offset = max(offset, onset + 0.03)
        events.append({
            "onset_time": round(onset, 4),
            "offset_time": round(offset, 4),
            "midi_note": int(midi),
            "velocity": _velocity(peak, global_peak),
        })
    return events


def _write_midi(note_events, midi_path, bpm, program=10, name="Music Box",
                numerator=4, denominator=4, key_number=0):
    """Write a clean single-track MIDI (GM program 10 = Music Box).

    The time signature is written explicitly from the auto-detected meter (so the
    editor does not fall back to pretty_midi's hard-wired 4/4 default), and the key
    signature is written as ``key_number`` (0 = C major -- the movement is labelled
    in C major, black keys as sharps).
    """
    pm = pretty_midi.PrettyMIDI(initial_tempo=float(bpm))
    pm.time_signature_changes.append(pretty_midi.TimeSignature(numerator, denominator, 0.0))
    pm.key_signature_changes.append(pretty_midi.KeySignature(key_number, 0.0))
    inst = pretty_midi.Instrument(program=program, name=name)
    for e in note_events:
        inst.notes.append(pretty_midi.Note(
            velocity=e["velocity"], pitch=e["midi_note"],
            start=e["onset_time"], end=e["offset_time"]))
    pm.instruments.append(inst)
    pm.write(midi_path)


def _write_timesig_file(midi_path, numerator, denominator, bpm):
    """Write the detected meter + tempo to a sidecar ``<stem>_timesig.txt``.

    Some music-box editors ignore the MIDI time-signature meta event, so the user
    has to type the meter in by hand; this file makes that a copy-and-paste step.
    """
    txt_path = str(midi_path)
    if txt_path.lower().endswith(".mid"):
        txt_path = txt_path[:-4]
    txt_path += "_timesig.txt"
    # utf-8-sig (with BOM) so Windows Notepad shows the Chinese labels correctly.
    with open(txt_path, "w", encoding="utf-8-sig") as fh:
        fh.write(f"拍号: {numerator}/{denominator}\n")
        fh.write(f"tempo: {bpm:.1f} BPM\n")
