"""Command-line interface."""

import argparse
from pathlib import Path

from .pipeline import transcribe_to_score


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="audio2score",
        description="Transcribe piano audio to MIDI and MusicXML.",
    )
    p.add_argument("input", help="input audio file (wav/flac/mp3/...)")
    p.add_argument("-o", "--out-dir", default=None,
                   help="output directory (default: next to the input file)")
    p.add_argument("--midi-only", action="store_true", help="only write MIDI, skip MusicXML")
    p.add_argument("--cpu", action="store_true", help="force CPU inference")
    p.add_argument("--hand-split", type=int, default=60,
                   help="MIDI pitch that splits LH/RH (default 60 = C4)")
    p.add_argument("--hand-split-method", choices=["dp", "cluster"], default="dp",
                   help="LH/RH split method: dp (time-varying register, default) or "
                        "cluster (local k-means)")
    p.add_argument("--cluster-window", type=float, default=4.0,
                   help="cluster split window size in measures (default 4)")
    p.add_argument("--downbeat-method", choices=["madmom", "beatthis"], default="madmom",
                   help="beat/downbeat tracker: madmom (default) or beatthis")
    p.add_argument("--tempo", type=float, default=None, help="force BPM (else auto-detect)")
    p.add_argument("--time-sig", type=str, default=None,
                   help='time signature, e.g. "3/4" or "6/8" (else auto-detect simple meters)')
    p.add_argument("--key", dest="key_spec", type=str, default=None,
                   help='key: int sharps/flats (e.g. 2) or a name (e.g. "D", "b")')
    p.add_argument("--no-staccato", action="store_true",
                   help="do not write staccato marks (default: on; needs key-off "
                        "durations, so it is conservative)")
    p.add_argument("--no-slurs", action="store_true",
                   help="do not write phrase slurs (default: on)")
    p.add_argument("--no-arpeggio", action="store_true",
                   help="do not collapse rolled chords into arpeggio marks (default: on)")
    p.add_argument("--accents", action="store_true",
                   help="write accents on velocity peaks (off by default)")
    p.add_argument("--dynamics", action="store_true",
                   help="write p/mp/mf/f per section (off by default)")
    p.add_argument("--ottava", action="store_true",
                   help="write 8va/8vb for sustained high/low passages (off by default)")
    p.add_argument("--clef-changes", action="store_true",
                   help="switch clef for passages that sit in the other staff's range")
    p.add_argument("--octave-clef", action="store_true",
                   help="write 8va/8vb/15ma/15mb octave clefs for far-out passages "
                        "(only takes effect with --clef-changes)")
    p.add_argument("--music-box", action="store_true",
                   help="music-box mode: partial-tracking AMT -> MIDI only (GM 10 "
                        "Music Box), for import into FairyMusicBox. Ignore for piano.")
    args = p.parse_args(argv)

    inp = Path(args.input)
    out_dir = Path(args.out_dir) if args.out_dir else inp.parent
    device = "cpu" if args.cpu else None

    try:
        res = transcribe_to_score(
            str(inp), out_dir, midi_only=args.midi_only, device=device,
            hand_split=args.hand_split, tempo=args.tempo, time_sig=args.time_sig,
            key_spec=args.key_spec, hand_split_method=args.hand_split_method,
            cluster_window=args.cluster_window, downbeat_method=args.downbeat_method,
            staccato=not args.no_staccato, slurs=not args.no_slurs,
            arpeggio=not args.no_arpeggio,
            accents=args.accents, dynamics=args.dynamics, ottava=args.ottava,
            clef_changes=args.clef_changes, octave_clef=args.octave_clef,
            music_box=args.music_box,
        )
    except FileNotFoundError as e:
        print(e)
        return 1
    for kind, path in res.items():
        if kind == "tempo":
            print(f"[tempo] {path:.1f} bpm")
        elif kind == "time_sig":
            num, den = path
            print(f"[time_sig] {num}/{den} (also written to <stem>_timesig.txt)")
        else:
            print(f"[{kind}] {path}")
    return 0
