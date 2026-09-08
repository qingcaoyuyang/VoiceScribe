
import time, itertools, numpy as np, sherpa_onnx, wave

MODEL = "/tmp/vstest/models/sv/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"

def read_wav(p):
    w = wave.open(p)
    assert w.getframerate() == 16000, w.getframerate()
    assert w.getnchannels() == 1, w.getnchannels()
    data = w.readframes(w.getnframes()); w.close()
    return np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0

cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=MODEL)
t0 = time.time()
ex = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
print("sherpa-onnx %s / onnxruntime %s" % (sherpa_onnx.version, sherpa_onnx.onnxruntime_version))
print("model load: %.2fs, dim = %d" % (time.time() - t0, ex.dim))

samples = {
    "spk1_a": "/tmp/vstest/models/speaker1_a_cn_16k.wav",
    "spk1_b": "/tmp/vstest/models/speaker1_b_cn_16k.wav",
    "spk2_a": "/tmp/vstest/models/speaker2_a_cn_16k.wav",
}
embs = {}
for name, path in samples.items():
    audio = read_wav(path)
    t1 = time.time()
    s = ex.create_stream(); s.accept_waveform(16000, audio); s.input_finished()
    e = np.array(ex.compute(s), dtype=np.float32)
    embs[name] = e
    print("%s: %.2fs audio -> extract %.3fs (RTF=%.4f), dim=%d"
          % (name, len(audio)/16000.0, time.time()-t1,
             (time.time()-t1)/(len(audio)/16000.0), len(e)))

def cos(a, b):
    return float(np.dot(a/np.linalg.norm(a), b/np.linalg.norm(b)))

print("\n=== 官方样本余弦相似度 ===")
for a, b in itertools.combinations(embs, 2):
    tag = "同人(应高)" if a[:4] == b[:4] else "不同人(应低)"
    print("  %-7s vs %-7s cos=%.4f  %s" % (a, b, cos(embs[a], embs[b]), tag))

print("\n=== SpeakerEmbeddingManager: 建档 / 认名 / 打分 ===")
mgr = sherpa_onnx.SpeakerEmbeddingManager(ex.dim)
for n in embs:
    print("  add(%s) -> %s" % (n, mgr.add(n, embs[n].tolist())))
print("  num_speakers=%d  all=%s" % (mgr.num_speakers, mgr.all_speakers))

q = read_wav(samples["spk1_b"])
s = ex.create_stream(); s.accept_waveform(16000, q); s.input_finished()
qv = ex.compute(s)
r1 = mgr.search(qv)
print("  search(spk1_b) -> name=%s score=%.4f" % (r1.name, r1.score))
r3 = mgr.search(qv, 3)
print("  search top3 -> %s" % [(r.name, round(r.score,4)) for r in r3])
print("  verify(spk1_a, spk1_b) ->", mgr.verify("spk1_a","spk1_b"))
print("  verify(spk1_a, spk2_a) ->", mgr.verify("spk1_a","spk2_a"))
print("  score(spk1_a, spk1_b) = %.4f" % mgr.score("spk1_a","spk1_b"))
print("  score(spk1_a, spk2_a) = %.4f" % mgr.score("spk1_a","spk2_a"))
print("  remove ->", mgr.remove("spk2_a"), " num=%d" % mgr.num_speakers)
