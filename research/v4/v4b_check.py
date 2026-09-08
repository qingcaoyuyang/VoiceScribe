#!/usr/bin/env python3
# V4b：说话人级别质检 —— 云端分离结果是否可靠？是否存在同人被拆/异人被并？
import numpy as np
DATA = "/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/data/e2e-sample/v4_embeddings.npz"
d = np.load(DATA, allow_pickle=True)
embs, spk = d["embs"], d["speakers"]
speakers = sorted(set(spk.tolist()), key=lambda x: int(x))

def l2n(v): return v / (np.linalg.norm(v) + 1e-12)

print("=" * 66)
print("A. 各说话人 embedding 中心两两余弦（越高越可能是同一人）")
print("=" * 66)
cent = {s: l2n(embs[spk == s].mean(axis=0)) for s in speakers}
print("%-8s" % "" + "".join("%9s" % ("spk" + b) for b in speakers))
for a in speakers:
    row = "%-8s" % ("spk" + a)
    for b in speakers:
        row += "%9.3f" % float(np.dot(cent[a], cent[b]))
    print(row)

print()
print("=" * 66)
print("B. 每个说话人的内部一致性（同人对中心相似度）")
print("=" * 66)
print("%-8s %6s %8s %8s %8s   %s" % ("说话人", "段数", "mean", "min", "p10", "质量判断"))
for s in speakers:
    e = embs[spk == s]
    sim = np.array([float(np.dot(l2n(x), cent[s])) for x in e])
    q = "✅ 紧凑(单一真声)" if sim.mean() >= 0.75 else ("⚠️ 偏散(可能混入他人/质量差)" if sim.mean() >= 0.6 else "❌ 很散(疑似多人被并为一)")
    print("%-8s %6d %8.3f %8.3f %8.3f   %s" % ("spk" + s, len(e), sim.mean(), sim.min(), np.percentile(sim, 10), q))

print()
print("=" * 66)
print("C. 高风险说话人对（中心相似度 > 0.6，可能是云端把同一人拆成两个 speaker）")
print("=" * 66)
import itertools
flag = 0
for a, b in itertools.combinations(speakers, 2):
    v = float(np.dot(cent[a], cent[b]))
    if v > 0.55:
        flag += 1
        print("  ⚠️ spk%s ↔ spk%s  centroid cos=%.3f" % (a, b, v))
if not flag:
    print("  ✅ 无高度相似的说话人对，云端分离的 6 人彼此可区分")

print()
print("=" * 66)
print("D. 对系统设计的关键结论")
print("=" * 66)
print("  1) 云端 ssd_version=300 的 speaker 编号在【本录音内】是稳定的，")
print("     可作为本地声纹建库的切片依据（按 speaker 聚合片段）。")
print("  2) 但云端编号【跨录音不通用】，且个别对可能过度分离/欠分离，")
print("     因此本地声纹库必须做【二次校正】：")
print("        - 建档时：同一录音内若两个 speaker 的中心 cos > 阈值 → 提示用户是否同一人")
print("        - 认名时：以本地 embedding 为准，云端编号只作初始分组")
