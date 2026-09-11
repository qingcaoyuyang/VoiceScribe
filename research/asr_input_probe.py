"""一次性实验：录音文件识别 2.0 能不能直接吃「用户的原始音频」（非 16k/mono）？

动机（《05》S0 音频层瘦身）：
  当前管线不区分输入，一律先归一化成 16k/mono/s16 WAV 再上传。
  75.7 分钟的录音 → audio_16k.wav 138.7MB，工程目录膨胀到源文件的 ~4.8 倍。
  若云端本来就能吃任意采样率/声道的 mp3，这份派生文件就完全没有必要
  （工程目录 = 源文件 + 逐字稿 ≈ 1.05 倍）。

做法：
  原始 mp3 直传 TOS → 用与管线完全相同的参数（ssd_version=300、热词、itn/punc）
  提交一次 → 原始返回写到 research/out/asr_<label>.json，
  再与管线产出的 asr_raw.json 做说话人一致性比对（--compare）。

口径：
  * 只写 research/out/；TOS 只占 transit/probe/ 前缀，跑完即删；不碰 DB、不改工程。
  * 会真实付费（75 分钟 ≈ 1.0 元）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import uuid
from pathlib import Path
from typing import Any

OUT_DIR = Path("research/out")


def _utts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """从云端原始返回里取出逐句列表（含 speaker / 起止 ms）。"""

    result = (payload or {}).get("result") or {}
    out: list[dict[str, Any]] = []
    for u in result.get("utterances") or []:
        out.append(
            {
                "start_ms": int(u.get("start_time") or 0),
                "end_ms": int(u.get("end_time") or 0),
                "text": str(u.get("text") or ""),
                "speaker": int(u.get("speaker") or 0),
            }
        )
    return out


def _summary(payload: dict[str, Any], label: str) -> None:
    us = _utts(payload)
    per: dict[int, list[int]] = {}
    for u in us:
        per.setdefault(u["speaker"], []).append(u["end_ms"] - u["start_ms"])
    print(f"[{label}] 句数={len(us)} 说话人数={len(per)}")
    for spk in sorted(per):
        d = per[spk]
        print(f"  说话人 {spk:>3}：{len(d):>4} 句 / {sum(d) / 1000:>8.1f}s")


def _compare(base: dict[str, Any], probe: dict[str, Any]) -> None:
    """按时间重叠把 probe 的说话人号映射到 base 的说话人号，报一致率。

    两边的分句边界未必一致（服务端可能按输入格式微调），所以用「时长重叠」对齐，
    不用句号对齐。映射用贪心：按重叠时长从大到小依次认领。
    """

    a, b = _utts(base), _utts(probe)
    ov: dict[tuple[int, int], int] = {}
    for x in a:
        for y in b:
            d = min(x["end_ms"], y["end_ms"]) - max(x["start_ms"], y["start_ms"])
            if d > 0:
                k = (y["speaker"], x["speaker"])
                ov[k] = ov.get(k, 0) + d
    pairs = sorted(ov.items(), key=lambda kv: -kv[1])
    used_a: set[int] = set()
    used_b: set[int] = set()
    mapping: dict[int, int] = {}
    for (bs, as_), _d in pairs:
        if bs in used_b or as_ in used_a:
            continue
        mapping[bs] = as_
        used_b.add(bs)
        used_a.add(as_)

    total = sum(ov.values())
    agree = sum(d for (bs, as_), d in ov.items() if mapping.get(bs) == as_)
    print("")
    print("重叠时长矩阵（行=base 说话人，列=probe 说话人，单位秒）")
    rows = sorted({x["speaker"] for x in a})
    cols = sorted({y["speaker"] for y in b})
    print("       " + "".join(f"{c:>10}" for c in cols))
    for r in rows:
        print(f"{r:>5}  " + "".join(f"{ov.get((c, r), 0) / 1000:>10.1f}" for c in cols))
    print("")
    print(f"映射 probe→base：{ {k: mapping[k] for k in sorted(mapping)} }")
    print(f"时长加权一致率：{agree / max(1, total) * 100:.1f}%（总重叠 {total / 1000:.0f}s）")


async def _submit(args: argparse.Namespace) -> None:
    from src.cloud.asr_client import AsrClient
    from src.cloud.tos_client import TosClient
    from src.config import load_settings
    from src.util.ffmpeg import probe
    from src.voice.hotwords import build_hotwords

    src = Path(args.audio)
    info = await probe(src)
    ext = src.suffix.lower().lstrip(".")
    rate = args.rate or info.sample_rate
    channel = args.channel or info.channels
    print(
        f"输入 {src.name}: {info.sample_rate}Hz/{info.channels}ch codec={info.codec} "
        f"{info.duration_ms / 1000 / 60:.1f}min size={info.size_bytes / 1048576:.1f}MB"
    )
    print(f"上传口径 format={ext} rate={rate} channel={channel}")

    s = load_settings(strict=True)
    tos = TosClient(s)
    key = f"transit/probe/{args.label}-{int(time.time())}.{ext}"
    t0 = time.monotonic()
    size = await tos.upload(src, key)
    print(f"TOS 上传完成 {size / 1048576:.1f}MB 耗时 {time.monotonic() - t0:.0f}s")
    url = await tos.presign_async(key)

    terms = args.terms.split(",") if args.terms else []
    names = args.names.split(",") if args.names else []
    hotwords, _trunc = build_hotwords(terms, names)

    asr = AsrClient(s)
    tid = str(uuid.uuid4())
    body = asr.build_body(url, hotwords)
    if args.minimal:
        # 只给 format，其余全部交给服务端从容器头推断（A 方案）
        body["audio"] = {"url": url, "format": ext}
    else:
        body["audio"].update(
            {"format": ext, "codec": "raw", "rate": rate, "channel": channel, "bits": 16}
        )
    if ext == "ogg" and not args.minimal:
        body["audio"]["codec"] = "opus"
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    masked = {**body, "audio": {**body["audio"], "url": "<masked>"}}
    (OUT_DIR / f"req_{args.label}.json").write_text(
        json.dumps(masked, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    try:
        await asr.submit(url, tid, hotwords)
        print(f"ASR 已受理 task_id={tid}，开始轮询…", flush=True)
        t1 = time.monotonic()

        def _tick(elapsed: float, n: int, eta: float) -> None:
            print(f"  轮询 {n:>3} 次 已等 {elapsed:>5.0f}s 预计剩 {eta:>5.0f}s", flush=True)

        res = await asr.poll(tid, est_total_sec=info.duration_ms / 1000.0, on_tick=_tick)
        print(f"ASR 完成 耗时 {time.monotonic() - t1:.0f}s")
        payload = res.payload or {}
        out = OUT_DIR / f"asr_{args.label}.json"
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"原始返回已写 {out}")
        _summary(payload, args.label)
    finally:
        gone = await tos.delete(key)
        print(f"TOS 中转已清理={gone}")
        await asr.aclose()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("audio", nargs="?", help="要直传的原始音频")
    ap.add_argument("--label", default="probe")
    ap.add_argument("--rate", type=int, default=0, help="0=按源文件实际采样率")
    ap.add_argument("--channel", type=int, default=0, help="0=按源文件实际声道数")
    ap.add_argument("--terms", default="", help="逗号分隔的项目术语（热词）")
    ap.add_argument("--names", default="", help="逗号分隔的人名（热词）")
    ap.add_argument("--compare", default="", help="与这份 asr_raw.json 比对说话人一致性")
    ap.add_argument("--minimal", action="store_true", help="只下发 format，其余交给服务端推断")
    args = ap.parse_args()
    if args.audio:
        asyncio.run(_submit(args))
        return
    if args.compare:
        base = json.loads(Path(args.compare).read_text(encoding="utf-8"))
        probe = json.loads((OUT_DIR / f"asr_{args.label}.json").read_text(encoding="utf-8"))
        _summary(base, "base")
        _summary(probe, args.label)
        _compare(base, probe)
        return
    ap.error("需要 audio 或 --compare")


if __name__ == "__main__":
    main()
