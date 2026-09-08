#!/usr/bin/env python3
# V4c：实战配置分析 —— 以「每人一条/多条档案」为库时的认名性能与最终阈值
import numpy as np, itertools
d = np.load("/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/data/e2e-sample/v4_embeddings.npz", allow_pickle=True)
embs, spk = d["embs"], d["speakers"]
speakers = sorted(set(spk.tolist()), key=lambda x: int(x))
def l2n(v): return v / (np.linalg.norm(v) + 1e-12)

print("=" * 68)
print("场景 1：每人 1 条【时长加权中心】档案（最省空间，最常见的声纹库设计）")
print("=" * 68)
durs = d["ends"] - d["starts"]
cent = {s: l2n(np.average(embs[spk == s], axis=0, weights=durs[spk == s])) for s in speakers}
C = np.stack([cent[s] for s in speakers])
S = embs @ C.T
pred = np.array([speakers[i] for i in S.argmax(1)])
best = S.max(1)
ok = pred == spk
print("整体 Top-1 准确率 = %.2f%% (%d/%d)" % (ok.mean()*100, ok.sum(), len(ok)))
print("认对时相似度 mean=%.3f p10=%.3f | 认错时 mean=%.3f p90=%.3f"
      % (best[ok].mean(), np.percentile(best[ok],10), best[~ok].mean() if (~ok).any() else 0,
         np.percentile(best[~ok],90) if (~ok).any() else 0))
print()
print("%8s %10s %10s %10s   %s" % ("阈值","自动认名","其中误认","待确认/新人","判断"))
for t in (0.60,0.65,0.68,0.70,0.72,0.75,0.78,0.80,0.82,0.85):
    m = best >= t
    fa = int((m & ~ok).sum()); good = int((m & ok).sum())
    print("%8.2f %9d段 %9d段 %9d段   FAR=%.1f%%" % (t, m.sum(), fa, (~m).sum(), fa/max(m.sum(),1)*100))

print()
print("=" * 68)
print("场景 2：每人【多条样本】取最大相似度（架构 D5 的设计，越用越准）")
print("=" * 68)
# 留一法：每人拿掉被测片段，用其余片段作为档案
n = len(spk)
scores_max = np.zeros(n); ok2 = np.zeros(n, bool)
for i in range(n):
    s = spk[i]
    for j, cand in enumerate(speakers):
        idx = np.where((spk == cand) & (np.arange(n) != i))[0]
        if len(idx) == 0: continue
        sc = float((embs[idx] @ embs[i]).max())
        if j == 0 or sc > scores_max[i]:
            pass
    # 逐人计算
    best_c, best_s = None, -2.0
    for cand in speakers:
        idx = np.where((spk == cand) & (np.arange(n) != i))[0]
        if len(idx) == 0: continue
        sc = float((embs[idx] @ embs[i]).max())
        if sc > best_s: best_s, best_c = sc, cand
    scores_max[i] = best_s; ok2[i] = (best_c == s)
print("留一法 Top-1 准确率 = %.2f%% (%d/%d)" % (ok2.mean()*100, ok2.sum(), n))
print("认对 mean=%.3f p10=%.3f | 认错 mean=%.3f" % (scores_max[ok2].mean(), np.percentile(scores_max[ok2],10), scores_max[~ok2].mean() if (~ok2).any() else 0))
print()
print("%8s %10s %10s   %s" % ("阈值","自动认名","其中误认","FAR"))
for t in (0.70,0.75,0.78,0.80,0.82,0.85,0.88,0.90):
    m = scores_max >= t
    fa = int((m & ~ok2).sum())
    print("%8.2f %9d段 %9d段   %.1f%%" % (t, m.sum(), fa, fa/max(m.sum(),1)*100))

print()
print("=" * 68)
print("场景 3：短片段(<1.5s，本次被剔除的 112 段)怎么办")
print("=" * 68)
print("  → 云端 utterance 已给出 speaker 编号，显示/播放时直接用云端分组即可；")
print("    短片段【不参与建库】(信息量不足)，但【可以参与认名投票】：")
print("    同一 speaker 的长片段认名结果，直接覆盖该 speaker 的全部片段。")
print("  → 这正是「录音内分组(云端) + 跨录音认名(本地)」两层架构的价值。")
