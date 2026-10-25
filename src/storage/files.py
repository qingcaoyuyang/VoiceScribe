"""工程目录布局与路径解析（T-006，F11：一段音频 = 一个工程目录）。

projects/<id>/
├── source.<ext>        原始上传文件：既是播放源，也是云端上传源（时间轴基准）
├── audio_play.mp3      仅在源容器不可直用（flac/ogg/视频…）时才派生的紧凑音频
├── asr_raw.json        云端原始返回归档 → 零付费重跑的依据（P-2 原则）
├── transcript.json     规范化逐字稿（Parse 产物）
├── meta.json           工程元数据快照（.vsproj 导出用）
└── stage_<n>.json      断点续跑凭证，每阶段完成即写

S0 音频层瘦身：工程目录里**没有逐句音频切片**。
片段试听一律走 /segment 即时切片（ffmpeg 管道，不落盘），
标注靠 start_ms/end_ms 时间轴定位 —— 磁盘占用 ≈ 源文件本身（此前是源的 2~5 倍）。
"""

from __future__ import annotations

import contextlib
import json
import shutil
from pathlib import Path
from typing import Any

from src.constants import PLAY_EXTS, SCHEMA_VERSION, STAGE_LABELS
from src.util.ids import now_sec

_PID_OK = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


class UnsafeProjectId(ValueError):
    """工程 id 不能当目录名用（含 .. / 分隔符 / 控制字符等）。

    刻意继承 ValueError 而非业务异常：files.py 是纯路径层，不该反向依赖 pipeline.errors。
    app 层为它注册了 handler，统一转成 404 信封（见 api/app.py）。
    """


def is_safe_pid(pid: str) -> bool:
    """工程 id 是否可以直接当目录名用（T-218 纵深防御）。

    正常 id 是 new_id() 给的 uuid4 hex，全部合法；这里是第二道闸 —— 万一将来某条
    路由把 URL 里的 pid 直接塞进 ProjectFiles，".."、"/"、"a/b" 也不会有机会
    跑到 root/<pid> 之外去。白名单而不是黑名单：只认字母数字与 _-。
    """

    s = str(pid or "")
    return 0 < len(s) <= 64 and all(ch in _PID_OK for ch in s)


