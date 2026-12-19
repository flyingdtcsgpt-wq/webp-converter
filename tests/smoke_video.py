"""영상 엔진 동작 확인 (CI 에서 Windows / macOS 마다 실행).

번들 ffmpeg(imageio-ffmpeg)로 짧은 테스트 영상을 만들어 실제 변환해 본다.
한글·공백이 들어간 경로, VMAF 측정, AV1, HDR→SDR 변환을 확인한다.
"""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import video_core as vc  # noqa: E402

fails = []


def check(name, ok, info=""):
    print(("OK   " if ok else "FAIL ") + name + (f"  ({info})" if info else ""), flush=True)
    if not ok:
        fails.append(name)


caps = vc.capabilities()
print("capabilities:", caps, flush=True)
check("ffmpeg", bool(caps.get("ffmpeg")))
check("h264", bool(caps.get("h264")))
check("vmaf", bool(caps.get("vmaf")))
check("tonemap", bool(caps.get("tonemap")))
if fails:
    sys.exit(1)

ff = vc.find_ffmpeg()
work = Path(tempfile.mkdtemp(prefix="vsmoke "))
src_dir = work / "원본 폴더"
out_dir = work / "결과 폴더"
src_dir.mkdir()
out_dir.mkdir()


def ffmpeg(*args):
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", *args], check=True,
                   **vc._no_window())


# 1) 일반 영상 (고비트레이트 → 줄어들어야 함), 한글·공백 경로
src = src_dir / "테스트 영상.mp4"
ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=6",
       "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
       "-c:v", "libx264", "-crf", "8", "-preset", "veryfast", "-pix_fmt", "yuv420p",
       "-c:a", "aac", "-b:a", "192k", "-shortest", str(src))
pr = vc.probe(src)
check("probe", pr.width == 640 and pr.height == 360 and abs(pr.duration - 6) < 0.3 and pr.has_audio,
      f"{pr.width}x{pr.height} {pr.duration:.2f}s audio={pr.acodec}")

t = time.time()
r = vc.convert_video(src, vc.VideoSettings(codec="h264", level="best", output_dir=str(out_dir),
                                           keep_metadata=False))
dt = time.time() - t
ok = r.error is None and r.dst is not None and r.dst.exists()
check("h264 스마트 변환", ok, f"{r.orig_bytes}→{r.new_bytes} B, {dt:.1f}s, {r.detail}" if ok else str(r.error))
if ok:
    score = vc.vmaf(str(r.dst), str(src))
    check("h264 결과 VMAF ≥ 94", score >= 94, f"{score:.2f}")
    check("h264 결과가 더 작음", r.new_bytes < r.orig_bytes)
    rp = vc.probe(r.dst)
    check("h264 결과 형식", rp.vcodec == "h264" and rp.has_audio, f"{rp.vcodec} {rp.acodec}")
vc.release_names()

# 2) AV1 (품질값 직접 지정 — 윈도우·인텔 맥은 libaom 이라 느리므로 짧게)
if caps.get("av1"):
    t = time.time()
    r = vc.convert_video(src, vc.VideoSettings(codec="av1", mode="crf", crf=23, output_dir=str(out_dir)))
    ok = r.error is None and r.dst is not None and r.dst.exists()
    check(f"av1 변환 ({caps['av1']})", ok,
          f"{r.new_bytes} B, {time.time() - t:.1f}s" if ok else str(r.error))
    if ok:
        check("av1 결과 형식", vc.probe(r.dst).vcodec == "av1")
    vc.release_names()
else:
    print("SKIP av1 (인코더 없음)")

# 3) HDR(HLG) → SDR 변환
hdr = src_dir / "hdr hlg.mkv"
ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=3",
       "-vf", "setparams=color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc,"
       "format=yuv420p10le", "-c:v", "ffv1", str(hdr))
hp = vc.probe(hdr)
check("HDR 감지", hp.transfer in vc.HDR_TRANSFERS, hp.transfer)
r = vc.convert_video(hdr, vc.VideoSettings(codec="h264", mode="crf", output_dir=str(out_dir)))
ok = r.error is None and r.dst is not None and r.dst.exists()
check("HDR→SDR 변환", ok, r.detail if ok else str(r.error))
if ok:
    op = vc.probe(r.dst)
    check("SDR 결과", op.pix_fmt.startswith("yuv420p") and op.transfer not in vc.HDR_TRANSFERS,
          f"{op.pix_fmt} {op.transfer}")
vc.release_names()

# 4) 손상된 파일
bad = src_dir / "손상.mp4"
bad.write_bytes(b"not a video" * 100)
r = vc.convert_video(bad, vc.VideoSettings(output_dir=str(out_dir)))
check("손상 파일 오류 처리", r.error is not None, str(r.error))

left = [p.name for p in out_dir.iterdir() if ".part" in p.name]
check("임시 파일 없음", not left, ", ".join(left))

print("\n" + ("모두 통과" if not fails else f"실패 {len(fails)}개: {fails}"))
sys.exit(1 if fails else 0)
