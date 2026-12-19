"""영상 변환·최적화 엔진 (ffmpeg 사용, GUI 의존 없음).

- 형식: H.264 (MP4, 어디서나 재생) / AV1 (MP4, 같은 화질에서 약 절반 용량) / 둘 다 (웹 게시용 + HTML 코드)
- 스마트 최적화: 영상 곳곳에서 뽑은 짧은 구간(표본)을 여러 품질값(CRF)으로 인코딩해 보고
  VMAF(넷플릭스의 화질 점수)가 목표 이상인 가장 작은 설정을 찾은 뒤 전체를 인코딩
- 이미 효율적으로 압축된 영상은 다시 압축해도 줄지 않으므로 원본 영상을 그대로 유지 (웹 재생용으로 구조만 정리)
- 크기 조절(1080p/720p…), 프레임레이트 제한, HDR → 일반 화면(SDR) 색 변환, 소리 처리, 메타데이터(위치 등) 제거
- 웹에서 다운로드 도중 바로 재생되도록 MP4 의 색인(moov)을 앞에 배치 (faststart)

실측 근거는 docs/INTEGRATION.md 의 영상 절 참고.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import webp_core

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".wmv", ".flv", ".mts", ".m2ts",
              ".3gp", ".mpg", ".mpeg", ".ts", ".ogv"}

# 단계별 목표 VMAF. 재압축 영상의 VMAF 는 실측에서 95~97 이 상한이었다 (원본 자체가 이미 압축돼 있으므로).
# VMAF 는 약 6점 차이가 '대부분의 사람이 알아채는 차이' 로 알려져 있다.
VMAF_LEVELS = {"best": 95.0, "balanced": 93.0, "small": 90.0}

# 코덱 설정. crf 범위·시작값은 실측(docs/INTEGRATION.md)에서 목표 VMAF 가 나오는 구간.
CODECS = {
    "h264": {
        "label": "H.264",
        "final": ["-c:v", "libx264", "-preset", "slow", "-profile:v", "high", "-pix_fmt", "yuv420p", "-tag:v", "avc1"],
        # 탐색은 medium: 같은 CRF 에서 slow 대비 VMAF 평균 -0.09 (fast 는 -0.5, veryfast 는 -4.2 라 부적합)
        "search": ["-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p"],
        "crf": (14, 36), "start": {"best": 20, "balanced": 23, "small": 26},
        "suffix": "",
    },
    "av1": {
        "label": "AV1",
        "crf": (18, 58), "start": {"best": 30, "balanced": 36, "small": 42},
        "suffix": ".av1",
    },
}
# SVT-AV1 탐색은 preset 8: 같은 CRF 에서 preset 6 대비 VMAF 평균 -0.31 (preset 10 은 -1.7)
_AV1_SVT = {"final": ["-c:v", "libsvtav1", "-preset", "6", "-pix_fmt", "yuv420p", "-tag:v", "av01"],
            "search": ["-c:v", "libsvtav1", "-preset", "8", "-pix_fmt", "yuv420p"]}
_AV1_AOM = {"final": ["-c:v", "libaom-av1", "-cpu-used", "6", "-row-mt", "1", "-b:v", "0", "-pix_fmt", "yuv420p", "-tag:v", "av01"],
            "search": ["-c:v", "libaom-av1", "-cpu-used", "8", "-row-mt", "1", "-b:v", "0", "-pix_fmt", "yuv420p"]}
VMAF_PER_CRF = 0.6  # 품질값 1 바뀔 때 VMAF 변화 (탐색 첫걸음 추정용)
# 표본으로 잰 VMAF 와 영상 전체 VMAF 의 차이는 실측 최대 약 0.6 (짧고 프레임이 적은 영상에서 큼) → 탐색 목표에 여유
SEARCH_MARGIN = 0.3
SEARCH_SUBSAMPLE = 2  # 탐색 중 VMAF 는 한 프레임 건너 측정 (실측 차이 ±0.2 이내, 약 1.4배 빠름)
KEEP_ORIGINAL_RATIO = 0.95  # 예상 결과가 원본의 95% 이상이면 다시 압축하지 않음
AUDIO_COPY_CODECS = {"aac", "mp3"}  # MP4 에 그대로 넣어도 어디서나 재생되는 소리 형식
HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}  # PQ(HDR10·돌비비전), HLG(아이폰 기본 HDR)


@dataclass
class VideoSettings:
    codec: str = "h264"              # h264 | av1 | both
    mode: str = "smart"              # smart(VMAF 목표) | crf(품질값 직접)
    level: str = "best"              # best | balanced | small
    crf: int = 23                    # mode == crf 일 때 (H.264 기준. AV1 은 자동 환산)
    max_short_side: int = 0          # 0 = 원본 크기. 예) 1080 → 짧은 변을 1080 으로 (세로 영상도 올바르게)
    max_fps: float = 0               # 0 = 원본. 예) 30
    audio: str = "auto"              # auto(가능하면 그대로, 아니면 AAC 128k) | aac | none
    audio_bitrate: int = 128         # kbps
    keep_metadata: bool = True       # False 면 촬영 위치 등 메타데이터 제거
    tonemap_hdr: bool = True         # HDR 영상을 일반 화면용(SDR) 색으로 변환
    keep_original_if_bigger: bool = True
    output_dir: Optional[str] = None
    overwrite: bool = False
    html_snippet: bool = True        # codec == both 일 때 <video> 코드 파일도 만듦


@dataclass
class VideoResult:
    src: Path
    outputs: list = field(default_factory=list)   # [(Path, bytes, detail, codec)]
    orig_bytes: int = 0
    new_bytes: int = 0
    orig_size: tuple = (0, 0)
    new_size: tuple = (0, 0)
    duration: float = 0.0
    detail: str = ""
    error: Optional[str] = None

    @property
    def dst(self) -> Optional[Path]:
        return self.outputs[0][0] if self.outputs else None

    @property
    def saved_ratio(self) -> float:
        return 1.0 - self.new_bytes / self.orig_bytes if self.orig_bytes else 0.0


class Cancelled(Exception):
    pass


# ================================================================ ffmpeg 찾기·기능 확인
_ff_lock = threading.Lock()
_ff_cache: dict = {}


def find_ffmpeg() -> Optional[str]:
    """사용할 ffmpeg 실행 파일. 우선순위: 환경변수 WEBPCONV_FFMPEG → 함께 배포된 imageio-ffmpeg → 시스템 ffmpeg."""
    with _ff_lock:
        if "path" in _ff_cache:
            return _ff_cache["path"]
        cands = []
        if os.environ.get("WEBPCONV_FFMPEG"):
            cands.append(os.environ["WEBPCONV_FFMPEG"])
        try:
            import imageio_ffmpeg
            cands.append(imageio_ffmpeg.get_ffmpeg_exe())
        except Exception:
            pass
        sysff = shutil.which("ffmpeg")
        if sysff:
            cands.append(sysff)
        path = next((c for c in cands if c and os.path.isfile(c)), None)
        _ff_cache["path"] = path
        return path


def _no_window() -> dict:
    """윈도우에서 ffmpeg 를 부를 때 검은 콘솔 창이 깜빡이지 않게."""
    if sys.platform.startswith("win"):
        return {"creationflags": 0x08000000}  # CREATE_NO_WINDOW
    return {}


def _run(args: list, check=True) -> subprocess.CompletedProcess:
    p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", **_no_window())
    if check and p.returncode != 0:
        raise RuntimeError((p.stderr or "").strip().splitlines()[-1] if p.stderr.strip() else f"ffmpeg 오류 {p.returncode}")
    return p


def capabilities() -> dict:
    """ffmpeg 가 지원하는 인코더·필터. {'ffmpeg': 경로, 'h264': bool, 'av1': 'svt'|'aom'|None, 'vmaf': bool, ...}"""
    with _ff_lock:
        if "caps" in _ff_cache:
            return _ff_cache["caps"]
    ff = find_ffmpeg()
    caps = {"ffmpeg": ff, "h264": False, "av1": None, "vmaf": False, "tonemap": False, "aac": False}
    if ff:
        try:
            enc = _run([ff, "-hide_banner", "-encoders"]).stdout
            flt = _run([ff, "-hide_banner", "-filters"]).stdout
            caps["h264"] = " libx264 " in enc
            caps["av1"] = "svt" if " libsvtav1 " in enc else ("aom" if " libaom-av1 " in enc else None)
            caps["aac"] = " aac " in enc
            caps["vmaf"] = " libvmaf " in flt
            caps["tonemap"] = " zscale " in flt and " tonemap " in flt
        except Exception:
            pass
    with _ff_lock:
        _ff_cache["caps"] = caps
    return caps


def available() -> bool:
    c = capabilities()
    return bool(c["ffmpeg"] and c["h264"])


def codec_args(codec: str, purpose: str) -> list:
    if codec == "h264":
        return CODECS["h264"][purpose]
    table = _AV1_SVT if capabilities()["av1"] == "svt" else _AV1_AOM
    return table[purpose]


# ================================================================ 영상 정보 읽기
@dataclass
class Probe:
    duration: float = 0.0
    vcodec: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    pix_fmt: str = ""
    transfer: str = ""
    rotation: int = 0
    vbitrate: int = 0      # kbps
    acodec: str = ""
    abitrate: int = 0      # kbps
    has_audio: bool = False

    @property
    def display_size(self) -> tuple:
        """회전을 반영한 화면 크기."""
        return (self.height, self.width) if abs(self.rotation) % 180 == 90 else (self.width, self.height)

    @property
    def hdr(self) -> bool:
        return self.transfer in HDR_TRANSFERS


def _split_top(s: str) -> list:
    """괄호 안의 쉼표는 무시하고 ', ' 로 나눔."""
    out, depth, cur = [], 0, ""
    for ch in s:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def probe(path: Path | str) -> Probe:
    """ffprobe 없이 ffmpeg -i 의 출력으로 영상 정보를 읽는다 (imageio-ffmpeg 에는 ffprobe 가 없음)."""
    ff = find_ffmpeg()
    if not ff:
        raise RuntimeError("ffmpeg 를 찾을 수 없습니다")
    txt = _run([ff, "-hide_banner", "-nostdin", "-i", str(path)], check=False).stderr
    pr = Probe()
    m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", txt)
    if m:
        pr.duration = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
    lines = txt.splitlines()
    vi = next((i for i, l in enumerate(lines) if re.search(r"Stream #\d+:\d+.*: Video: ", l)
               and "attached pic" not in l), None)
    if vi is None:
        if "Invalid data" in txt or "No such file" in txt:
            raise RuntimeError("영상 파일이 아니거나 손상되었습니다")
        raise RuntimeError("영상 트랙이 없습니다")
    parts = _split_top(lines[vi].split(": Video: ", 1)[1])
    pr.vcodec = parts[0].split()[0]
    for p in parts[1:]:
        pm = re.match(r"^([a-z0-9_]+)(\((.*)\))?$", p)
        if pm and not pr.pix_fmt and re.match(r"^(yuv|yuvj|nv|p0|gray|rgb|bgr|gbr|x2|v210|ya)", pm[1]):
            pr.pix_fmt = pm[1]
            for tok in (pm[3] or "").split(","):
                tok = tok.strip()
                if "/" in tok:  # 'bt2020nc/bt2020/arib-std-b67' = 색공간/기본색/전송특성
                    pr.transfer = tok.split("/")[-1]
                elif tok in HDR_TRANSFERS:
                    pr.transfer = tok
            continue
        rm = re.search(r"(\d{2,5})x(\d{2,5})", p)
        if rm and not pr.width:
            pr.width, pr.height = int(rm[1]), int(rm[2])
        bm = re.match(r"^(\d+) kb/s", p)
        if bm:
            pr.vbitrate = int(bm[1])
        fm = re.match(r"^([\d.]+) fps", p)
        if fm:
            pr.fps = float(fm[1])
    for l in lines[vi + 1:vi + 12]:  # 회전 정보 (휴대폰 세로 영상)
        rm = re.search(r"rotation of (-?[\d.]+) degrees", l)
        if rm:
            pr.rotation = int(round(float(rm[1])))
            break
        if re.search(r"Stream #\d+:\d+", l):
            break
    ai = next((l for l in lines if re.search(r"Stream #\d+:\d+.*: Audio: ", l)), None)
    if ai:
        pr.has_audio = True
        ap = _split_top(ai.split(": Audio: ", 1)[1])
        pr.acodec = ap[0].split()[0]
        for p in ap:
            bm = re.match(r"^(\d+) kb/s", p)
            if bm:
                pr.abitrate = int(bm[1])
    return pr


# ================================================================ 필터·명령 만들기
def _out_size(pr: Probe, s: VideoSettings) -> tuple:
    w, h = pr.display_size
    if s.max_short_side and min(w, h) > s.max_short_side:
        k = s.max_short_side / min(w, h)
        w, h = round(w * k), round(h * k)
    return w - w % 2, h - h % 2  # H.264 4:2:0 은 짝수 크기여야 함


def video_filters(pr: Probe, s: VideoSettings) -> tuple[str, list]:
    """(-vf 문자열, 설명 목록). 회전은 ffmpeg 가 자동으로 먼저 적용한다."""
    f, notes = [], []
    if s.max_fps and pr.fps > s.max_fps + 0.5:
        f.append(f"fps={s.max_fps:g}")
        notes.append(f"{pr.fps:g}→{s.max_fps:g}fps")
    if pr.hdr and s.tonemap_hdr and capabilities()["tonemap"]:
        # HDR(PQ/HLG) → 일반 화면용 BT.709. 그냥 변환하면 색이 바래 보인다.
        f.append("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
                 "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv")
        notes.append("HDR→SDR")
    w, h = pr.display_size
    ow, oh = _out_size(pr, s)
    if (ow, oh) != (w, h):
        f.append(f"scale={ow}:{oh}:flags=lanczos")
        if (ow, oh) != (w - w % 2, h - h % 2):
            notes.append(f"{w}×{h}→{ow}×{oh}")
    f.append("format=yuv420p")
    return ",".join(f), notes


def _audio_args(pr: Probe, s: VideoSettings) -> tuple[list, str]:
    if s.audio == "none" or not pr.has_audio:
        return ["-an"], ("소리 제거" if pr.has_audio else "")
    if s.audio == "auto" and pr.acodec in AUDIO_COPY_CODECS and (pr.abitrate or 0) <= 320:
        return ["-map", "0:a:0", "-c:a", "copy"], ""
    return ["-map", "0:a:0", "-c:a", "aac", "-b:a", f"{s.audio_bitrate}k", "-ac", "2"], ""


def _meta_args(s: VideoSettings) -> list:
    if s.keep_metadata:
        return ["-map_metadata", "0"]
    return ["-map_metadata", "-1", "-map_metadata:s:v", "-1", "-map_metadata:s:a", "-1", "-map_chapters", "-1",
            "-fflags", "+bitexact"]


# ================================================================ 화질 측정·표본
_VMAF_ALIGN = "settb=1/90000,setpts=N*1500"  # 프레임 번호 순서로 짝짓기 (시간 정보 정밀도 차이로 어긋나는 문제 방지)


def vmaf(dist: str, ref: str, subsample: int = 1) -> float:
    """두 영상의 VMAF (0~100). 프레임 수가 같아야 한다. subsample=2 면 한 프레임 건너 측정."""
    ff = find_ffmpeg()
    with tempfile.TemporaryDirectory(prefix="webpconv_vmaf_") as td:
        log = os.path.join(td, "v.json")
        threads = max(1, webp_core.cpu_workers())
        # libvmaf 의 log_path 는 필터 문자열 안에 들어가므로 경로 구분자·콜론을 피하려고 작업 폴더에서 상대 경로로 씀
        _run_in(td, [ff, "-hide_banner", "-nostdin", "-v", "error", "-i", dist, "-i", ref, "-lavfi",
                     f"[0:v]{_VMAF_ALIGN}[d];[1:v]{_VMAF_ALIGN}[r];[d][r]libvmaf=n_threads={threads}:n_subsample={subsample}:log_fmt=json:log_path=v.json",
                     "-f", "null", "-"])
        return float(json.load(open(log, encoding="utf-8"))["pooled_metrics"]["vmaf"]["mean"])


def _run_in(cwd: str, args: list):
    p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=cwd, **_no_window())
    if p.returncode != 0:
        raise RuntimeError((p.stderr or "").strip().splitlines()[-1] if (p.stderr or "").strip() else "ffmpeg 오류")


# 표본 계산량 예산: 1080p30 기준 8초 분량 (해상도×프레임 수). 작은 영상은 같은 계산량으로 훨씬 길게 볼 수 있다.
SAMPLE_BUDGET = 8 * 1920 * 1080 * 30


def sample_plan(duration: float, width: int = 1920, height: int = 1080, fps: float = 30) -> list[tuple[float, float]]:
    """표본 구간 [(시작, 길이)]. 계산량 예산 안에서 영상 곳곳을 고르게 본다.
    예산으로 영상의 90% 이상을 볼 수 있으면 영상 전체를 표본으로 쓴다 (작거나 짧은 영상 → 정확).
    (2초 표본 3개만 쓰던 때 12.5fps 저해상도 영상에서 표본 VMAF 가 전체보다 0.6 높게 나온 일이 있었다)"""
    per_sec = max(1.0, width * height * max(fps, 1.0))
    total = min(duration, SAMPLE_BUDGET / per_sec)
    if duration <= 8 or total >= duration * 0.9:
        return [(0.0, duration)]
    k = int(min(12, max(3, total // 2)))
    seg = total / k
    usable = duration * 0.9
    return [(duration * 0.05 + usable * (i + 0.5) / k - seg / 2, seg) for i in range(k)]


def _make_reference(src: str, pr: Probe, s: VideoSettings, work: str, cancel) -> str:
    """표본 구간들을 처리(크기 조절 등)까지 마친 무손실 영상 하나로 이어붙임 = 비교 기준."""
    ff = find_ffmpeg()
    vf, _ = video_filters(pr, s)
    parts = []
    ow, oh = _out_size(pr, s)
    fps = min(pr.fps or 30, s.max_fps) if s.max_fps else (pr.fps or 30)
    for i, (st, ln) in enumerate(sample_plan(pr.duration, ow, oh, fps)):
        _check(cancel)
        out = os.path.join(work, f"seg{i}.mkv")
        _run([ff, "-hide_banner", "-nostdin", "-v", "error", "-y", "-ss", f"{max(0.0, st):.3f}", "-i", src,
              "-t", f"{ln:.3f}", "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf, "-fps_mode", "passthrough",
              "-c:v", "ffv1", "-level", "3", "-threads", "0", out])
        parts.append(out)
    if len(parts) == 1:
        return parts[0]
    lst = os.path.join(work, "list.txt")
    with open(lst, "w", encoding="utf-8") as fh:
        for p in parts:
            fh.write(f"file '{os.path.basename(p)}'\n")
    ref = os.path.join(work, "ref.mkv")
    _run_in(work, [ff, "-hide_banner", "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", "list.txt",
                   "-c", "copy", "ref.mkv"])
    return ref


def _check(cancel):
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def _sample_duration(ref: str) -> float:
    return probe(ref).duration or 1.0


# ================================================================ 품질값 찾기
_crf_hist: dict = {}
_crf_lock = threading.Lock()


def _start_crf(codec: str, level: str) -> int:
    with _crf_lock:
        h = sorted(_crf_hist.get((codec, level), ()))
    return h[len(h) // 2] if h else CODECS[codec]["start"][level]


def _remember_crf(codec: str, level: str, crf: int):
    from collections import deque
    with _crf_lock:
        _crf_hist.setdefault((codec, level), deque(maxlen=10)).append(crf)


class KeepOriginal(Exception):
    """목표 화질을 맞추려면 원본보다 커진다는 것이 탐색 중에 확인됨 → 원본 영상 유지."""


def find_crf(ref: str, codec: str, target: float, level: str, work: str, cancel=None,
             cap_kbps: Optional[float] = None) -> tuple:
    """표본(ref)으로 목표 VMAF 를 만족하는 가장 큰 CRF(=가장 작은 용량)를 찾는다.
    cap_kbps: 이 비트레이트를 넘는데도 목표 미달인 설정이 나오면 즉시 KeepOriginal (원본이 이미 효율적).
    반환: (crf, 표본 VMAF, 표본 비트레이트 kbps, 목표 조정 여부)"""
    ff = find_ffmpeg()
    lo, hi = CODECS[codec]["crf"]
    dur = _sample_duration(ref)
    res: dict[int, tuple] = {}

    def measure(crf: int) -> float:
        if crf not in res:
            _check(cancel)
            out = os.path.join(work, f"{codec}_{crf}.mp4")
            _run([ff, "-hide_banner", "-nostdin", "-v", "error", "-y", "-i", ref, *codec_args(codec, "search"),
                  "-crf", str(crf), "-an", "-fps_mode", "passthrough", out])
            res[crf] = (vmaf(out, ref, SEARCH_SUBSAMPLE), os.path.getsize(out) * 8 / dur / 1000)
            os.remove(out)
            if cap_kbps is not None and res[crf][1] >= cap_kbps and res[crf][0] < target:
                raise KeepOriginal()
        return res[crf][0]

    # webp_core 의 탐색 함수 재사용: 'q' 가 클수록 화질이 좋아야 하므로 q = hi - crf 로 뒤집어서 씀
    def score(q: int) -> float:
        return measure(hi - q)

    start_q = hi - _start_crf(codec, level)
    q = webp_core._search_min_q(score, target, 0, start_q, hi - lo, slope_prior=VMAF_PER_CRF)
    crf = hi - q
    adjusted = False
    if res[crf][0] < target:
        # 원본이 이미 압축돼 있어 목표에 닿지 못함 → 이 영상이 낼 수 있는 최고치보다 1점 낮게 다시 찾기
        ceiling = res[crf][0]
        q = webp_core._search_min_q(score, ceiling - 1.0, 0, q, hi - lo, slope_prior=VMAF_PER_CRF)
        crf = hi - q
        adjusted = True
    if not adjusted:
        _remember_crf(codec, level, crf)
    return crf, res[crf][0], res[crf][1], adjusted


def crf_for_codec(codec: str, h264_crf: int) -> int:
    """'품질값 직접 지정'(H.264 기준 CRF)을 AV1 CRF 로 환산 (실측상 같은 VMAF 가 나오는 대략의 대응)."""
    if codec == "h264":
        return h264_crf
    return int(round(min(63, max(0, 30 + (h264_crf - 20) * 2.0))))


# ================================================================ 이름 짓기
def output_path(src: Path, s: VideoSettings, codec: str) -> Path:
    out_dir = Path(s.output_dir) if s.output_dir else src.parent
    stem = src.stem + CODECS[codec]["suffix"]
    dst = out_dir / (stem + ".mp4")
    if dst.resolve() == src.resolve():
        dst = out_dir / (stem + "_opt.mp4")
    base, i = dst.with_suffix(""), 1
    with webp_core._name_lock:
        def taken(p: Path) -> bool:
            return str(p.resolve()).lower() in webp_core._reserved or (not s.overwrite and p.exists())
        while taken(dst):
            dst = Path(f"{base}_{i}.mp4")
            i += 1
        webp_core._reserved.add(str(dst.resolve()).lower())
    return dst


# ================================================================ 인코딩 실행 (진행률·취소)
def _ffmpeg_progress(args: list, duration: float, progress: Optional[Callable], cancel) -> None:
    """ffmpeg 를 실행하면서 진행률(0~1)을 알리고, 취소되면 중단."""
    ff = find_ffmpeg()
    errlog = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
    p = subprocess.Popen([ff, "-hide_banner", "-nostdin", "-v", "error", "-progress", "pipe:1", "-nostats", *args],
                         stdout=subprocess.PIPE, stderr=errlog, text=True, encoding="utf-8", errors="replace",
                         **_no_window())
    try:
        for line in p.stdout:
            if cancel is not None and cancel.is_set():
                p.terminate()
                break
            if line.startswith("out_time_us=") and progress and duration > 0:
                try:
                    progress(min(1.0, int(line.split("=", 1)[1]) / 1e6 / duration))
                except ValueError:
                    pass
        p.wait()
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
    _check(cancel)
    if p.returncode != 0:
        errlog.seek(0)
        msg = errlog.read().strip().splitlines()
        raise RuntimeError(msg[-1] if msg else f"ffmpeg 오류 {p.returncode}")


def _encode_full(src: str, dst: Path, pr: Probe, s: VideoSettings, codec: str, crf: int,
                 progress, cancel) -> None:
    vf, _ = video_filters(pr, s)
    aargs, _ = _audio_args(pr, s)
    tmp = dst.with_name(dst.name + ".part.mp4")
    _ffmpeg_progress(["-y", "-i", src, "-map", "0:v:0", *aargs, "-sn", "-dn", "-vf", vf, "-fps_mode", "passthrough",
                      *codec_args(codec, "final"), "-crf", str(crf), *_meta_args(s),
                      "-movflags", "+faststart", str(tmp)], pr.duration, progress, cancel)
    os.replace(tmp, dst)


def _remux(src: str, dst: Path, pr: Probe, s: VideoSettings, progress, cancel) -> None:
    """다시 압축하지 않고 영상 그대로 MP4 로 옮겨 담기 (+ 웹 재생용 구조 정리, 메타데이터 처리)."""
    aargs, _ = _audio_args(pr, s)
    tmp = dst.with_name(dst.name + ".part.mp4")
    tag = ["-tag:v", "avc1"] if pr.vcodec == "h264" else (["-tag:v", "av01"] if pr.vcodec == "av1" else [])
    _ffmpeg_progress(["-y", "-i", src, "-map", "0:v:0", *aargs, "-sn", "-dn", "-c:v", "copy", *tag, *_meta_args(s),
                      "-movflags", "+faststart", str(tmp)], pr.duration, progress, cancel)
    os.replace(tmp, dst)


# ================================================================ 한 파일 변환
def convert_video(src: Path | str, s: VideoSettings, progress: Optional[Callable] = None,
                  cancel: Optional[threading.Event] = None) -> VideoResult:
    """영상 하나를 설정대로 변환. progress(0~1, 설명) 로 진행 상황을 알림."""
    src = Path(src)
    res = VideoResult(src=src)
    work = None
    try:
        if not available():
            raise RuntimeError("영상 변환에 필요한 ffmpeg 를 찾을 수 없습니다")
        res.orig_bytes = src.stat().st_size
        pr = probe(src)
        res.duration, res.orig_size = pr.duration, pr.display_size
        res.new_size = _out_size(pr, s)
        codecs = ["h264", "av1"] if s.codec == "both" else [s.codec]
        if "av1" in codecs and not capabilities()["av1"]:
            raise RuntimeError("이 ffmpeg 에는 AV1 인코더가 없습니다")
        smart = s.mode == "smart" and capabilities()["vmaf"]
        _, notes = video_filters(pr, s)
        processing = bool(notes)  # 크기·프레임·색 변환이 필요한가 (그러면 원본 유지 불가)
        work = tempfile.mkdtemp(prefix="webpconv_video_")
        Path(s.output_dir or src.parent).mkdir(parents=True, exist_ok=True)

        # 진행률 배분: 표본 탐색 25%, 인코딩 75% (코덱이 둘이면 나눠서)
        n = len(codecs)
        def prog(base, span, what):
            return (lambda f: progress(base + span * f, what)) if progress else None

        ref = None
        if smart:
            if progress:
                progress(0.0, "표본 준비 중")
            ref = _make_reference(str(src), pr, s, work, cancel)
        target = VMAF_LEVELS.get(s.level, VMAF_LEVELS["best"])
        details = []
        for ci, codec in enumerate(codecs):
            base = ci / n
            label = CODECS[codec]["label"]
            dst = output_path(src, s, codec)
            if smart:
                if progress:
                    progress(base + 0.02 / n, f"{label} 품질 찾는 중")
                audio_kbps = 0 if (s.audio == "none" or not pr.has_audio) else (
                    pr.abitrate if (s.audio == "auto" and pr.acodec in AUDIO_COPY_CODECS) else s.audio_bitrate)
                can_keep = s.keep_original_if_bigger and pr.vcodec == codec and not processing
                cap = (KEEP_ORIGINAL_RATIO * res.orig_bytes * 8 / max(pr.duration, 0.1) / 1000 - audio_kbps
                       if can_keep else None)
                try:
                    crf, v, kbps, adjusted = find_crf(ref, codec, target + SEARCH_MARGIN, s.level, work, cancel, cap)
                    est = (kbps + audio_kbps) * 1000 / 8 * pr.duration
                except KeepOriginal:
                    crf, v, adjusted, est = None, 0.0, False, float("inf")
                d = f"{label} crf{crf} (VMAF≈{v:.1f}" + (", 원본 화질 한계로 목표 조정" if adjusted else "") + ")"
                if can_keep and est >= KEEP_ORIGINAL_RATIO * res.orig_bytes:
                    _remux(str(src), dst, pr, s, prog(base + 0.25 / n, 0.75 / n, f"{label} 정리 중"), cancel)
                    d = f"{label} 원본 영상 유지 (다시 압축해도 줄지 않음)"
                else:
                    _encode_full(str(src), dst, pr, s, codec, crf, prog(base + 0.25 / n, 0.75 / n, f"{label} 인코딩 중"), cancel)
            else:
                crf = crf_for_codec(codec, int(s.crf))
                _encode_full(str(src), dst, pr, s, codec, crf, prog(base, 1.0 / n, f"{label} 인코딩 중"), cancel)
                d = f"{label} crf{crf}" + ("" if s.mode != "smart" else " (VMAF 측정 불가: 고정 품질)")
            # 결과가 원본보다 크고, 같은 코덱이며 다른 처리가 없으면 원본 영상 유지로 바꿈
            if (s.keep_original_if_bigger and pr.vcodec == codec and not processing
                    and dst.stat().st_size > res.orig_bytes and "원본 영상 유지" not in d):
                _remux(str(src), dst, pr, s, None, cancel)
                d = f"{label} 원본 영상 유지 (다시 압축하면 더 커짐)"
            size = dst.stat().st_size
            res.outputs.append((dst, size, d, codec))
            details.append(d if n == 1 else f"{d} {webp_core.human(size)}")
        if s.codec == "both" and s.html_snippet and len(res.outputs) == 2:
            _write_html(src, res, s)
        res.new_bytes = res.outputs[0][1]  # 둘 다 만든 경우 H.264(어디서나 재생되는 파일) 기준
        res.detail = " / ".join(details) + (f" · {', '.join(notes)}" if notes else "")
        if pr.hdr and not s.tonemap_hdr:
            res.detail += " · HDR 유지 안 됨(색이 바랠 수 있음)"
        if progress:
            progress(1.0, "완료")
    except Cancelled:
        res.error = "취소됨"
        _cleanup_partial(res, s)
    except Exception as e:  # noqa: BLE001
        res.error = str(e) or type(e).__name__
        _cleanup_partial(res, s)
    finally:
        if work:
            shutil.rmtree(work, ignore_errors=True)
    return res


def _cleanup_partial(res: VideoResult, s: VideoSettings):
    """중단·실패 시 만들다 만 '.part.mp4' 파일 정리. (둘 중 하나만 끝난 경우 완성된 결과는 남겨 둠)"""
    out_dir = Path(s.output_dir) if s.output_dir else res.src.parent
    for f in out_dir.glob(res.src.stem + "*.part.mp4"):
        try:
            f.unlink()
        except OSError:
            pass


def _write_html(src: Path, res: VideoResult, s: VideoSettings):
    """웹 게시용 <video> 코드: AV1 을 먼저 시도하고, 재생 못 하는 기기(오래된 애플 기기 등)는 H.264 를 재생."""
    h264 = next(o[0] for o in res.outputs if o[3] == "h264")
    av1 = next(o[0] for o in res.outputs if o[3] == "av1")
    w, h = res.new_size
    # AV1 레벨: 1080p 이하 4.0(08), 4K 30fps 이하 5.0(12), 그 이상 5.1(13)
    px = w * h
    level = "08" if px <= 2_228_224 else ("12" if px <= 8_912_896 and (s.max_fps or 30) <= 30 else "13")
    html = (f'<video controls playsinline preload="metadata" width="{w}" height="{h}">\n'
            f'  <source src="{av1.name}" type=\'video/mp4; codecs="av01.0.{level}M.08"\'>\n'
            f'  <source src="{h264.name}" type="video/mp4">\n'
            f'</video>\n')
    (h264.parent / (src.stem + ".video.html")).write_text(html, encoding="utf-8")


def release_names():
    webp_core.release_names()
