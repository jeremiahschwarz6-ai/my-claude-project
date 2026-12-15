#!/usr/bin/env python3
"""Long-form edit pipeline: transcript + edit config -> tightened, captioned, leveled video.

Usage:
  python3 tools/edit_longform.py CONFIG.json [--preview] [--plan-only]

What it does (never modifies the raw file):
  1. Builds keep-segments from word timestamps: removes dead air (gaps > gap_s),
     removes phrases listed in config["remove"] (retakes, stumbles, rambles).
  2. Alternates a punch-in zoom at visible jump cuts so cuts feel intentional.
  3. Renders each segment, concatenates, burns text-card overlays (ASS),
     levels loudness to -14 LUFS, writes chapters + SRT captions mapped to the new timeline.
"""
import json, os, re, subprocess, sys, shutil

def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"FAILED: {' '.join(cmd[:6])}...\n{r.stderr[-2000:]}")
    return r

def norm(w):
    return re.sub(r"[^a-z0-9$]", "", w.lower())

def load_words(path):
    segs = json.load(open(path))
    return [w for s in segs for w in s["words"]]

def find_phrase(words, near, phrase, window=8.0):
    """Return (start, end) of the word sequence matching `phrase` closest to time `near`."""
    target = [norm(t) for t in phrase.split() if norm(t)]
    best = None
    for i in range(len(words)):
        if abs(words[i]["s"] - near) > window:
            continue
        j, k = i, 0
        while j < len(words) and k < len(target):
            nw = norm(words[j]["w"])
            if not nw:
                j += 1; continue
            if nw != target[k]:
                break
            j += 1; k += 1
        if k == len(target):
            cand = (words[i]["s"], words[j - 1]["e"])
            if best is None or abs(cand[0] - near) < abs(best[0] - near):
                best = cand
    if best is None:
        sys.exit(f"Phrase not found near {near}s: {phrase!r}")
    return best

def speech_intervals(wav, cfg):
    """Speech regions from the audio envelope (20 ms RMS), relative to the room's noise floor."""
    import wave, numpy as np
    wf = wave.open(wav); sr = wf.getframerate()
    x = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    hop = int(sr * 0.02); n = len(x) // hop
    db = 20 * np.log10(np.sqrt((x[:n * hop].reshape(n, hop) ** 2).mean(1)) + 1e-9)
    floor, loud = np.percentile(db, 10), np.percentile(db, 90)
    thr = floor + cfg.get("speech_rel_db", 0.35) * (loud - floor)
    on = db > thr
    out, i = [], 0
    while i < n:
        if on[i]:
            j = i
            while j < n and on[j]:
                j += 1
            out.append([i * 0.02, j * 0.02]); i = j
        else:
            i += 1
    return out, float(thr)

def build_segments(words, cfg):
    gap, pad = cfg.get("gap_s", 0.30), cfg.get("pad_s", 0.10)
    removes = [find_phrase(words, r["near"], r["phrase"]) for r in cfg.get("remove", [])]
    removes += [tuple(r) for r in cfg.get("remove_ranges", [])]
    speech, thr = speech_intervals(cfg["audio_wav"], cfg)
    # pad, then merge regions whose silent gap is short enough to sound natural
    segs = []
    for s, e in speech:
        s, e = max(0.0, s - pad), e + pad
        if segs and s - segs[-1][1] <= gap:
            segs[-1][1] = e
        else:
            segs.append([s, e])
    # drop blips (breaths, clicks) that carry no words
    segs = [x for x in segs if x[1] - x[0] >= 0.25 and any(w["s"] < x[1] and w["e"] > x[0] for w in words)]
    # subtract content removals
    for a, b in removes:
        nxt = []
        for s, e in segs:
            if e <= a or s >= b:
                nxt.append([s, e])
            else:
                if s < a - 0.05: nxt.append([s, a])
                if e > b + 0.05: nxt.append([b, e])
        segs = nxt
    if segs and segs[0][0] < 0.6 and not any(a <= 0.05 for a, b in removes):
        segs[0][0] = 0.0  # never clip the very first word of the recording
    if cfg.get("end_at"):
        segs = [[s, min(e, cfg["end_at"])] for s, e in segs if s < cfg["end_at"]]
    return [x for x in segs if x[1] - x[0] >= 0.2]