class ProjectFiles:
    """一个工程的全部路径解析。只做路径与读写，不碰 DB（H10）。"""

    def __init__(self, root: Path, project_id: str) -> None:
        self.root = Path(root)
        if not is_safe_pid(project_id):
            raise UnsafeProjectId(
                f"非法的工程 id：{project_id!r}（只允许字母数字与 _-，最长 64）"
            )
        self.project_id = project_id
        self.dir = self.root / project_id

    # ---------- 生命周期 ----------
    def ensure(self) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        return self.dir

    def exists(self) -> bool:
        return self.dir.is_dir()

    def destroy(self) -> None:
        """物理删除工程目录（DELETE /api/projects/{id} 的 hard 模式）。"""

        if self.dir.exists():
            shutil.rmtree(self.dir, ignore_errors=True)

    # ---------- 固定文件 ----------
    def play_derived(self, ext: str = "mp3") -> Path:
        """派生播放/上传音频（只在源容器不可直用时才存在）。"""

        return self.dir / f"audio_play.{sanitize_ext(ext)}"

    def source_file(self) -> Path | None:
        cands = sorted(self.dir.glob("source.*"))
        return cands[0] if cands else None

    def play_audio(self) -> Path | None:
        """播放与云端上传共用的那一个音频文件 —— 全程唯一的「时间轴基准」。

        判定规则必须与 stage_ingest 完全一致，否则播放位置会与云端时间轴错位：
          源容器 ∈ PLAY_EXTS → 原件直用；否则用派生的 audio_play.*；再不行兜底源文件。
        """

        src = self.source_file()
        if src is not None and src.suffix.lstrip(".").lower() in PLAY_EXTS:
            return src
        derived = sorted(self.dir.glob("audio_play.*"))
        if derived:
            return derived[0]
        return src

    @property
    def asr_raw(self) -> Path:
        return self.dir / "asr_raw.json"

    @property
    def transcript(self) -> Path:
        return self.dir / "transcript.json"

    @property
    def meta(self) -> Path:
        return self.dir / "meta.json"

    @property
    def peaks(self) -> Path:
        return self.dir / "peaks.json"

    def notes_md(self, version: int) -> Path:
        """纪要 Markdown 资产：notes_v<N>.md。

        S9：纪要从「只存在 DB 的一行 markdown 字段」升级成**落在工程目录里的文件**，
        用户随时能打开、能拷走，工程包的完整性也不依赖 DB。版本号与 notes.version 一致。
        目录不存在时调用方先 ensure()（与其它 stage_*/transcript.json 同规矩）。
        """

        return self.dir / f"notes_v{int(version)}.md"

    def notes_brief_md(self, version: int) -> Path:
        """简洁纪要 Markdown 资产：notes_v<N>_brief.md（T-202）。

        与 notes_md(version) 同一版本号的第二份产物，两份都在工程目录里，
        用户双击就能打开、拷走，不必经过网页导出。
        """

        return self.dir / f"notes_v{int(version)}_brief.md"

    def notes_map_cache(self, version: int) -> Path:
        """纪要 map 中间结果：notes_v<N>_map.json（长稿失败续跑用）。

        缓存的是每个分段已经成功的 JSON 结果，带内容与模板指纹。它只用于少付一次
        map 调用，不替代 notes_v<N>.md；指纹不一致时 runner 会忽略并重算。
        """

        return self.dir / f"notes_v{int(version)}_map.json"

    def notes_reduce_cache(self, version: int, kind: str) -> Path:
        """某一版纪要的 reduce 结果缓存（详细 / 简洁各一份）。

        长稿的 reduce 也是一次付费调用。详细版成功后简洁版失败、或进程在落库前中断时，
        下一次重试应复用已经成功的那次 reduce，而不是把同一段摘要再买一遍。
        文件带指纹；逐字稿、模板、Provider 或分段结果变化后会自动失效。
        """

        return self.dir / f"notes_v{int(version)}_reduce_{kind}.json"

    def knowledge_markdown(self, doc_id: str) -> Path:
        """待上传 Viking 的 Markdown 临时文件；上传发送后由索引作业删除。"""

        safe = "".join(ch for ch in str(doc_id) if ch.isalnum() or ch in "_-")
        return self.dir / f"knowledge_{safe[:80] or 'index'}.md"

    @property
    def export_path(self) -> Path:
        """导出包落地的**临时**文件：data/tmp/exports/<pid>-<ts>.vsproj。

        ⚠️ 刻意放在工程目录之外。导出包大小 ≈ 整个工程（含音频），早期直接写在
        data/projects/<pid>/export.vsproj → 用户每导出一次，工程体积就翻一倍，
        与「工程目录不该膨胀」的 S0 原则直接冲突。调用方负责发送完即删除。
        """

        d = self.root.parent / "tmp" / "exports"
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{self.project_id}-{now_sec()}.vsproj"

    def source_path(self, ext: str) -> Path:
        """source.<ext>：ext 不含点，已做白名单校验（见 sanitize_ext）。"""

        return self.dir / f"source.{sanitize_ext(ext)}"

    def stage_file(self, stage: int) -> Path:
        return self.dir / f"stage_{stage}.json"

    def disk_stats(self) -> dict[str, Any]:
        """工程目录分项体积（T-106 磁盘看板）。

        S0 之后工程目录只剩「源音频 + 几个 JSON」，segments 一般恒为 0 ——
        这一项保留是为了让老工程（迁移前留下的）一眼看出体积花在哪、
        并给「清理派生文件」按钮一个可核对的目标。
        """

        total = source_bytes = audio_bytes = segments_bytes = 0
        segment_files = 0
        for p in self.dir.rglob("*"):
            if not p.is_file():
                continue
            try:
                size = p.stat().st_size
            except OSError:  # 文件刚好被删/无权限：跳过，别让看板整个报错
                continue
            total += size
            rel_parts = p.relative_to(self.dir).parts
            if len(rel_parts) > 1 and rel_parts[0] == "segments":
                segments_bytes += size
                segment_files += 1
            elif p.name.startswith("source."):
                source_bytes += size
            elif p.name.startswith("audio_play."):
                audio_bytes += size
        return {
            "source_bytes": source_bytes,
            "audio_bytes": audio_bytes,
            "segments_bytes": segments_bytes,
            "segment_files": segment_files,
            "total_bytes": total,
        }

    # ---------- JSON 读写 ----------
    def write_json(self, path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)  # 原子替换：断电不留半个文件

    def read_json(self, path: Path) -> Any | None:
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None

    def write_stage(self, stage: int, *, ok: bool, detail: dict[str, Any] | None = None) -> None:
        """阶段完成即写（断点续跑凭证，《03》§2.4）。"""

        self.write_json(
            self.stage_file(stage),
            {
                "schema_version": SCHEMA_VERSION,
                "stage": stage,
                "name": STAGE_LABELS.get(stage, f"stage{stage}"),
                "ok": ok,
                "at": now_sec(),
                "detail": detail or {},
            },
        )

    def read_stage(self, stage: int) -> dict[str, Any] | None:
        data = self.read_json(self.stage_file(stage))
        if not isinstance(data, dict):
            return None
        return data

    def completed_stages(self) -> list[int]:
        """已成功完成的阶段号（升序）。"""

        out: list[int] = []
        for stage in range(1, 9):
            d = self.read_stage(stage)
            if d and d.get("ok") is True:
                out.append(stage)
        return out

    def stage_timings(self) -> list[dict[str, Any]]:
        """各阶段耗时汇总（T-142，工程详情「耗时」面板）。

        `elapsed_ms` 由编排器写进 stage_<n>.json 的 detail；S4 之前的老工程没有这个键，
        这里如实给 None（面板显示「—」），不猜、不推算。
        """

        out: list[dict[str, Any]] = []
        for stage in range(1, 9):
            d = self.read_stage(stage)
            if not d:
                continue
            det = d.get("detail") or {}
            out.append({
                "stage": stage,
                "name": d.get("name") or STAGE_LABELS.get(stage, f"stage{stage}"),
                "ok": d.get("ok") is True,
                "at": d.get("at"),
                "elapsed_ms": det.get("elapsed_ms"),
            })
        return out


