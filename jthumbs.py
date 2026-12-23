#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
群晖 DSM 缩略图缓存工具（File Station + Synology Photos）

把原来两个 shell 脚本合并为一个 Python 脚本，统一处理 HEIC/JPG/PNG 图片
与 MP4/MOV 视频的缩略图缓存生成，并可清理"缓存还在、原文件已没了"的孤立目录。

缓存目录规则（功能2，默认强制，不可关闭）：
    <媒体文件所在目录>/@eaDir/<原文件名含扩展名>/
        File 缓存（仅图片）：
            SYNOFILE_THUMB_S.jpg      小缩略图
            SYNOFILE_THUMB_M.jpg      中缩略图
        Photo 缓存（图片 + 视频）：
            SYNOPHOTO_THUMB_SM.jpg    小缩略图
            SYNOPHOTO_THUMB_M.jpg     中缩略图
            SYNOPHOTO_THUMB_XL.jpg    大缩略图
    @eaDir 目录内的媒体文件一律跳过，不递归进去处理。

尺寸规则（补充要求2，均按原始比例、不放大，不超过原始分辨率）：
    File  —— 长边上限：
        S  长边上限 160
        M  长边上限 360
    Photo —— 短边约束（短边缩放到目标；原图短边已小于目标则保持原样，不放大）：
        SM 短边 240
        M  短边 320
        XL 短边 1280
    例：4000x3000 横图 → File S=160x120；Photo SM=320x240、XL=1707x1280
        1920x1080 横图 → Photo XL=保持 1920x1080（短边 1080<1280，不放大）

抽帧规则（补充要求4，默认 auto，可用 --seek 覆盖）：
    视频时长 > 10 秒 → 取第 2 秒对应帧；
    视频时长 <= 10 秒 → 取第 1 秒对应帧；
    时长未知按 <=10 秒处理；极短片(时长<=抽帧点)回退取首帧。

画面裁剪（补充要求5，默认开启，可用 --no-crop 关闭）：
    ffmpeg 抽帧默认加 -apply_cropping none，保留 HEVC 编码里的原始未裁剪画面
    （避免 iPhone 等视频的 conformance window 把边缘裁掉导致尺寸/画面不符）。
    仅当 ffmpeg 支持该选项(7.1+)时启用，否则自动回退到默认裁剪并告警。

功能开关（默认全部关闭，除功能2外都需显式指定）：
    --clean     功能3：清理孤立缓存（原文件不存在但 @eaDir 子目录还在）
    --file      功能4：生成 File 缓存（仅图片）
    --photo     功能5：生成 Photo 缓存（图片和视频）
    --force     覆盖已有缓存（默认已是"不存在才生成"）
    --dry-run   只预览不落盘（强烈建议先跑一次）
    --seek T    视频抽帧时间点：auto(默认,>10秒取第2秒/否则第1秒)、秒数、mid(中间时刻)
    --no-crop   关闭保留原始未裁剪画面（默认加 -apply_cropping none）
    --max-depth N  限制递归深度（0 表示只处理给定目录顶层）
    --magick / --ffmpeg / --ffprobe  手动指定工具路径
    --file-s / --file-m / --photo-sm / --photo-m / --photo-xl  覆盖各档目标像素

依赖：
    图片用 ImageMagick（magick 或 IM6 convert），视频用 ffmpeg/ffprobe。
    脚本会自动在常见路径和 PATH 中探测，探测不到时用 --xxx 手动指定。

用法示例：
    # 预览将清理哪些孤立缓存（不执行）
    python3 jthumbs.py /volume1/photo --clean --dry-run
    # 真正清理
    python3 jthumbs.py /volume1/photo --clean
    # 为目录下所有图片生成 File + Photo 缓存
    python3 jthumbs.py /volume1/photo --file --photo
    # 只处理单个视频的 Photo 缓存，取中间帧
    python3 jthumbs.py /volume1/photo/IMG_2191.MOV --photo --seek mid
    # 强制重建某目录全部缓存
    python3 jthumbs.py /volume1/photo --file --photo --force
    # 一次做完：清理 + 生成，且只递归 2 层
    python3 jthumbs.py /volume1/photo --clean --file --photo --max-depth 2