def assign_zoom(segs, cfg):
    """Toggle between zoom levels at cuts that skip >= zoom_gap_s of source (visible jumps)."""
    levels, zg = cfg.get("zoom_levels", [1.0, 1.12]), cfg.get("zoom_gap_s", 0.6)
    z, out = 0, []
    for i, (s, e) in enumerate(segs):
        if i and (cfg.get("zoom_every_cut") or s - segs[i - 1][1] >= zg):
            z = (z + 1) % len(levels)
        out.append((s, e, levels[z]))
    return out

def mapper(segs):
    starts, acc = [], 0.0
    for s, e, *_ in segs:
        starts.append(acc); acc += e - s
    body = [(sg, st) for sg, st in zip(segs, starts) if not (len(sg) > 3 and sg[3])]
    def m(t):
        for (s, e, *_), st in body:
            if t < s:
                return st
            if s <= t <= e:
                return st + (t - s)
        return acc
    return m, acc

def removes_for_caps(words, cfg, _cache={}):
    k = id(cfg)
    if k not in _cache:
        _cache[k] = [find_phrase(words, r["near"], r["phrase"]) for r in cfg.get("remove", [])]
    return _cache[k]

def make_sfx(work):
    w, h = os.path.join(work, "whoosh.wav"), os.path.join(work, "hit.wav")
    run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anoisesrc=d=0.5:c=pink:a=0.6:r=48000",
         "-af", "highpass=f=400,lowpass=f=5000,afade=t=in:d=0.28:curve=exp,afade=t=out:st=0.28:d=0.22,volume=0.22,aformat=channel_layouts=stereo", w])
    run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=55:d=0.5:r=48000", "-f", "lavfi", "-i", "anoisesrc=d=0.08:c=white:a=0.5:r=48000",
         "-filter_complex", "[0]afade=t=out:st=0.05:d=0.45,volume=0.9[a];[1]lowpass=f=2500,volume=0.4[b];[a][b]amix=inputs=2:normalize=0,aformat=channel_layouts=stereo", h])
    return {"whoosh": w, "hit": h}

def ts_ass(t):
    h, r = divmod(max(t, 0), 3600); mi, se = divmod(r, 60)
    return f"{int(h)}:{int(mi):02d}:{se:05.2f}"

def ts_srt(t):
    h, r = divmod(max(t, 0), 3600); mi, se = divmod(r, 60)
    return f"{int(h):02d}:{int(mi):02d}:{int(se):02d},{int((se % 1) * 1000):03d}"

def ts_ch(t):
    mi, se = divmod(int(t), 60)
    return f"{mi}:{se:02d}"

ASS_HEAD = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Card,Inter Display Black,88,&H00FFFFFF,&H000000FF,&H00111111,&HB4000000,1,0,0,0,100,100,0,0,3,18,0,8,80,80,70,1
Style: Accent,Inter Display Black,88,&H002E10C8,&H000000FF,&H00FFFFFF,&HB4FFFFFF,1,0,0,0,100,100,0,0,3,18,0,8,80,80,70,1
Style: Quote,Inter Display Black,72,&H00FFFFFF,&H000000FF,&H002E10C8,&HB42E10C8,1,0,0,0,100,100,0,0,3,22,0,8,140,140,70,1
Style: Chapter,Inter Display ExtraBold,40,&H00FFFFFF,&H000000FF,&H002E10C8,&HFF2E10C8,1,0,0,0,100,100,2,0,3,14,0,7,60,60,50,1
Style: Sub,Inter Display Black,76,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,1,0,0,0,100,100,0,0,1,6,3,2,80,80,70,1
Style: SlamBG,Inter Display Black,10,&H002E10C8,&H000000FF,&H002E10C8,&H002E10C8,1,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1
Style: Slam,Inter Display Black,190,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,1,0,0,0,100,100,0,0,1,0,0,5,60,60,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
POP = r"{\fad(120,150)\t(0,140,\fscx106\fscy106)\t(140,260,\fscx100\fscy100)}"