def sanitize_ext(ext: str) -> str:
    """扩展名白名单化：去掉点与路径分隔符，只留字母数字（防路径穿越/中文名事故）。"""

    cleaned = "".join(ch for ch in str(ext).lstrip(".").lower() if ch.isalnum())
    return cleaned[:8] or "bin"


# ---------------- 磁盘看板与瘦身迁移（T-106）----------------

# S0 之前的三个派生文件：体积花在这里，功能上都不需要（试听走 /segment 即时切片）。
LEGACY_AUDIO = "audio_16k.wav"    # 旧版归一化 PCM：源的 2~4 倍，常与源逐字节重复
LEGACY_SEGMENTS = "segments"      # 旧版逐句切片目录
LEGACY_PEAKS = "peaks.json"       # 波形缓存：换音源后按新源自动重算

# 磁盘看板「哪个工程最大」最多列几行：这一屏是定位大头用的，不是完整清单。
MAX_DISK_PROJECT_ROWS = 10


def tree_bytes(path: Path) -> int:
    """目录递归体积（读不到的文件跳过，别让看板整体报错）。"""

    if not path.exists():
        return 0
    total = 0
    for p in path.rglob("*"):
        if not p.is_file():
            continue
        try:
            total += p.stat().st_size
        except OSError:
            continue
    return total


def global_disk_stats(settings: Any) -> dict[str, Any]:
    """全局磁盘看板（T-106 设置页）：数据目录总量 + 分项 + 分工程明细 + 阈值告警。

    分工程明细（F7）：用户看到「工程占 12 GB」之后的第一反应是「哪个工程这么大」。
    只回 id 与字节数（不带名字，files 层不碰数据库），名字由接口层补，见 routes_settings。
    默认按体积降序取前 10 个 —— 这一屏是用来定位大头的，不是完整清单。
    """

    data_dir = settings.data_dir
    db_bytes = settings.db_path.stat().st_size if settings.db_path.exists() else 0
    projects_dir = settings.projects_dir
    total = tree_bytes(data_dir)
    projects_bytes = tree_bytes(projects_dir)
    sized = sorted(
        ({"id": p.name, "bytes": tree_bytes(p)} for p in projects_dir.iterdir() if p.is_dir()),
        key=lambda item: (-item["bytes"], item["id"]),
    ) if projects_dir.is_dir() else []
    warn_bytes = int(max(0.0, float(settings.disk_warn_gb)) * 1024**3)
    return {
        "data_dir": str(data_dir),
        "total_bytes": total,
        "projects_bytes": projects_bytes,
        "db_bytes": db_bytes,
        "models_bytes": tree_bytes(data_dir / "models"),
        # 导出中转与其它临时文件：看一眼就知道有没有漏删
        "tmp_bytes": tree_bytes(data_dir / "tmp"),
        "other_bytes": max(0, total - projects_bytes - db_bytes
                           - tree_bytes(data_dir / "models") - tree_bytes(data_dir / "tmp")),
        "projects_count": len(sized),
        # 分工程明细（降序前 10）；名字由接口层按 id 补上
        "projects": sized[:MAX_DISK_PROJECT_ROWS],
        "warn_bytes": warn_bytes,   # 0 = 不告警
        "over_warn": bool(warn_bytes and total > warn_bytes),
    }


