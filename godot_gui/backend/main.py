"""Audio2Score 后端：WebSocket 服务，桥接 Godot 前端与 audio2score 转录引擎。

与前端 NetClient（GDScript Autoload）通过 JSON 文本帧通信。两个业务动作：

  1. `transcribe`：音频 → （AMT）MIDI → 节拍检测 → 记谱 → MuseScore 预览 PNG。
  2. `renotate`：**不重跑 AMT**，直接用已缓存的 MIDI + 节拍，只重跑记谱层
     （``audio2score.notation.midi_to_musicxml``）并重渲染预览 —— 这是前端
     「实时调参预览」的后端支撑（实测记谱 0.4s + 渲染 0.9s）。
  3. `open_musescore`：在 MuseScore 4 里打开某份 MusicXML，方便人工微调。

协议（相对模板新增的）：
  后端 -> 前端：
    {"type":"a2s_log","level":"info|ok|warn|error","message":"..."}   日志
    {"type":"a2s_progress","label":"...","value":-1|0..100}          进度（-1 = 不确定）
    {"type":"a2s_done","tempo":...,"midi":...,"musicxml":...,"pngs":[...],
     "elapsed":...,"meta":{...}}
    {"type":"a2s_notation_done","musicxml":...,"pngs":[...],"tempo":...,
     "elapsed":...,"saved":bool,"meta":{...}}
    {"type":"a2s_error","message":"..."}
  前端 -> 后端：
    {"type":"command","id":N,"cmd":"transcribe","args":{"audio":...,"time_sig":...,
     "key_spec":...,"hand_split":...,"hand_split_method":...,"cluster_window":...}}
    {"type":"command","id":N,"cmd":"renotate","args":{"midi":...,"audio":...,
     "save":bool,"time_sig":...,"key_spec":...,"hand_split":...,
     "hand_split_method":...,"cluster_window":...}}
    {"type":"command","id":N,"cmd":"open_musescore","args":{"musicxml":...}}

为什么 `transcribe` 这里自己串「AMT → 节拍 → 记谱」而不是直接调
``pipeline.transcribe_to_score`` 一次到底：
  * 需要拿到 **downbeats / beats_per_bar** 缓存起来，供 `renotate` 复用（pipeline 不返回它们，
    重算一次 madmom 要 8 秒）；
  * ``notation.midi_to_musicxml`` 里 ``beats_per_bar`` 只会在 ``time_sig is None`` 时覆盖分子
    （见 notation.py 的 "correct octave mis-detections" 那段），显式拍号不受影响；但 ``beats_per_bar``
    同时是逐拍锚定「倍频错误」信任检查的输入，所以显式拍号时也要原样传进去。
  这两点都只能在调用层解决；`audio2score/` 核心包不动。

启动：由 Godot 的 BackendLauncher 按 project.godot 的 [backend] 段自动拉起
（python 指向 audio2score conda 环境），无需手动开。
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import glob
import json
import os
import re
import subprocess
import sys
import time

import websockets
from websockets.exceptions import ConnectionClosed

# 本文件位于 <Audio2Score>/godot_gui/backend/main.py，往上两级是 Audio2Score 根目录，
# audio2score 包就在那里。用 __file__ 定位，与后端被从哪个目录拉起无关。
AUDIO2SCORE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if AUDIO2SCORE_DIR not in sys.path:
    sys.path.insert(0, AUDIO2SCORE_DIR)

from audio2score import audio as a2s_audio                    # noqa: E402
from audio2score import tempo as a2s_tempo                    # noqa: E402
from audio2score.notation import midi_to_musicxml             # noqa: E402
from audio2score.pipeline import transcribe_to_score          # noqa: E402

# MuseScore 4 可执行文件：把 MusicXML 导成 PNG 给前端预览。没有就不出预览图，
# 但仍返回 MIDI / MusicXML（用户可在 MuseScore 里打开微调）。
MUSESCORE_EXE = r"C:\Program Files\MuseScore 4\bin\MuseScore4.exe"

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
SERVER_NAME = "audio2score-backend"
BACKEND_VERSION = "0.2"
MAX_LOG_BYTES = 2 * 1024 * 1024     # 日志超过这个大小就轮转一次，避免长期运行无限膨胀
DEFAULT_LINGER_SEC = 5.0            # 最后一个客户端断开后，等这么久还没人来就连自己一起收掉
DEFAULT_NO_CLIENT_TIMEOUT_SEC = 60.0

# 进度条的阶段刻度（AMT 占大头，但没法在里面报进度，所以那一段用 -1 = 不确定）
_P_AMT = -1
_P_BEATS = 55
_P_NOTATE = 80
_P_RENDER = 92
_P_DONE = 100

_log_handle = None

# ---- 客户端与生命周期 ----
# 每个前端连接是一个独立的 Session（互不共享状态），所以「多个前端同时开着」本身是安全的。
# 真正需要管的是**进程归属**：前端 A 退出时不该把前端 B 正在用的后端一起带走。
_clients: set = set()
_had_client = False
_exit_with_last_client = False
_linger_sec = DEFAULT_LINGER_SEC
_no_client_timeout = DEFAULT_NO_CLIENT_TIMEOUT_SEC
_linger_task: asyncio.Task | None = None
_shutdown: asyncio.Event | None = None

# ---- 记谱缓存：规范化 MIDI 路径 -> {audio, tempo, downbeats, beats_per_bar} ----
# 有了它，`renotate` 才不用重新跑 AMT，也不用重算节拍（madmom ~8s）。
# 后端重启后这份缓存会丢；此时前端若在 `renotate` 里带上音频路径，就从音频补算节拍（仍不跑 AMT）。
_scores: dict = {}


# ---------------------------------------------------------------- 日志

def log(message: str = "") -> None:
    """打印，并在 --log-file 生效时同时追加到文件。

    前端用 OS.create_process 拉起后端时，后端是脱离进程：stdout 没有终端接收，
    「后端起不来」时前端拿不到任何线索。所以这层 tee 不是锦上添花。
    """
    print(message, flush=True)
    if _log_handle is not None:
        try:
            _log_handle.write(message + "\n")
            _log_handle.flush()
        except OSError:
            pass


def open_log_file(path: str) -> None:
    global _log_handle
    if not path:
        return
    try:
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        if os.path.isfile(path) and os.path.getsize(path) > MAX_LOG_BYTES:
            os.replace(path, path + ".old")
        _log_handle = open(path, "a", encoding="utf-8", buffering=1)
    except OSError as exc:
        print(f"[backend] 无法写入日志文件 {path}：{exc}", file=sys.stderr)


def close_log_file() -> None:
    global _log_handle
    if _log_handle is not None:
        try:
            _log_handle.close()
        except OSError:
            pass
        _log_handle = None


# ---------------------------------------------------------------- 记谱工具（线程里跑）

def score_key(midi_path: str) -> str:
    """缓存键：同一份 MIDI 的不同写法（大小写/相对路径）要落到同一个键。"""
    return os.path.normcase(os.path.abspath(midi_path))


def run_amt(audio: str, out_dir: str, music_box: bool = False) -> dict:
    """只跑 AMT（音频 → MIDI），不跑记谱层。返回 {"midi","tempo"}。

    ``midi_only=True`` 时 pipeline 只做 AMT，不做节拍检测与记谱 —— 那两步由本模块
    按阶段调用，好让前端看到「识别音符 → 检测节拍 → 生成乐谱 → 渲染预览」的分步进度。
    ``music_box=True`` 走 musicbox 谱峰跟踪 AMT（无需钢琴权重），否则走 ByteDance。
    """
    return transcribe_to_score(audio, out_dir, midi_only=True, music_box=music_box)


def detect_beats(audio: str, tempo_prior: float | None) -> tuple:
    """检测下拍 / 每小节拍数 / tempo。返回 ``(downbeats[list], beats_per_bar, tempo)``。

    与 pipeline 里那段完全一致（44.1kHz，madmom 硬编码了这个采样率）；额外把结果
    转成纯 Python 类型，好放进缓存或 JSON。
    """
    y44, _ = a2s_audio.load_audio(audio, target_sr=44100)
    downbeats, beats_per_bar, tempo, beats = a2s_tempo.detect_downbeats(
        y44, 44100, tempo_prior if tempo_prior else 120.0)
    return (
        [float(t) for t in downbeats],
        int(beats_per_bar) if beats_per_bar else None,
        float(tempo) if tempo else None,
        [float(t) for t in beats],
    )


def build_score(midi_path: str, out_xml: str, *, tempo, downbeats, beats_per_bar,
                params: dict, beats=None) -> str:
    """只跑记谱层：MIDI -> MusicXML。

    ``params`` 来自前端：time_sig / key_spec / hand_split / hand_split_method /
    cluster_window / staccato / slurs。``beats_per_bar`` 始终原样传入：notation 层
    只在 ``time_sig is None`` 时才用它覆盖分子（显式拍号不受影响），但它同时是逐拍
    锚定的「倍频错误」信任检查的输入，显式拍号时也不能省略，否则错拍的 beats 会把
    整曲压缩/拉伸。
    """
    midi_to_musicxml(
        midi_path, out_xml,
        audio=None, sr=16000,                      # tempo 已知，audio 只用于估 tempo
        hand_split=int(params.get("hand_split", 60)),
        tempo=tempo,
        time_sig=params.get("time_sig") or None,
        key_spec=params.get("key_spec"),
        downbeats=downbeats or None,
        beats=beats or None,
        beats_per_bar=beats_per_bar,
        hand_split_method=str(params.get("hand_split_method", "dp")),
        cluster_window=float(params.get("cluster_window", 4.0)),
        staccato=bool(params.get("staccato", True)),
        slurs=bool(params.get("slurs", True)),
        arpeggio=bool(params.get("arpeggio", True)),
        accents=bool(params.get("accents", False)),
        dynamics_on=bool(params.get("dynamics", False)),
        ottava=bool(params.get("ottava", False)),
        clef_changes=bool(params.get("clef_changes", False)),
        octave_clef=bool(params.get("octave_clef", False)),
    )
    return out_xml


def read_score_meta(xml_path: str) -> dict:
    """从 MusicXML 里读几项结果信息给界面显示（调号/拍号/小节数/音符数）。

    只读一遍文件（几十 KB）；正则够用，不引入 XML 解析依赖。
    """
    meta: dict = {}
    try:
        with open(xml_path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return meta
    m = re.search(r"<fifths>(-?\d+)</fifths>", text)
    if m:
        meta["key_fifths"] = int(m.group(1))
    m = re.search(r"<mode>(major|minor)</mode>", text)
    if m:
        meta["key_mode"] = m.group(1)
    m = re.search(r"<beats>(\d+)</beats>\s*<beat-type>(\d+)</beat-type>", text)
    if m:
        meta["beats"] = int(m.group(1))
        meta["beat_type"] = int(m.group(2))
    meta["measures"] = len(re.findall(r"<measure\b", text))
    meta["notes"] = len(re.findall(r"<note\b", text))
    return meta


def _page_number(path: str) -> int:
    """预览页文件名里的页码（``xxx_preview-12.png`` -> 12），用于数字排序。"""
    m = re.search(r"-(\d+)\.png$", path)
    return int(m.group(1)) if m else 0


# ---------------------------------------------------------------- 会话

class Session:
    """一个前端连接的会话状态（当前正在跑的转谱任务）。"""

    def __init__(self, websocket):
        self.ws = websocket
        self.task: asyncio.Task | None = None

    async def send(self, payload: dict) -> None:
        await self.ws.send(json.dumps(payload, ensure_ascii=False))

    async def log_msg(self, message: str, level: str = "info") -> None:
        await self.send({"type": "a2s_log", "level": level, "message": message})

    async def progress(self, label: str, value: int = -1) -> None:
        """阶段进度：``value < 0`` 表示「不确定」，前端用滚动/不定进度条。"""
        await self.send({"type": "a2s_progress", "label": label, "value": value})

    async def fail(self, message: str) -> None:
        log(f"[backend] 失败：{message}")
        await self.send({"type": "a2s_error", "message": message})

    @staticmethod
    def parse_params(args: dict) -> dict:
        """把前端的转谱参数规整成 notation 能吃的类型（手写，不信任客户端）。"""
        ts = args.get("time_sig")
        ts = str(ts).strip() if ts is not None else ""
        key_spec = args.get("key_spec")
        key_spec = str(key_spec).strip() if key_spec is not None else ""
        try:
            cluster_window = float(args.get("cluster_window", 4.0))
        except (TypeError, ValueError):
            cluster_window = 4.0
        hand_split = args.get("hand_split")
        try:
            hand_split = int(float(hand_split)) if hand_split not in (None, "") else 60
        except (TypeError, ValueError):
            hand_split = 60
        method = str(args.get("hand_split_method") or "dp").strip().lower()

        def _bool(v, default: bool) -> bool:
            if isinstance(v, bool):
                return v
            if isinstance(v, str):
                return v.strip().lower() in ("1", "true", "yes", "on")
            if isinstance(v, (int, float)):
                return bool(v)
            return default

        return {
            "time_sig": ts or None,
            "key_spec": key_spec or None,
            "hand_split": hand_split,
            "hand_split_method": method if method in ("dp", "cluster") else "dp",
            "cluster_window": max(0.5, min(cluster_window, 64.0)),
            # 六个可选记谱标记：前端 Switch 发的是 JSON bool，这里统一规整后再透传，
            # 否则 build_score 里的 params.get("staccato", True) 会永远回退到默认值。
            "staccato": _bool(args.get("staccato"), True),
            "slurs": _bool(args.get("slurs"), True),
            "arpeggio": _bool(args.get("arpeggio"), True),
            "accents": _bool(args.get("accents"), False),
            "dynamics": _bool(args.get("dynamics"), False),
            "ottava": _bool(args.get("ottava"), False),
            "clef_changes": _bool(args.get("clef_changes"), False),
            "octave_clef": _bool(args.get("octave_clef"), False),
            "music_box": _bool(args.get("music_box"), False),
        }

    # ---- 转谱（音频 → MIDI → 乐谱 → 预览） ----
    async def transcribe(self, args: dict) -> None:
        audio = str(args.get("audio", "")).strip()
        if not audio or not os.path.isfile(audio):
            await self.fail("音频文件不存在：" + audio)
            return

        out_dir = os.path.dirname(audio)           # 输出固定在输入同目录（与 CLI 一致）
        stem = os.path.splitext(os.path.basename(audio))[0]
        xml_path = os.path.join(out_dir, stem + ".musicxml")
        png_base = os.path.join(out_dir, stem + "_preview.png")
        params = self.parse_params(args)

        await self.log_msg("开始转谱：%s" % os.path.basename(audio))
        log(f"[backend] 转谱开始：{audio} 参数={params}")
        started = time.perf_counter()
        tempo = None
        midi_path = os.path.join(out_dir, stem + ".mid")
        pngs: list = []
        try:
            # ---- 1. AMT：音频 → MIDI（钢琴 ByteDance 首次含模型加载；八音盒走谱峰跟踪） ----
            if params["music_box"]:
                await self.progress("识别音符（谱峰跟踪）…", _P_AMT)
            else:
                await self.progress("加载模型并识别音符（首次较慢）…", _P_AMT)
            amt = await asyncio.to_thread(run_amt, audio, out_dir, params["music_box"])
            midi_path = str(amt.get("midi") or midi_path)
            tempo = amt.get("tempo")
            await self.log_msg("音符识别完成（AMT 初估 tempo %.1f）" % float(tempo or 0.0))

            # ---- 八音盒模式：MIDI 即最终产物，跳过节拍 / 记谱 / 预览 ----
            if params["music_box"]:
                elapsed = time.perf_counter() - started
                await self.progress("完成", _P_DONE)
                await self.log_msg("八音盒 MIDI 已生成（%.1f 秒）" % elapsed, "ok")
                await self.send({
                    "type": "a2s_done",
                    "tempo": tempo,
                    "midi": midi_path,
                    "musicxml": None,
                    "pngs": [],
                    "elapsed": round(elapsed, 1),
                    "meta": {},
                })
                return

            # ---- 2. 节拍 / 下拍（madmom，约 8 秒；42 秒的曲子） ----
            await self.progress("检测节拍与下拍…", _P_BEATS)
            downbeats, beats_per_bar, detected, beats = await asyncio.to_thread(
                detect_beats, audio, tempo)
            if detected:
                tempo = detected
            _scores[score_key(midi_path)] = {
                "audio": audio,
                "tempo": tempo,
                "downbeats": downbeats,
                "beats_per_bar": beats_per_bar,
                "beats": beats,
            }
            await self.log_msg("节拍：每小节 %s 拍，tempo %.1f" % (beats_per_bar, float(tempo or 0)))

            # ---- 3. 记谱层：MIDI → MusicXML ----
            await self.progress("生成乐谱…", _P_NOTATE)
            await asyncio.to_thread(build_score, midi_path, xml_path,
                                    tempo=tempo, downbeats=downbeats,
                                    beats_per_bar=beats_per_bar, params=params,
                                    beats=beats)

            # ---- 4. 预览：MuseScore 导出 PNG ----
            await self.progress("渲染预览图…", _P_RENDER)
            pngs = await asyncio.to_thread(self._render_preview, xml_path, png_base)
        except PermissionError as exc:
            await self.fail("乐谱文件被占用（可能正被 MuseScore 或其它程序打开），"
                            "请关闭后重试：%s" % exc)
            return
        except Exception as exc:                      # noqa: BLE001
            await self.fail(f"{type(exc).__name__}: {exc}")
            return

        elapsed = time.perf_counter() - started
        await self.progress("完成", _P_DONE)
        await self.log_msg("转谱完成（%.1f 秒）" % elapsed, "ok")
        await self.send({
            "type": "a2s_done",
            "tempo": tempo,
            "midi": midi_path,
            "musicxml": xml_path,
            "pngs": pngs,
            "elapsed": round(elapsed, 1),
            "meta": read_score_meta(xml_path),
        })

    # ---- 重新记谱（不重跑 AMT，只重跑记谱层） ----
    async def renotate(self, args: dict) -> None:
        midi_path = str(args.get("midi", "")).strip()
        if not midi_path or not os.path.isfile(midi_path):
            await self.fail("MIDI 文件不存在：" + midi_path)
            return
        save = bool(args.get("save", False))
        params = self.parse_params(args)

        # 八音盒模式没有记谱层：重新记谱无意义，直接回传 MIDI（不渲染预览）。
        if params["music_box"]:
            await self.send({
                "type": "a2s_notation_done",
                "tempo": None,
                "musicxml": None,
                "pngs": [],
                "elapsed": 0.0,
                "saved": save,
                "meta": {},
            })
            return

        key = score_key(midi_path)
        out_dir = os.path.dirname(midi_path)
        stem = os.path.splitext(os.path.basename(midi_path))[0]
        xml_path = os.path.join(out_dir, stem + (".musicxml" if save else ".preview.musicxml"))
        png_base = os.path.join(out_dir, stem + "_preview.png")

        entry = _scores.get(key)
        if entry is None:
            # 后端重启过 / 换了前端：缓存没了。前端会带上音频路径 —— 从音频补算
            # 节拍（madmom ~8s），**仍然不跑 AMT**，所以「不重新识别音符」的承诺成立。
            audio = str(args.get("audio", "")).strip()
            if not audio or not os.path.isfile(audio):
                await self.fail("后端没有这份 MIDI 的节拍缓存，请重新转谱一次"
                                "（或让前端带上音频路径）")
                return
            entry = {"audio": audio, "tempo": None, "downbeats": None, "beats_per_bar": None}
            _scores[key] = entry
            await self.log_msg("后端没有节拍缓存，先从音频补算节拍（不重新识别音符）…", "warn")

        log(f"[backend] 重新记谱：{midi_path} save={save} 参数={params}")
        started = time.perf_counter()
        pngs: list = []
        try:
            if not entry.get("downbeats"):
                await self.progress("补算节拍与下拍…", 25)
                downbeats, beats_per_bar, detected, beats = await asyncio.to_thread(
                    detect_beats, entry["audio"], entry.get("tempo"))
                entry["downbeats"] = downbeats
                entry["beats_per_bar"] = beats_per_bar
                entry["beats"] = beats
                if detected:
                    entry["tempo"] = detected
            await self.progress("重新记谱…", 60)
            await asyncio.to_thread(build_score, midi_path, xml_path,
                                    tempo=entry.get("tempo"),
                                    downbeats=entry.get("downbeats"),
                                    beats_per_bar=entry.get("beats_per_bar"),
                                    params=params, beats=entry.get("beats"))
            # 保存为最终乐谱后，临时预览谱就没用了（预览 PNG 仍保留，它是最终谱的预览）
            if save:
                try:
                    os.remove(os.path.join(out_dir, stem + ".preview.musicxml"))
                except OSError:
                    pass
            await self.progress("渲染预览图…", _P_RENDER)
            pngs = await asyncio.to_thread(self._render_preview, xml_path, png_base)
        except PermissionError as exc:
            await self.fail("乐谱文件被占用（可能正被 MuseScore 或其它程序打开），"
                            "请关闭后重试：%s" % exc)
            return
        except Exception as exc:                      # noqa: BLE001
            await self.fail(f"{type(exc).__name__}: {exc}")
            return

        elapsed = time.perf_counter() - started
        await self.progress("完成", _P_DONE)
        await self.log_msg(
            ("已保存最终乐谱（%.1f 秒）" if save else "预览已更新（%.1f 秒）") % elapsed, "ok")
        await self.send({
            "type": "a2s_notation_done",
            "tempo": entry.get("tempo"),
            "musicxml": xml_path,
            "pngs": pngs,
            "elapsed": round(elapsed, 1),
            "saved": save,
            "meta": read_score_meta(xml_path),
        })

    # ---- 在 MuseScore 里打开 ----
    async def open_musescore(self, args: dict) -> None:
        path = str(args.get("musicxml", "")).strip()
        if not path or not os.path.isfile(path):
            await self.fail("乐谱文件不存在：" + path)
            return
        if not os.path.isfile(MUSESCORE_EXE):
            await self.fail("找不到 MuseScore 4：" + MUSESCORE_EXE)
            return
        try:
            subprocess.Popen([MUSESCORE_EXE, path])
        except OSError as exc:
            await self.fail(f"启动 MuseScore 失败：{exc}")
            return
        log(f"[backend] 已交给 MuseScore 打开：{path}")
        await self.log_msg("已在 MuseScore 中打开乐谱", "ok")

    def _render_preview(self, musicxml: str, png_base: str) -> list:
        """用 MuseScore 把 MusicXML 导成 PNG（每页一张），并压到适合预览的尺寸。

        ``png_base`` 是页面的基名（``<stem>_preview.png``），MuseScore 实际写的是
        ``<stem>_preview-1.png``、``-2``…。先渲染到 ``<stem>_preview_tmp`` 基名，
        成功后再删旧图并改名回来；渲染失败/超时则沿用上一次的预览，不把旧图删掉。
        """
        out_dir = os.path.dirname(png_base)
        stem = os.path.splitext(os.path.basename(png_base))[0]

        def existing_pages() -> list:
            pages = sorted(glob.glob(os.path.join(out_dir, stem + "-*.png")), key=_page_number)
            if not pages and os.path.isfile(png_base):
                pages = [png_base]
            return pages

        if not os.path.isfile(MUSESCORE_EXE):
            log(f"[backend] 未找到 MuseScore，跳过预览渲染：{MUSESCORE_EXE}")
            return existing_pages()

        tmp_base = os.path.join(out_dir, stem + "_tmp.png")
        for stale in glob.glob(os.path.join(out_dir, stem + "_tmp*.png")):
            try:
                os.remove(stale)
            except OSError:
                pass
        try:
            # -r 是导出 DPI：默认 ~1200 会出 9924px 宽的巨图（加载进 Godot 很吃内存），
            # 压到 150 DPI（A4 ≈ 1240px 宽），预览够用且省内存。
            proc = subprocess.run(
                [MUSESCORE_EXE, "-o", tmp_base, "-r", "150", musicxml],
                capture_output=True, timeout=180,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except Exception as exc:                      # noqa: BLE001
            log(f"[backend] 预览渲染失败：{type(exc).__name__}: {exc}")
            return existing_pages()
        if proc.returncode != 0:
            detail = (proc.stderr or b"").decode("utf-8", "replace").strip()
            log(f"[backend] MuseScore 返回 {proc.returncode}：{detail[-500:]}")
        pages = sorted(glob.glob(os.path.join(out_dir, stem + "_tmp-*.png")), key=_page_number)
        if not pages and os.path.isfile(tmp_base):    # 某些版本单页会直接写基名
            pages = [tmp_base]
        if not pages:
            log(f"[backend] MuseScore 未生成预览图（可能正被已有 MuseScore 实例占用文件）")
            return existing_pages()
        # 兜底：个别宽谱面（非 A4）可能仍偏大，压到最宽 1600px。
        try:
            from PIL import Image
            resample = getattr(Image, "Resampling", Image).LANCZOS
            for p in pages:
                im = Image.open(p)
                if im.width > 1600:
                    im.thumbnail((1600, 1_000_000), resample)
                    im.save(p)
        except Exception:                             # noqa: BLE001 —— 压图失败不影响，原图仍可用
            pass
        # 成功拿到新图：删旧图，再把临时图改回正式基名。
        for old in glob.glob(os.path.join(out_dir, stem + "-*.png")):
            try:
                os.remove(old)
            except OSError:
                pass
        if os.path.isfile(png_base):
            try:
                os.remove(png_base)
            except OSError:
                pass
        final: list = []
        for p in pages:
            dst = os.path.join(out_dir, os.path.basename(p).replace(stem + "_tmp", stem, 1))
            try:
                os.replace(p, dst)
            except OSError:
                dst = p
            final.append(dst)
        return final

    # ---- 命令分发 ----
    async def handle(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "hello":
            log("[backend] 收到 hello")
            await self.send({"type": "hello_ack", "server": SERVER_NAME,
                             "version": BACKEND_VERSION, "clients": len(_clients)})
            return
        if kind != "command":
            return

        cmd = msg.get("cmd")
        args = msg.get("args") or {}
        if not isinstance(args, dict):
            args = {}
        if cmd == "transcribe":
            await self.transcribe(args)
        elif cmd == "renotate":
            await self.renotate(args)
        elif cmd == "open_musescore":
            await self.open_musescore(args)
        else:
            await self.fail("未知命令：%s" % cmd)
        await self.send({"type": "ack", "id": msg.get("id"), "cmd": cmd})


async def broadcast(payload: dict) -> None:
    for session in list(_clients):
        try:
            await session.send(payload)
        except (ConnectionClosed, RuntimeError):
            pass


async def _client_count_changed() -> None:
    await broadcast({"type": "clients", "count": len(_clients)})


def _schedule_linger_exit() -> None:
    global _linger_task
    if not _exit_with_last_client:
        return
    if _linger_task is not None and not _linger_task.done():
        return
    _linger_task = asyncio.create_task(_linger_then_exit())


async def _linger_then_exit() -> None:
    log(f"[backend] 最后一个客户端已断开，{_linger_sec:g} 秒内没人连进来就退出")
    try:
        await asyncio.sleep(_linger_sec)
    except asyncio.CancelledError:
        return
    if _clients:
        return
    log("[backend] 空闲超时，后端退出（下次前端启动时会自动拉起）")
    if _shutdown is not None:
        _shutdown.set()


def _cancel_linger() -> None:
    global _linger_task
    if _linger_task is not None and not _linger_task.done():
        _linger_task.cancel()
    _linger_task = None


async def _watch_for_first_client() -> None:
    try:
        await asyncio.sleep(_no_client_timeout)
    except asyncio.CancelledError:
        return
    if _had_client or _clients:
        return
    log(f"[backend] 启动后 {_no_client_timeout:g} 秒内没有客户端连进来，退出")
    if _shutdown is not None:
        _shutdown.set()


async def handler(websocket):
    global _had_client
    log(f"[backend] 客户端接入 {websocket.remote_address}")
    session = Session(websocket)
    _clients.add(session)
    _had_client = True
    _cancel_linger()
    await _client_count_changed()
    try:
        async for raw in websocket:
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                log(f"[backend] 收到非 JSON 消息：{raw[:120]!r}")
                continue
            if isinstance(msg, dict):
                await session.handle(msg)
    except ConnectionClosed:
        log("[backend] 客户端断开")
    finally:
        _clients.discard(session)
        await _client_count_changed()
        if not _clients:
            _schedule_linger_exit()


async def main(host: str, port: int) -> None:
    global _shutdown
    _shutdown = asyncio.Event()
    try:
        async with websockets.serve(handler, host, port):
            log(f"[backend] 监听 ws://{host}:{port}（Ctrl+C 停止）"
                  + ("，最后一个客户端断开后自动退出" if _exit_with_last_client else ""))
            if _exit_with_last_client:
                asyncio.create_task(_watch_for_first_client())
            await _shutdown.wait()
    except OSError as exc:
        log(f"[backend] 启动失败：无法监听 ws://{host}:{port}（端口被占用）")
        log(f"        原始错误：{exc}")
        log()
        log("  排查与解决：")
        log(f"    1) 已有实例在跑 —— 找到并结束占用该端口的进程：")
        log(f"         netstat -ano | findstr :{port}     # 看最后一列 PID")
        log(f"         taskkill /F /PID <pid>            # 结束该进程")
        log(f"    2) 端口被其它程序占用 —— 换一个端口：")
        log(f"         python backend/main.py --port {port + 1}")
        log(f"    3) 刚关闭又立刻重启 —— 稍等几秒，等系统释放 TIME_WAIT 状态")
        sys.exit(1)
    log("[backend] 已停止")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Audio2Score 后端 WebSocket 数据服务")
    ap.add_argument("--host", default=HOST, help=f"监听地址（默认 {HOST}）")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT,
                    help=f"监听端口（默认 {DEFAULT_PORT}）")
    ap.add_argument("--log-file", default="", metavar="PATH",
                    help="把日志同时写进这个文件（前端自动拉起时会传，便于排查启动失败）")
    ap.add_argument("--exit-with-last-client", action="store_true",
                    help="最后一个客户端断开后再等 --linger-sec 秒就退出（前端自动拉起时会传）")
    ap.add_argument("--linger-sec", type=float, default=DEFAULT_LINGER_SEC,
                    help=f"配合 --exit-with-last-client 的宽限秒数（默认 {DEFAULT_LINGER_SEC:g}）")
    ap.add_argument("--no-client-timeout", type=float, default=DEFAULT_NO_CLIENT_TIMEOUT_SEC,
                    help="配合 --exit-with-last-client：启动后这么久还没有任何客户端连接就退出"
                         f"（默认 {DEFAULT_NO_CLIENT_TIMEOUT_SEC:g}s）")
    args = ap.parse_args()

    _exit_with_last_client = args.exit_with_last_client
    _linger_sec = max(args.linger_sec, 0.0)
    _no_client_timeout = max(args.no_client_timeout, 0.0)

    open_log_file(args.log_file)
    if args.log_file:
        log(f"\n===== {datetime.datetime.now():%Y-%m-%d %H:%M:%S} "
            f"backend v{BACKEND_VERSION} 启动（pid={os.getpid()}）=====")
    try:
        asyncio.run(main(args.host, args.port))
    except KeyboardInterrupt:
        log("\n[backend] 收到 Ctrl+C，正在退出…")
    finally:
        close_log_file()
