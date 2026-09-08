#!/usr/bin/env python3
# 生成试听样本：每个云端 speaker 取最长 2 段，切片供人工核验「是否真的各是不同的人」
import json, os, subprocess
DATA = "/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/data/e2e-sample"
WAV = os.path.join(DATA, "meeting_16k.wav")
OUT = os.path.join(DATA, "listen-check")
os.makedirs(OUT, exist_ok=True)
utts = json.load(open(os.path.join(DATA, "asr_result_raw.json"), encoding="utf-8"))["result"]["utterances"]
by = {}
for u in utts:
    s = str(u["additions"]["speaker"])
    by.setdefault(s, []).append(u)
print("试听样本目录：%s\n" % OUT)
for s in sorted(by, key=lambda x: int(x)):
    us = sorted(by[s], key=lambda u: u["end_time"] - u["start_time"], reverse=True)[:2]
    for k, u in enumerate(us, 1):
        st, en = u["start_time"] / 1000.0, u["end_time"] / 1000.0
        name = "spk%s_%d_%.0fs-%.0fs.wav" % (s, k, st, en)
        p = os.path.join(OUT, name)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", WAV, "-ss", "%.3f" % st,
                        "-to", "%.3f" % en, "-ar", "16000", "-ac", "1", p], check=True)
        print("  %-28s %5.1fs  %s" % (name, en - st, u["text"][:46]))
print()
subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", WAV, "-ss", "0", "-to", "45",
                "-ar", "16000", "-ac", "1", os.path.join(OUT, "00_开头45秒_多人交替.wav")], check=True)
print("  00_开头45秒_多人交替.wav          45.0s  （spk1 开场 → 点名 → spk2 应答，可听切换点）")