def plan_legacy_cleanup(project_dir: Path) -> tuple[list[str], list[tuple[str, str]]]:
    """→ (将删除的相对路径, 将改名的 (src, dst))。只认上面三个名字，其余一律不碰。"""

    delete: list[str] = []
    rename: list[tuple[str, str]] = []
    if (project_dir / LEGACY_AUDIO).exists():
        if list(project_dir.glob("source.*")):
            delete.append(LEGACY_AUDIO)
        else:  # 唯一音源 → 改名保命，绝不留下「一个音频都没有」的工程
            rename.append((LEGACY_AUDIO, "source.wav"))
    if (project_dir / LEGACY_SEGMENTS).is_dir():
        delete.append(LEGACY_SEGMENTS)
    if (project_dir / LEGACY_PEAKS).exists():
        delete.append(LEGACY_PEAKS)
    return delete, rename


def shrink_legacy_derived(projects_root: Path, *, apply: bool = False) -> dict[str, Any]:
    """清理老工程的派生文件（T-106「只保留必要切片」）。

    apply=False 只预演（一个字节都不动），供设置页二次确认时列出将删的文件数与体积。
    所有删除都限定在 projects_root 之内。返回前后体积，方便核对「省了多少」。
    """

    root = projects_root.resolve()
    dirs = sorted(p for p in projects_root.iterdir() if p.is_dir()) if projects_root.is_dir() else []
    items: list[dict[str, Any]] = []
    before_bytes = tree_bytes(projects_root)
    freed_total = 0
    files_total = 0
    for pdir in dirs:
        delete, rename = plan_legacy_cleanup(pdir)
        if not delete and not rename:
            continue
        targets = [pdir / rel for rel in delete]
        freed = 0
        n_files = 0
        for target in targets:
            if target.is_dir():
                for f in target.rglob("*"):
                    if f.is_file():
                        n_files += 1
                        with contextlib.suppress(OSError):
                            freed += f.stat().st_size
            elif target.exists():
                n_files += 1
                freed += target.stat().st_size
        if apply:
            for src, dst in rename:  # 兜底改名先做，再删
                (pdir / src).replace(pdir / dst)
            for target in targets:
                resolved = target.resolve()
                if root != resolved and root not in resolved.parents:  # 越界保护
                    raise ValueError(f"拒绝越界操作：{resolved}")
                if resolved.is_dir():
                    shutil.rmtree(resolved)
                elif resolved.exists():
                    resolved.unlink()
        freed_total += freed
        files_total += n_files
        items.append({
            "project_id": pdir.name,
            "before_bytes": tree_bytes(pdir) + (freed if apply else 0),
            "freed_bytes": freed,
            "file_count": n_files,
            "delete": delete,
            "rename": [list(r) for r in rename],
        })
    return {
        "applied": bool(apply),
        "projects": items,
        "project_count": len(items),
        "file_count": files_total,
        "freed_bytes": freed_total,
        "before_bytes": before_bytes,
        "after_bytes": before_bytes - freed_total if apply else before_bytes,
    }


# ---------------- 人物画像资产（S7-new）----------------

def profiles_dir(root: Path, *, create: bool = True) -> Path:
    """人物画像的 Markdown 资产目录：data/profiles/。

    画像跨工程（一个人常出现在多个工程里），挂到某个工程目录下都不合适，
    所以与 data/tmp 平级；文件名用 speaker_id，避免中文名重名与路径事故。
    create=False 用于「只查在不在」（读接口不该顺手建目录）。
    """

    d = Path(root).parent / "profiles"
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return d


def profile_md(root: Path, speaker_id: str, *, create: bool = True) -> Path:
    """某个人画像的 md 资产路径（不保证已存在）。"""

    safe = "".join(ch for ch in str(speaker_id) if ch.isalnum() or ch in "-_")[:64] or "unknown"
    return profiles_dir(root, create=create) / (safe + ".md")