def main():
    cfg_path = sys.argv[1]
    preview = "--preview" in sys.argv
    plan_only = "--plan-only" in sys.argv
    cfg = json.load(open(cfg_path))
    words = load_words(cfg["transcript"])
    body = build_segments(words, cfg)
    segs = assign_zoom(body, cfg)
    if cfg.get("cold_open"):
        # tease the strongest moment first, at punch-in zoom; it also stays in place later
        a, b = cfg["cold_open"]
        cold = [(max(s, a), min(e, b), cfg.get("zoom_levels", [1.0, 1.12])[-1], True) for s, e, _ in segs if e > a and s < b]
        segs = cold + segs
    sample = float(sys.argv[sys.argv.index("--sample") + 1]) if "--sample" in sys.argv else None
    if sample:
        acc, cut = 0.0, []
        for g in segs:
            if acc >= sample: break
            cut.append(g); acc += g[1] - g[0]
        segs = cut
    m, total = mapper(segs)
    last_src = max(g[1] for g in segs if not (len(g) > 3 and g[3]))
    cfg["overlays"] = [o for o in cfg.get("overlays", []) if o["at"] < last_src]
    cfg["slams"] = [o for o in cfg.get("slams", []) if o["at"] < last_src]
    cfg["chapters"] = [c for i, c in enumerate(cfg.get("chapters", [])) if i == 0 or c["at"] < last_src]
    src_len = words[-1]["e"]
    out_dir = cfg["out_dir"]; os.makedirs(out_dir, exist_ok=True)
    work = cfg["work_dir"]; os.makedirs(work, exist_ok=True)
    print(f"source {src_len:.1f}s -> edited {total:.1f}s ({len(segs)} segments, cut {src_len - total:.1f}s)")

    # chapters (YouTube needs the first at 0:00)
    chapters = [(0.0 if i == 0 else m(c["at"]), c["title"]) for i, c in enumerate(cfg.get("chapters", []))]
    with open(os.path.join(out_dir, "chapters.txt"), "w") as f:
        for t, title in chapters:
            f.write(f"{ts_ch(t)} {title}\n")

    # overlays (ASS)
    ass = [ASS_HEAD]
    for c in chapters[1:]:
        ass.append(f"Dialogue: 1,{ts_ass(c[0] + 0.2)},{ts_ass(c[0] + 3.2)},Chapter,,0,0,0,,{{\\fad(200,200)}}{c[1].upper()}\n")
    for o in cfg.get("overlays", []):
        t = m(o["at"]); d = o.get("dur", 3.0)
        ass.append(f"Dialogue: 2,{ts_ass(t)},{ts_ass(t + d)},{o.get('style', 'Card')},,0,0,0,,{POP}{o['text']}\n")
    sfx_events = [(m(o["at"]), "whoosh") for o in cfg.get("overlays", [])] + [(c[0] + 0.2, "whoosh") for c in chapters[1:]]
    for sl in cfg.get("slams", []):
        t = m(sl["at"]); d = sl.get("dur", 1.1)
        ass.append(f"Dialogue: 5,{ts_ass(t)},{ts_ass(t + d)},SlamBG,,0,0,0,,{{\\p1}}m 0 0 l 1920 0 1920 1080 0 1080{{\\p0}}\n")
        ass.append(f"Dialogue: 6,{ts_ass(t)},{ts_ass(t + d)},Slam,,0,0,0,,{{\\fscx130\\fscy130\\t(0,120,\\fscx100\\fscy100)}}{sl['text']}\n")
        sfx_events.append((t, "hit"))
    if cfg.get("captions_burn"):
        acc_c = 0.0
        for s0, e0, *_ in segs:
            sw = [w for w in words if s0 - 0.06 <= w["s"] < e0 - 0.04 and not any(a - .01 <= w["s"] and w["e"] <= b + .01 for a, b in removes_for_caps(words, cfg))]
            ch_ = []
            for k, w in enumerate(sw):
                ch_.append(w)
                if len(ch_) == 3 or w["w"].strip().endswith((".", ",", "?", "!")) or k == len(sw) - 1:
                    st = acc_c + max(ch_[0]["s"], s0) - s0
                    en = acc_c + min(sw[k + 1]["s"] if k + 1 < len(sw) else e0, e0) - s0
                    txt = "".join(x["w"] for x in ch_).strip().upper().rstrip(".,")
                    for f_, t_ in cfg.get("caption_fixes", {}).items():
                        txt = txt.replace(f_.upper(), t_.upper())
                    txt = " ".join("{\\c&H2E10C8&}" + t_ + "{\\c&HFFFFFF&}" if any(c.isdigit() for c in t_) else t_ for t_ in txt.split())
                    ass.append(f"Dialogue: 1,{ts_ass(st)},{ts_ass(max(en, st + 0.15))},Sub,,0,0,0,,{{\\fad(40,0)\\t(0,90,\\fscx106\\fscy106)\\t(90,160,\\fscx100\\fscy100)}}{txt}\n")
                    ch_ = []
            acc_c += e0 - s0
    if cfg.get("end_card"):
        ass.append(f"Dialogue: 2,{ts_ass(total - 5)},{ts_ass(total)},Accent,,0,0,0,,{POP}{cfg['end_card']}\n")
    ass_path = os.path.join(work, "overlays.ass")
    open(ass_path, "w").write("".join(ass))

    # SRT captions on the new timeline (upload to YouTube as CC)
    fixes = cfg.get("caption_fixes", {})
    removes = [find_phrase(words, r["near"], r["phrase"]) for r in cfg.get("remove", [])]
    srt, n, acc = [], 1, 0.0
    for s0, e0, *_ in segs:
        line = []
        seg_words = [w for w in words if s0 - 0.06 <= w["s"] < e0 - 0.04
                     and not any(a - .01 <= w["s"] and w["e"] <= b + .01 for a, b in removes)]
        for k, w in enumerate(seg_words):
            line.append(w)
            if len(line) >= 7 or w["w"].strip().endswith((".", "?", "!")) or k == len(seg_words) - 1:
                txt = "".join(x["w"] for x in line).strip()
                for a, b in fixes.items():
                    txt = txt.replace(a, b)
                st, en = acc + line[0]["s"] - s0, acc + min(line[-1]["e"], e0) - s0
                srt.append(f"{n}\n{ts_srt(st)} --> {ts_srt(en)}\n{txt}\n"); n += 1; line = []
        acc += e0 - s0
    open(os.path.join(out_dir, "captions.srt"), "w").write("\n".join(srt))
    json.dump([{"src_start": round(g[0], 2), "src_end": round(g[1], 2), "zoom": g[2], "cold_open": len(g) > 3} for g in segs],
              open(os.path.join(out_dir, "cutlist.json"), "w"), indent=1)
    if plan_only:
        return

    # render segments
    raw = cfg["source"]
    W, H = (1280, 720) if preview else (1920, 1080)
    crf, preset = ("28", "veryfast") if preview else ("18", "medium")
    fx, fy = cfg.get("zoom_focus", [0.48, 0.30])
    color = cfg.get("color", "eq=contrast=1.06:saturation=1.10:brightness=0.01")
    seg_dir = os.path.join(work, "segs_preview" if preview else "segs"); shutil.rmtree(seg_dir, ignore_errors=True); os.makedirs(seg_dir)
    listf = os.path.join(seg_dir, "list.txt")
    with open(listf, "w") as L:
        for i, (s, e, z, *_) in enumerate(segs):
            d = e - s
            cw, ch = int(1920 / z) // 2 * 2, int(1080 / z) // 2 * 2
            cx = min(max(int(1920 * fx - cw / 2), 0), 1920 - cw)
            cy = min(max(int(1080 * fy - ch * fy), 0), 1080 - ch)
            vf = f"crop={cw}:{ch}:{cx}:{cy},scale={W}:{H}:flags=lanczos,{color},fps=30,format=yuv420p,setsar=1"
            af = f"afade=t=in:d=0.012,afade=t=out:st={max(d - 0.015, 0):.3f}:d=0.015"
            p = os.path.join(seg_dir, f"{i:04d}.mp4")
            run(["ffmpeg", "-v", "error", "-y", "-ss", f"{s:.3f}", "-i", raw, "-t", f"{d:.3f}",
                 "-vf", vf, "-af", af, "-map", "0:v:0", "-map", "0:a:0",
                 "-c:v", "libx264", "-preset", preset, "-crf", crf,
                 "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", p.replace(".mp4", ".mov")])
            L.write(f"file '{os.path.basename(p).replace('.mp4', '.mov')}'\n")
            if i % 25 == 0:
                print(f"  segment {i}/{len(segs)}", flush=True)
    joined = os.path.join(work, "joined_preview.mov" if preview else "joined.mov")
    run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", listf, "-c", "copy", joined])

    # overlays + loudness + final encode
    name = cfg["name"] + ("_PREVIEW_720p" if preview else "_1080p") + ("_SAMPLE" if sample else "")
    final = os.path.join(out_dir, name + ".mp4")
    ass_esc = ass_path.replace(":", r"\:")
    vf = f"ass='{ass_esc}'" if not preview else f"scale=1920:1080,ass='{ass_esc}',scale={W}:{H}"
    voice = "highpass=f=80,acompressor=threshold=-24dB:ratio=3:attack=10:release=120:makeup=2,loudnorm=I=-14:TP=-1.5:LRA=9"
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", joined]
    if cfg.get("sfx") and sfx_events:
        fx = make_sfx(work)
        cmd += ["-i", fx["whoosh"], "-i", fx["hit"]]
        ev_w = [t for t, k in sfx_events if k == "whoosh"]; ev_h = [t for t, k in sfx_events if k == "hit"]
        parts = [f"[0:a]{voice}[v]"]
        labels = ["[v]"]
        if ev_w:
            parts.append(f"[1:a]asplit={len(ev_w)}" + "".join(f"[w{i}]" for i in range(len(ev_w))))
            for i, t in enumerate(ev_w):
                d = int(max(t - 0.25, 0) * 1000); parts.append(f"[w{i}]adelay={d}|{d}[wd{i}]"); labels.append(f"[wd{i}]")
        if ev_h:
            parts.append(f"[2:a]asplit={len(ev_h)}" + "".join(f"[h{i}]" for i in range(len(ev_h))))
            for i, t in enumerate(ev_h):
                d = int(t * 1000); parts.append(f"[h{i}]adelay={d}|{d}[hd{i}]"); labels.append(f"[hd{i}]")
        parts.append("".join(labels) + f"amix=inputs={len(labels)}:normalize=0:duration=first,alimiter=limit=0.89[aout]")
        cmd += ["-filter_complex", ";".join(parts), "-map", "0:v", "-map", "[aout]", "-vf", vf]
    else:
        cmd += ["-vf", vf, "-af", voice]
    cmd += ["-c:v", "libx264", "-preset", preset, "-crf", crf, "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", final]
    run(cmd)
    print("wrote", final)

if __name__ == "__main__":
    main()
