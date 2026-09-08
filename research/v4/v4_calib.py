#!/usr/bin/env python3
# V4：本地声纹可行性验证 + 阈值校准
# 素材：云端已标注 6 个 speaker 的真实会议样本（28.1min）
# 方法：纯本地 CAM++(ONNX) 逐句提取 192 维 embedding -> 统计同人/不同人余弦分布 -> 校准阈值
# 成本：0 元（不调用任何云端接口）
import json, os, time, wave
import numpy as np
import sherpa_onnx

DATA = "/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/data/e2e-sample"
WAV = os.path.join(DATA, "meeting_16k.wav")
ASR = os.path.join(DATA, "asr_result_raw.json")
MODEL = "/tmp/vstest/models/sv/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
OUT = os.path.join(DATA, "v4_embeddings.npz")
SR = 16000
MIN_SEG_MS = 1500      # 架构约定：剔除 <1.5s 短片段


def log(m):
    print(m, flush=True)


def l2n(v):
    return v / (np.linalg.norm(v) + 1e-12)


def load_wav(path):
    w = wave.open(path)
    assert w.getframerate() == SR, w.getframerate()
    assert w.getnchannels() == 1, w.getnchannels()
    d = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    w.close()
    return d


def main():
    log("sherpa-onnx %s / onnxruntime %s" % (sherpa_onnx.version, sherpa_onnx.onnxruntime_version))
    t0 = time.time()
    ex = sherpa_onnx.SpeakerEmbeddingExtractor(sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=MODEL))
    log("[1] 模型加载 %.2fs，embedding 维度 = %d" % (time.time() - t0, ex.dim))

    audio = load_wav(WAV)
    log("[2] 音频载入 %.1fs (%.1fMB float32)" % (len(audio) / SR, audio.nbytes / 1048576))

    utts = json.load(open(ASR, encoding="utf-8"))["result"]["utterances"]
    segs = []
    dropped = 0
    for u in utts:
        st, en = u["start_time"], u["end_time"]
        spk = str(u["additions"]["speaker"])
        if en - st < MIN_SEG_MS:
            dropped += 1
            continue
        segs.append((spk, st, en))
    log("[3] 云端标注 %d 句，采用 %d 段（剔除 <%dms 的 %d 段）" % (len(utts), len(segs), MIN_SEG_MS, dropped))

    embs = np.zeros((len(segs), ex.dim), dtype=np.float32)
    t1 = time.time()
    for i, (spk, st, en) in enumerate(segs):
        s0, s1 = int(st / 1000 * SR), int(en / 1000 * SR)
        s1 = min(s1, len(audio))
        stream = ex.create_stream()
        stream.accept_waveform(SR, audio[s0:s1])
        stream.input_finished()
        embs[i] = np.asarray(ex.compute(stream), dtype=np.float32)
    el = time.time() - t1
    total_audio = sum(e - s for _, s, e in segs) / 1000.0
    log("[4] 提取 %d 段 embedding 用时 %.1fs → RTF=%.4f（即 28min 音频约 %.0fs，2 小时录音约 %.0fs）"
        % (len(segs), el, el / total_audio, el, el / total_audio * 7200))
    embs_n = np.stack([l2n(e) for e in embs])
    log("    已归一化，范数校验 min=%.4f max=%.4f" % (np.linalg.norm(embs_n, axis=1).min(),
                                                      np.linalg.norm(embs_n, axis=1).max()))

    spk_arr = np.array([s for s, _, _ in segs])
    speakers = sorted(set(spk_arr), key=lambda x: int(x))
    log("[5] 说话人：%s" % ", ".join("spk%s(%d段)" % (s, int((spk_arr == s).sum())) for s in speakers))

    # ===== 两两余弦：正样本=同 speaker，负样本=不同 speaker =====
    sim = embs_n @ embs_n.T
    iu = np.triu_indices(len(segs), k=1)
    pair_sim = sim[iu]
    same = spk_arr[iu[0]] == spk_arr[iu[1]]
    pos, neg = pair_sim[same], pair_sim[~same]
    log("")
    log("=" * 62)
    log("相似度分布（共 %d 对：正样本 %d 对 / 负样本 %d 对）" % (len(pair_sim), len(pos), len(neg)))
    log("=" * 62)
    qs = [1, 5, 25, 50, 75, 95, 99]
    log("%-14s %7s %7s   %s" % ("", "mean", "std", "percentiles " + " ".join("p%d" % q for q in qs)))
    for name, arr in (("同人(正)", pos), ("不同人(负)", neg)):
        p = np.percentile(arr, qs)
        log("%-12s %7.4f %7.4f   %s" % (name, arr.mean(), arr.std(), " ".join("%6.3f" % v for v in p)))
    log("→ 正负样本均值差 = %.4f（分离度极大）" % (pos.mean() - neg.mean()))

    # ===== EER + 阈值扫描 =====
    ths = np.unique(np.round(np.arange(-0.2, 0.95, 0.005), 3))
    far = np.array([(neg >= t).mean() for t in ths])   # 误认率：不同人被判为同人
    frr = np.array([(pos < t).mean() for t in ths])    # 漏认率：同人被判为不同人
    eer_i = int(np.argmin(np.abs(far - frr)))
    log("")
    log("=" * 62)
    log("阈值扫描（FAR=把别人认成他 / FRR=没认出本人）")
    log("=" * 62)
    log("EER 等错误率点：阈值 %.3f，FAR=%.2f%%，FRR=%.2f%%" % (ths[eer_i], far[eer_i] * 100, frr[eer_i] * 100))
    log("")
    log("%8s %9s %9s   %s" % ("阈值", "FAR", "FRR", "含义"))
    for t in (0.20, 0.25, 0.30, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60, 0.65):
        f = (neg >= t).mean() * 100
        r = (pos < t).mean() * 100
        note = ""
        if abs(t - ths[eer_i]) < 0.026:
            note = "← EER 附近"
        if f <= 1.0 and note == "":
            note = "← FAR≤1%（可作 T_high）"
        log("%8.2f %8.2f%% %8.2f%%   %s" % (t, f, r, note))

    t_high = float(ths[np.argmax(far <= 0.01)]) if (far <= 0.01).any() else float(ths[eer_i])
    cand = ths[far <= 0.05]
    t_low = float(cand[0]) if len(cand) else float(ths[eer_i])
    log("")
    log("★ 建议 T_high = %.3f（FAR≤1%%，自动认名的安全线）" % t_high)
    log("★ 建议 T_low  = %.3f（FAR≤5%%，低于此判为新人）" % t_low)

    # ===== 实战模拟：前 60% 建库，后 40% 认人（时序留出）=====
    log("")
    log("=" * 62)
    log("实战模拟：每人用【前半程】片段建声纹库，再识别【后半程】片段")
    log("=" * 62)
    enroll_idx, test_idx = [], []
    for s in speakers:
        idx = np.where(spk_arr == s)[0]
        k = max(1, int(len(idx) * 0.6))
        enroll_idx.extend(idx[:k].tolist())
        test_idx.extend(idx[k:].tolist())
    enroll_idx, test_idx = np.array(enroll_idx), np.array(test_idx)
    centroids = {s: l2n(embs_n[enroll_idx][spk_arr[enroll_idx] == s].mean(axis=0)) for s in speakers}
    C = np.stack([centroids[s] for s in speakers])
    sc = embs_n[test_idx] @ C.T
    pred = np.array([speakers[i] for i in sc.argmax(1)])
    truth = spk_arr[test_idx]
    best = sc.max(1)
    ok = pred == truth
    log("建库 %d 段 / 测试 %d 段" % (len(enroll_idx), len(test_idx)))
    log("Top-1 认名准确率 = %.2f%%（%d/%d）" % (ok.mean() * 100, ok.sum(), len(ok)))
    for t in (t_low, t_high):
        acc = (ok & (best >= t)).sum()
        rej = (best < t).sum()
        fa = (~ok & (best >= t)).sum()
        log("  阈值 %.3f：正确认名 %d 段，判为新人/待确认 %d 段，其中误认 %d 段" % (t, acc, rej, fa))
    log("  测试集相似度：认对时 mean=%.3f，认错时 mean=%.3f"
        % (best[ok].mean() if ok.any() else float("nan"),
           best[~ok].mean() if (~ok).any() else float("nan")))
    if (~ok).any():
        log("  认错明细（真实→判为，相似度）：")
        for i in np.where(~ok)[0][:12]:
            log("    spk%s → spk%s  %.3f  (第二名 %.3f)"
                % (truth[i], pred[i], sc[i].max(), np.sort(sc[i])[-2]))

    # ===== Top-3 候选 + softmax 百分比（对应你的需求：置信度不高时列候选）=====
    log("")
    log("=" * 62)
    log("Top-3 候选与 softmax 百分比演示（取 6 段：3 段高分 / 3 段低分）")
    log("=" * 62)
    order = np.argsort(best)
    picks = list(order[:3]) + list(order[-3:])
    for i in picks:
        row = sc[i]
        top = np.argsort(row)[::-1][:3]
        T = 0.1
        e = np.exp((row[top] - row[top].max()) / T)
        pct = e / e.sum() * 100
        flag = "✅认对" if speakers[top[0]] == truth[i] else "❌认错"
        log("  真实 spk%s %s → 候选：%s" % (truth[i], flag,
            " / ".join("spk%s %.0f%%" % (speakers[j], pct[k]) for k, j in enumerate(top))))

    np.savez_compressed(OUT, embs=embs_n, speakers=spk_arr,
                        starts=np.array([s for _, s, _ in segs]),
                        ends=np.array([e for _, _, e in segs]),
                        t_high=t_high, t_low=t_low)
    log("")
    log("[6] embedding 已保存：%s (%.0fKB)，后续可离线复用免重算" % (OUT, os.path.getsize(OUT) / 1024))
    log("    总耗时 %.1fs" % (time.time() - t0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
