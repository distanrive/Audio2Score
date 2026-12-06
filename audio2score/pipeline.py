"""End-to-end pipeline: audio -> MIDI -> MusicXML (piano) / MIDI (music box)."""

from pathlib import Path

from . import audio as audio_utils
from . import tempo as tempo_utils
from .transcribe import PianoAMT
from .musicbox import MusicBoxAMT, DEFAULT_NOTE_WHITELIST, DEFAULT_MIN_GAP_SEC
from .notation import midi_to_musicxml


def transcribe_to_score(audio_path, out_dir, *, midi_only=False, musicxml_only=False,
                        device=None, hand_split=60, tempo=None, time_sig=None,
                        key_spec=None, hand_split_method="dp", cluster_window=4.0,
                        downbeat_method="madmom", staccato=True, slurs=True,
                        arpeggio=True, accents=False, dynamics=False, ottava=False,
                        clef_changes=False, octave_clef=False, music_box=False,
                        music_box_notes=DEFAULT_NOTE_WHITELIST,
                        music_box_min_gap=DEFAULT_MIN_GAP_SEC):
    """Transcribe ``audio_path`` to MIDI and/or MusicXML.

    Piano mode (default) keeps both MIDI and MusicXML (``midi_only`` /
    ``musicxml_only`` trim one side); it returns a dict of generated paths plus
    ``tempo``.

    ``music_box=True`` switches to the partial-tracking AMT in
    :mod:`audio2score.musicbox` (music boxes / celestas / glockenspiels -- pure
    tones), and produces **MIDI only** (no MusicXML, no preview): the MIDI is the
    deliverable, imported into a music-box editor such as FairyMusicBox.

    ``music_box_notes`` is the exact set of playable MIDI notes (a whitelist with
    gaps, default = the 30-note movement); notes not in it are dropped.
    ``music_box_min_gap`` merges same-pitch notes starting closer than that many
    seconds, and note timing is quantized onto a 16th-note grid.

    ``downbeat_method`` picks the beat/downbeat tracker: ``"madmom"`` (default,
    madmom-infer RNN + DBN) or ``"beatthis"`` (CPJKU neural tracker, MIT).
    """
    audio_path = Path(audio_path)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = audio_path.stem
    midi_path = out_dir / f"{stem}.mid"

    if music_box:
        amt_model = MusicBoxAMT(note_whitelist=music_box_notes,
                                min_gap_sec=music_box_min_gap)
        res = amt_model.transcribe_file(str(audio_path), str(midi_path), tempo=tempo)
        # Music box: MIDI is the final product. No MusicXML, no preview.
        return {"tempo": res["tempo"], "midi": str(midi_path),
                "time_sig": res.get("time_sig")}

    amt_model = PianoAMT(device=device)
    res = amt_model.transcribe_file(str(audio_path), str(midi_path), tempo=tempo)
    bpm = res["tempo"]

    result = {"tempo": bpm}
    if not musicxml_only:
        result["midi"] = str(midi_path)
    if not midi_only:
        y, sr = audio_utils.load_audio(str(audio_path))
        # downbeat detection needs 44.1kHz (madmom-infer hard-codes it); BeatThis
        # resamples internally so it also accepts 44.1k.
        y44, _ = audio_utils.load_audio(str(audio_path), target_sr=44100)
        if downbeat_method == "beatthis":
            downbeats, beats_per_bar, detected_tempo, beats = tempo_utils.detect_downbeats_beatthis(y44, 44100)
        else:
            downbeats, beats_per_bar, detected_tempo, beats = tempo_utils.detect_downbeats(y44, 44100, bpm)
        # the beat tracker's tempo is more reliable than AMT/librosa; use it to
        # correct double/half-tempo mis-detections (e.g. 79 bpm -> 158).
        if detected_tempo is not None:
            bpm = float(detected_tempo)
            result["tempo"] = bpm
        xml_path = out_dir / f"{stem}.musicxml"
        midi_to_musicxml(str(midi_path), str(xml_path), audio=y, sr=sr,
                         hand_split=hand_split, tempo=bpm, time_sig=time_sig,
                         key_spec=key_spec, downbeats=downbeats, beats=beats,
                         beats_per_bar=beats_per_bar,
                         hand_split_method=hand_split_method,
                         cluster_window=cluster_window,
                         staccato=staccato, slurs=slurs, arpeggio=arpeggio,
                         accents=accents, dynamics_on=dynamics, ottava=ottava,
                         clef_changes=clef_changes, octave_clef=octave_clef)
        result["musicxml"] = str(xml_path)
        if musicxml_only:
            midi_path.unlink(missing_ok=True)
    return result