生成后让 Photos 重读缓存：
    synopkgctl stop SynologyPhotos && synopkgctl start SynologyPhotos
"""

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# 常量：扩展名
# ---------------------------------------------------------------------------
CACHE_DIR = "@eaDir"

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".heic", ".heif", ".hif"}
VIDEO_EXTS = {".mp4", ".mov"}
HEIC_EXTS = {".heic", ".heif", ".hif"}

# 生成成功后清掉的失败标记（注意：不含 SYNOPHOTO_FILM.fail，那是播放片失败，与缩略图无关）
FAIL_MARKERS = (
    "SYNOPHOTO_THUMB_SM.fail",
    "SYNOPHOTO_THUMB_M.fail",
    "SYNOPHOTO_THUMB_XL.fail",
)

log = logging.getLogger("thumbs")


# ---------------------------------------------------------------------------
# 尺寸规则：mode='long' 长边上限；mode='short' 短边约束
# ---------------------------------------------------------------------------
def build_size_specs(args):
    """根据参数构造各档缓存规格：(文件名, 约束模式, 目标像素)。"""
    return {
        "file": [
            ("SYNOFILE_THUMB_S.jpg", "long", args.file_s),
            ("SYNOFILE_THUMB_M.jpg", "long", args.file_m),
        ],
        "photo": [
            ("SYNOPHOTO_THUMB_SM.jpg", "short", args.photo_sm),
            ("SYNOPHOTO_THUMB_M.jpg", "short", args.photo_m),
            ("SYNOPHOTO_THUMB_XL.jpg", "short", args.photo_xl),
        ],
    }


def calc_target(orig_w, orig_h, mode, target):
    """按约束与原始比例计算目标 (w, h)；只缩小不放大，不超过原始分辨率。

    long  : 长边 = min(target, 原长边)，短边按比例
    short : 短边 = min(target, 原短边)，长边按比例（原图短边已小于目标则原样保留）
    """
    if not orig_w or not orig_h or orig_w <= 0 or orig_h <= 0:
        return None
    short = min(orig_w, orig_h)
    long = max(orig_w, orig_h)
    if mode == "long":
        eff = min(target, long)
        scale = eff / float(long)
    else:  # short
        eff = min(target, short)
        scale = eff / float(short)
    scale = min(scale, 1.0)  # 双保险：绝不放大
    w = max(1, int(round(orig_w * scale)))
    h = max(1, int(round(orig_h * scale)))
    return w, h


# ---------------------------------------------------------------------------
# 抽帧时间点（补充要求4）
# ---------------------------------------------------------------------------
SEEK_AUTO_THRESHOLD = 10.0   # 时长超过该秒数取第 2 秒，否则第 1 秒
SEEK_AUTO_LONG = 2.0
SEEK_AUTO_SHORT = 1.0


def calc_seek(duration, seek_arg):
    """根据视频时长与 --seek 参数计算抽帧时间点。

    auto（默认）：时长 > 10 秒取第 2 秒，否则取第 1 秒。
    mid         ：取中间时刻（时长/2）。
    数字        ：取指定秒数。
    解析失败    ：回退到 auto 规则。
    最后若时间点 >= 时长（极短片），回退为 0 秒取首帧。
    """
    dur = duration or 0
    if seek_arg == "mid":
        t = round(dur / 2.0, 2) if dur else 0
    elif seek_arg == "auto":
        t = SEEK_AUTO_LONG if dur > SEEK_AUTO_THRESHOLD else SEEK_AUTO_SHORT
    else:
        try:
            t = float(seek_arg)
        except (ValueError, TypeError):
            t = SEEK_AUTO_LONG if dur > SEEK_AUTO_THRESHOLD else SEEK_AUTO_SHORT
    if dur and t >= dur:
        t = 0
    return t


# ---------------------------------------------------------------------------
# 工具探测
# ---------------------------------------------------------------------------
def _first_executable(candidates):
    """返回第一个存在且可执行的路径，找不到返回 None。"""
    for c in candidates:
        if not c:
            continue
        try:
            if os.path.isfile(c) and os.access(c, os.X_OK):
                return c
        except OSError:
            continue
    return None


def _is_imagemagick(path):
    """校验可执行文件确实输出 ImageMagick 版本信息。

    避免把其他平台的同名程序误认成 ImageMagick，例如 Windows 的
    C:\\Windows\\system32\\convert.EXE（磁盘转换工具，并非 ImageMagick）。
    """
    try:
        r = subprocess.run(
            [path, "-version"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            universal_newlines=True, errors="replace", timeout=10,
        )
        return "imagemagick" in (r.stdout or "").lower()
    except Exception:  # noqa: BLE001
        return False


def find_magick(explicit=None):
    """优先 IM7 的 magick，回退 IM6 的 convert；都经过 ImageMagick 身份校验。"""
    if explicit:
        return explicit

    def valid(c):
        if not c:
            return False
        try:
            if not (os.path.isfile(c) and os.access(c, os.X_OK)):
                return False
        except OSError:
            return False
        return _is_imagemagick(c)

    for c in [
        "/usr/local/bin/magick",
        "/var/packages/imagemagick/target/bin/magick",
        "/volume1/@appstore/imagemagick/bin/magick",
        "/volume2/@appstore/imagemagick/bin/magick",
    ]:
        if valid(c):
            return c
    p = shutil.which("magick")
    if p and valid(p):
        return p
    for c in ["/usr/bin/convert", "/bin/convert", "/usr/local/bin/convert"]:
        if valid(c):
            return c
    p = shutil.which("convert")
    if p and valid(p):
        return p
    return None


def find_ffmpeg(explicit=None):
    if explicit:
        return explicit
    p = _first_executable([
        "/usr/local/bin/ffmpeg",
        "/var/packages/ffmpeg7/target/bin/ffmpeg",
        "/var/packages/ffmpeg/target/bin/ffmpeg",
        "/var/packages/CodecPack/target/bin/ffmpeg41",
        "/usr/bin/ffmpeg",
    ])
    if p:
        return p
    return shutil.which("ffmpeg")


def find_ffprobe(explicit=None, ffmpeg=None):
    if explicit:
        return explicit
    if ffmpeg:
        p = _first_executable([os.path.join(os.path.dirname(ffmpeg), "ffprobe")])
        if p:
            return p
    p = _first_executable([
        "/usr/local/bin/ffprobe",
        "/var/packages/ffmpeg7/target/bin/ffprobe",
        "/var/packages/ffmpeg/target/bin/ffprobe",
        "/usr/bin/ffprobe",
    ])
    if p:
        return p
    return shutil.which("ffprobe")


def magick_supports_heic(magick):
    """探测当前 ImageMagick 是否声明支持 HEIC，不支持时给出警告。"""
    try:
        out = subprocess.run(
            [magick, "-list", "format"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, errors="replace", timeout=20,
        ).stdout or ""
        return ("HEIC" in out.upper()) or ("HEIF" in out.upper())
    except Exception:
        return False


def ffmpeg_supports_apply_cropping(ffmpeg):
    """探测 ffmpeg 是否支持 -apply_cropping（7.1+ 引入）。

    不支持却不加判断地传该参数会导致命令失败，因此先探测再决定是否启用。
    """
    try:
        r = subprocess.run(
            [ffmpeg, "-h", "full"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            universal_newlines=True, errors="replace", timeout=20,
        )
        return "-apply_cropping" in (r.stdout or "")
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 命令执行
# ---------------------------------------------------------------------------
def run_cmd(cmd, timeout):
    """执行命令，成功返回 True。失败时打印精简错误。"""
    try:
        r = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, errors="replace", timeout=timeout,
        )
        if r.returncode == 0:
            return True
        err = (r.stderr or "").strip().replace("\n", " ")
        log.error("    命令失败(%d): %s", r.returncode, err[:300])
        return False
    except subprocess.TimeoutExpired:
        log.error("    命令超时(%ss): %s", timeout, os.path.basename(cmd[0]))
        return False
    except Exception as exc:  # noqa: BLE001
        log.error("    命令异常: %s", exc)
        return False


# ---------------------------------------------------------------------------
# 原始尺寸探测
# ---------------------------------------------------------------------------
def probe_image_size(magick, src, is_heic, timeout):
    """返回图片经 auto-orient 后的 (宽, 高)；失败返回 None。"""
    inp = "{0}[0]".format(src) if is_heic else str(src)
    try:
        r = subprocess.run(
            [magick, inp, "-auto-orient", "-format", "%w %h", "info:"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, errors="replace", timeout=timeout,
        )
        if r.returncode == 0:
            parts = r.stdout.strip().split()
            if len(parts) >= 2:
                w, h = int(parts[0]), int(parts[1])
                if w > 0 and h > 0:
                    return w, h
    except Exception:  # noqa: BLE001
        pass
    return None


def probe_video_info(ffprobe, src, timeout):
    """返回 {w,h,duration}（w/h 已按旋转矩阵交换为显示方向）；失败返回 None。"""
    if not ffprobe:
        return None
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0",
             "-show_streams", "-show_format", "-of", "json", str(src)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, errors="replace", timeout=timeout,
        )
        if r.returncode != 0:
            return None
        data = json.loads(r.stdout or "{}")
        streams = data.get("streams") or []
        if not streams:
            return None
        st = streams[0]
        w = int(st.get("width", 0) or 0)
        h = int(st.get("height", 0) or 0)
        if w <= 0 or h <= 0:
            return None
        # 旋转角：新版 side_data_list 的 rotation；旧版 tags.rotate
        rot = 0.0
        for sd in st.get("side_data_list", []) or []:
            if "rotation" in sd:
                try:
                    rot = float(sd["rotation"])
                except (ValueError, TypeError):
                    pass
                break
        if not rot:
            try:
                rot = float((st.get("tags") or {}).get("rotate", 0) or 0)
            except (ValueError, TypeError):
                pass
        if abs(rot) % 180 == 90:
            w, h = h, w
        try:
            dur = float((data.get("format") or {}).get("duration", 0) or 0)
        except (ValueError, TypeError):
            dur = 0.0
        return {"w": w, "h": h, "duration": dur}
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 缓存生成
# ---------------------------------------------------------------------------
def gen_image_thumb(magick, src, dst, size, is_heic, args):
    """用 ImageMagick 生成一张图片缩略图（尺寸已精确算好）。"""
    w, h = size
    if args.dry_run:
        log.debug("    [预览 IMG %dx%d] %s", w, h, dst.name)
        return True
    inp = "{0}[0]".format(src) if is_heic else str(src)
    # ! 强制精确尺寸（我们已按比例算好，仅消除四舍五入的 1px 误差）
    cmd = [magick, inp, "-auto-orient", "-resize", "{0}x{1}!".format(w, h),
           "-quality", "85", str(dst)]
    return run_cmd(cmd, args.timeout)


def gen_video_thumb(ffmpeg, src, dst, size, seek, args, apply_cropping=True):
    """用 ffmpeg 抽取一帧并缩放到精确尺寸（尺寸已按比例算好）。

    apply_cropping=True 时在输入选项里加 -apply_cropping none，
    保留 HEVC 编码里的原始未裁剪画面（不加则 ffmpeg 默认按 conformance window 裁剪）。
    """
    w, h = size
    if args.dry_run:
        log.debug("    [预览 VIDEO %dx%d t=%s crop=%s] %s",
                  w, h, seek, "none" if apply_cropping else "默认", dst.name)
        return True
    # -apply_cropping 是输入选项，必须放在 -i 之前
    cmd = [ffmpeg, "-y"]
    if apply_cropping:
        cmd += ["-apply_cropping", "none"]
    cmd += ["-ss", str(seek), "-i", str(src), "-frames:v", "1",
            "-vf", "scale={0}:{1}".format(w, h), "-q:v", "2", str(dst)]
    return run_cmd(cmd, args.timeout)


def _all_present(cache_dir, specs):
    """specs 中所有缓存文件都存在且非空才视为完整。specs 元素是 (name, mode, target)。"""
    for spec in specs:
        p = cache_dir / spec[0]
        if not p.is_file() or p.stat().st_size == 0:
            return False
    return True


def process_media(src, args, tools, specs, stats):
    """处理单个媒体文件：按开关生成缺失的 File / Photo 缓存。"""
    ext = src.suffix.lower()
    is_image = ext in IMAGE_EXTS
    is_video = ext in VIDEO_EXTS
    if not (is_image or is_video):
        return

    need_file = args.file and is_image
    need_photo = args.photo
    if not need_file and not need_photo:
        return

    # 功能2：缓存按原文件名建目录，放在该文件所在目录的 @eaDir 下
    cache_dir = src.parent / CACHE_DIR / src.name

    file_done = need_file and _all_present(cache_dir, specs["file"])
    photo_done = need_photo and _all_present(cache_dir, specs["photo"])
    if not args.force and (not need_file or file_done) and (not need_photo or photo_done):
        stats["skip"] += 1
        log.debug("跳过（缓存完整）: %s", src)
        return

    if not args.dry_run:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.error("无法创建缓存目录 %s: %s", cache_dir, exc)
            stats["fail"] += 1
            return

    log.info("处理: %s", src)

    # ---- 探测一次原始尺寸，供所有档位共用 ----
    magick = tools.get("magick")
    ffmpeg = tools.get("ffmpeg")
    orig = None
    info = None

    if is_image:
        if not magick:
            if args.dry_run:
                magick = "(预览环境未安装 magick)"
            else:
                log.error("  跳过图片：找不到 ImageMagick，请用 --magick 指定")
                stats["fail"] += 1
                return
        orig = probe_image_size(magick, src, ext in HEIC_EXTS, args.timeout)
    else:
        if not ffmpeg:
            if args.dry_run:
                ffmpeg = "(预览环境未安装 ffmpeg)"
            else:
                log.error("  跳过视频：找不到 ffmpeg，请用 --ffmpeg 指定")
                stats["fail"] += 1
                return
        info = probe_video_info(tools.get("ffprobe"), src, args.timeout)
        if info:
            orig = (info["w"], info["h"])

    if orig is None and not args.dry_run:
        kind = "图片" if is_image else "视频"
        log.error("  无法探测%s原始尺寸，跳过: %s", kind, src)
        stats["fail"] += 1
        return

    # ---- 视频抽帧时间点（补充要求4：>10s 取第2秒，<=10s 取第1秒）----
    seek = 1
    if is_video:
        dur = info.get("duration", 0) if info else 0
        seek = calc_seek(dur, args.seek)
        log.info("  原始 %dx%d，时长 %ss，抽帧 t=%s 秒",
                 orig[0] if orig else 0, orig[1] if orig else 0, dur, seek)

    # ---- 逐档生成 ----
    targets = []
    if need_file and (args.force or not file_done):
        targets.extend(specs["file"])
    if need_photo and (args.force or not photo_done):
        targets.extend(specs["photo"])

    ok = True
    seen = set()
    for name, mode, target in targets:
        if name in seen:
            continue
        seen.add(name)
        if orig:
            size = calc_target(orig[0], orig[1], mode, target)
        else:
            size = (target, target)  # dry-run 且无工具时的占位
        if is_image:
            good = gen_image_thumb(magick, src, cache_dir / name, size, ext in HEIC_EXTS, args)
        else:
            good = gen_video_thumb(ffmpeg, src, cache_dir / name, size, seek, args,
                                   apply_cropping=tools.get("apply_cropping", False))
        if not good:
            ok = False

    # 生成成功后清掉对应失败标记（不碰 SYNOPHOTO_FILM.fail）
    if ok and not args.dry_run:
        for name in FAIL_MARKERS:
            p = cache_dir / name
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    stats["ok" if ok else "fail"] += 1
    log.info("  %s %s", "OK  " if ok else "FAIL", src)


# ---------------------------------------------------------------------------
# 功能3：清理孤立缓存
# ---------------------------------------------------------------------------
def clean_orphans(root, args, stats):
    """删除 @eaDir 下"原文件已不存在"的缓存子目录。"""
    if root.is_file():
        log.warning("单文件模式无需清理孤立缓存，跳过 --clean。")
        return

    ea_dirs = []
    try:
        for p in root.rglob(CACHE_DIR):
            if not p.is_dir():
                continue
            rel = p.relative_to(root)
            if CACHE_DIR in rel.parts[:-1]:
                continue
            ea_dirs.append(p)
    except OSError as exc:
        log.error("扫描 @eaDir 失败: %s", exc)
        return

    for ea in ea_dirs:
        parent = ea.parent
        try:
            children = list(ea.iterdir())
        except OSError as exc:
            log.warning("无法读取 %s: %s", ea, exc)
            continue
        for sub in children:
            # 只处理目录（@SynoEAStream 等是文件，跳过）
            if not sub.is_dir():
                continue
            original = parent / sub.name
            if original.exists():
                continue
            stats["orphan"] += 1
            if args.dry_run:
                log.info("[预览] 孤立缓存: %s", sub)
            else:
                try:
                    shutil.rmtree(str(sub))
                    log.info("已删除孤立缓存: %s", sub)
                    stats["cleaned"] += 1
                except OSError as exc:
                    log.error("删除失败 %s: %s", sub, exc)


# ---------------------------------------------------------------------------
# 遍历媒体文件（功能1：目录递归 / 单文件）
# ---------------------------------------------------------------------------
def iter_media(root, args):
    if root.is_file():
        yield root
        return
    try:
        entries = list(root.rglob("*"))
    except OSError as exc:
        log.error("遍历目录失败 %s: %s", root, exc)
        return
    for p in entries:
        if not p.is_file():
            continue
        # 功能2：@eaDir 内的媒体文件一律不处理
        if CACHE_DIR in p.parts:
            continue
        ext = p.suffix.lower()
        if ext not in IMAGE_EXTS and ext not in VIDEO_EXTS:
            continue
        # 功能1 的 --max-depth：相对 root 的层数（0 = 仅顶层）
        if args.max_depth is not None:
            depth = len(p.relative_to(root).parts) - 1
            if depth > args.max_depth:
                continue
        yield p


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def setup_logging(verbose, logfile):
    level = logging.DEBUG if verbose else logging.INFO
    fmt = logging.Formatter("%(levelname)s %(message)s")
    log.setLevel(level)
    log.handlers = []

    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    ch.setLevel(level)
    log.addHandler(ch)

    if logfile:
        try:
            fh = logging.FileHandler(logfile, encoding="utf-8")
            fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            fh.setLevel(level)
            log.addHandler(fh)
        except OSError as exc:
            print("无法打开日志文件 {0}: {1}".format(logfile, exc), file=sys.stderr)


def build_parser():
    ap = argparse.ArgumentParser(
        prog="jthumbs.py",
        description="群晖 DSM 缩略图缓存生成/清理工具（File Station + Synology Photos）",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    ap.add_argument("path", help="媒体文件或目录（目录则递归处理，@eaDir 自动跳过）")
    ap.add_argument("--clean", action="store_true",
                    help="功能3：清理孤立缓存（@eaDir 子目录对应的原文件已不存在）")
    ap.add_argument("--file", action="store_true",
                    help="功能4：生成 File 缓存（SYNOFILE_THUMB_*，仅图片，长边上限）")
    ap.add_argument("--photo", action="store_true",
                    help="功能5：生成 Photo 缓存（SYNOPHOTO_THUMB_*，图片和视频，短边约束）")
    ap.add_argument("--force", "-f", action="store_true",
                    help="覆盖已有缓存（默认仅生成缺失的）")
    ap.add_argument("--dry-run", "-n", action="store_true",
                    help="只预览将要做的操作，不实际修改（建议先用它验证）")
    ap.add_argument("--seek", default="auto",
                    help="视频抽帧时间点：auto=视频>10秒取第2秒/否则第1秒（默认）、"
                         "秒数、mid=取中间时刻")
    ap.add_argument("--no-crop", action="store_true",
                    help="关闭'保留原始未裁剪画面'（默认加 -apply_cropping none；"
                         "加了本开关则按 ffmpeg 默认裁剪）")
    ap.add_argument("--max-depth", type=int, default=None,
                    help="限制递归深度，0=仅给定目录顶层，默认不限")
    ap.add_argument("--timeout", type=int, default=120,
                    help="单个转换命令超时秒数，默认 120")
    ap.add_argument("--file-s", type=int, default=160, help="File S 长边上限（默认 160）")
    ap.add_argument("--file-m", type=int, default=360, help="File M 长边上限（默认 360）")
    ap.add_argument("--photo-sm", type=int, default=240, help="Photo SM 短边（默认 240）")
    ap.add_argument("--photo-m", type=int, default=320, help="Photo M 短边（默认 320）")
    ap.add_argument("--photo-xl", type=int, default=1280, help="Photo XL 短边（默认 1280）")
    ap.add_argument("--magick", help="手动指定 ImageMagick(magick/convert) 路径")
    ap.add_argument("--ffmpeg", help="手动指定 ffmpeg 路径")
    ap.add_argument("--ffprobe", help="手动指定 ffprobe 路径")
    ap.add_argument("--log", dest="logfile", help="同时把日志写入该文件")
    ap.add_argument("-v", "--verbose", action="store_true", help="输出调试级日志")
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)

    setup_logging(args.verbose, args.logfile)

    root = Path(args.path).expanduser()
    if not root.exists():
        log.error("路径不存在: %s", root)
        return 2

    if not (args.clean or args.file or args.photo):
        log.warning("未指定任何操作（--clean / --file / --photo），不会修改任何文件。")
        log.warning("提示：加 --dry-run 预览，或参考 --help。")
        return 0

    if args.dry_run:
        log.info("===== DRY-RUN 预览模式：不会实际修改文件 =====")

    specs = build_size_specs(args)

    # 工具探测：按需进行
    tools = {}
    if args.file or args.photo:
        need_img = args.file or args.photo
        need_vid = args.photo
        if need_img:
            tools["magick"] = find_magick(args.magick)
            if tools["magick"]:
                log.info("ImageMagick: %s", tools["magick"])
                if not args.dry_run and not magick_supports_heic(tools["magick"]):
                    log.warning("当前 ImageMagick 未声明 HEIC 支持，HEIC 转换可能失败。")
            else:
                log.warning("未找到 ImageMagick。图片缓存无法生成，请用 --magick 指定。")
        if need_vid:
            tools["ffmpeg"] = find_ffmpeg(args.ffmpeg)
            tools["ffprobe"] = find_ffprobe(args.ffprobe, tools.get("ffmpeg"))
            if tools["ffmpeg"]:
                log.info("ffmpeg     : %s", tools["ffmpeg"])
                log.info("ffprobe    : %s", tools.get("ffprobe") or "未找到（mid/短片回退将不可用）")
                # 补充要求5：默认保留原始未裁剪画面（_apply_cropping none）
                if args.no_crop:
                    tools["apply_cropping"] = False
                    log.info("画面裁剪  : 按 ffmpeg 默认（--no-crop 已关闭保留原始画面）")
                elif ffmpeg_supports_apply_cropping(tools["ffmpeg"]):
                    tools["apply_cropping"] = True
                    log.info("画面裁剪  : -apply_cropping none（保留原始未裁剪画面）")
                else:
                    tools["apply_cropping"] = False
                    log.warning("当前 ffmpeg 不支持 -apply_cropping（需 7.1+），"
                                "将按默认裁剪处理；如需原始画面请升级 ffmpeg。")
            else:
                log.warning("未找到 ffmpeg。视频缓存无法生成，请用 --ffmpeg 指定。")

    stats = {"ok": 0, "fail": 0, "skip": 0, "orphan": 0, "cleaned": 0}

    # 功能3：清理孤立缓存（先做，避免为已删文件生成缓存）
    if args.clean:
        log.info("---- 清理孤立缓存 ----")
        clean_orphans(root, args, stats)

    # 功能4/5：生成缓存
    if args.file or args.photo:
        log.info("---- 生成缩略图缓存 ----")
        count = 0
        for media in iter_media(root, args):
            count += 1
            process_media(media, args, tools, specs, stats)
        log.info("扫描到媒体文件: %d 个", count)

    # 汇总
    log.info("=" * 46)
    log.info("完成：成功 %d，失败 %d，跳过 %d；孤立缓存 %d（已清理 %d）",
             stats["ok"], stats["fail"], stats["skip"], stats["orphan"], stats["cleaned"])
    if args.dry_run:
        log.info("以上为预览，未实际修改。去掉 --dry-run 即执行。")
    elif stats["ok"] > 0:
        log.info("如需让 Photos 重读缓存：synopkgctl stop SynologyPhotos && synopkgctl start SynologyPhotos")
    return 0 if stats["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
