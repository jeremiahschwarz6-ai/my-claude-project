#!/usr/bin/env python3
"""Cut vertical Shorts/Reels from a long-form recording.

Usage:  python3 tools/make_shorts.py SHORTS.json [--only N]

Each short: start/end phrases (word-accurate), optional phrases to remove, a hook line.
Output per short: 1080x1920 MP4 with dead air removed, word-by-word captions,
the hook as on-screen text for the first ~2.5s, audio leveled to -14 LUFS.
"""
import json, os, sys, shutil
sys.path.insert(0, os.path.dirname(__file__))
from edit_longform import load_words, find_phrase, speech_intervals, run, ts_ass

HEAD = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,Inter Display Black,92,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,1,0,0,0,100,100,0,0,1,7,3,2,70,70,560,1
Style: Hook,Inter Display Black,74,&H00FFFFFF,&H000000FF,&H002E10C8,&HFF2E10C8,1,0,0,0,100,100,0,0,3,20,0,8,70,70,250,1
"""

def main():
    cfg = json.load(open(sys.argv[1]))
    only = int(sys.argv[sys.argv.index("--only") + 1]) if "--only" in sys.argv else None
    words = load_words(cfg["transcript"])
    speech, _ = speech_intervals(cfg["audio_wav"], cfg)
    gap, pad = cfg.get("gap_s", 0.22), cfg.get("pad_s", 0.08)
    fx = cfg.get("focus_x", 0.48)
    os.makedirs(cfg["out_dir"], exist_ok=True)
    for idx, sh in enumerate(cfg["shorts"], 1):
        if only and idx != only:
            continue
        a = find_phrase(words, sh["start"]["near"], sh["start"]["phrase"])[0]
        b = find_phrase(words, sh["end"]["near"], sh["end"]["phrase"])[1]
        removes = [find_phrase(words, r["near"], r["phrase"]) for r in sh.get("remove", [])]
        # speech regions inside [a, b], tighter gaps than long-form
        segs = []
        for s, e in speech:
            s, e = max(a - 0.04, s - pad), min(b + 0.12, e + pad)
            if e <= s:
                continue
            if segs and s - segs[-1][1] <= gap:
                segs[-1][1] = max(segs[-1][1], e)
            else:
                segs.append([s, e])
        for ra, rb in removes:
            nxt = []
            for s, e in segs:
                if e <= ra or s >= rb: nxt.append([s, e])
                else:
                    if s < ra - 0.05: nxt.append([s, ra])
                    if e > rb + 0.05: nxt.append([rb, e])
            segs = nxt
        segs = [x for x in segs if x[1] - x[0] >= 0.2]

        # captions: 1–3 word chunks on the new timeline; numbers in red
        ev, acc = [HEAD, "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"], 0.0
        for s0, e0 in segs:
            sw = [w for w in words if s0 - 0.06 <= w["s"] < e0 - 0.04
                  and not any(ra - .01 <= w["s"] and w["e"] <= rb + .01 for ra, rb in removes)]
            chunk = []
            for k, w in enumerate(sw):
                chunk.append(w)
                tok = w["w"].strip()
                if len(chunk) == 3 or tok.endswith((".", ",", "?", "!")) or k == len(sw) - 1:
                    st = acc + max(chunk[0]["s"], s0) - s0
                    en = acc + min(sw[k + 1]["s"] if k + 1 < len(sw) else e0, e0) - s0
                    txt = "".join(x["w"] for x in chunk).strip().upper().rstrip(".,")
                    for f, t in cfg.get("caption_fixes", {}).items():
                        txt = txt.replace(f.upper(), t.upper())
                    txt = " ".join("{\\c&H2E10C8&}" + t + "{\\c&HFFFFFF&}" if any(ch.isdigit() for ch in t) else t for t in txt.split())
                    ev.append(f"Dialogue: 1,{ts_ass(st)},{ts_ass(max(en, st + 0.15))},Cap,,0,0,0,,{{\\fad(40,0)\\t(0,90,\\fscx108\\fscy108)\\t(90,160,\\fscx100\\fscy100)}}{txt}\n")
                    chunk = []
            acc += e0 - s0
        ev.append(f"Dialogue: 2,{ts_ass(0)},{ts_ass(min(2.8, acc))},Hook,,0,0,0,,{{\\fad(0,200)}}{sh['hook']}\n")
        work = os.path.join(cfg["work_dir"], f"short{idx}"); shutil.rmtree(work, ignore_errors=True); os.makedirs(work)
        ass = os.path.join(work, "caps.ass"); open(ass, "w").write("".join(ev))

        cw = 608; cx = min(max(int(1920 * fx - cw / 2), 0), 1920 - cw)
        vf = f"crop={cw}:1080:{cx}:0,scale=1080:1920:flags=lanczos,eq=contrast=1.06:saturation=1.10:brightness=0.01,fps=30,format=yuv420p,setsar=1"
        lst = os.path.join(work, "list.txt")
        with open(lst, "w") as L:
            for i, (s, e) in enumerate(segs):
                p = os.path.join(work, f"{i:03d}.mov"); d = e - s
                run(["ffmpeg", "-v", "error", "-y", "-ss", f"{s:.3f}", "-i", cfg["source"], "-t", f"{d:.3f}", "-vf", vf,
                     "-af", f"afade=t=in:d=0.01,afade=t=out:st={max(d - 0.012, 0):.3f}:d=0.012",
                     "-map", "0:v:0", "-map", "0:a:0", "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                     "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", p])
                L.write(f"file '{os.path.basename(p)}'\n")
        joined = os.path.join(work, "joined.mov")
        run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", joined])
        out = os.path.join(cfg["out_dir"], f"short{idx}_{sh['slug']}.mp4")
        run(["ffmpeg", "-v", "error", "-y", "-i", joined, "-vf", f"ass='{ass}'",
             "-af", "highpass=f=80,acompressor=threshold=-24dB:ratio=3:attack=10:release=120:makeup=2,loudnorm=I=-14:TP=-1.5:LRA=9",
             "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-movflags", "+faststart", out])
        print(f"short {idx}: {acc:.1f}s -> {out}", flush=True)

if __name__ == "__main__":
    main()
