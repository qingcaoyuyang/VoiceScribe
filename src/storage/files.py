"""工程目录布局与路径解析（T-006，F11：一段音频 = 一个工程目录）。

projects/<id>/
├── source.<ext>        原始上传文件（保留，便于复核）
├── audio_16k.wav       归一化音频：播放器、切片、波形全靠它（自包含）
├── asr_raw.json        云端原始返回归档 → 零付费重跑的依据（P-2 原则）
├── transcript.json     规范化逐字稿（Parse 产物）
├── meta.json           工程元数据快照（.vsproj 导出用）
├── peaks.json          波形峰值缓存（P3）
├── segments/           ≥1.5s 的可建库切片（相对路径入 utterances.seg_path）
└── stage_<n>.json      断点续跑凭证，每阶段完成即写
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from src.constants import SCHEMA_VERSION, STAGE_LABELS
from src.util.ids import now_sec


class ProjectFiles:
    """一个工程的全部路径解析。只做路径与读写，不碰 DB（H10）。"""

    def __init__(self, root: Path, project_id: str) -> None:
        self.root = Path(root)
        self.project_id = project_id
        self.dir = self.root / project_id

    # ---------- 生命周期 ----------
    def ensure(self) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.segments_dir.mkdir(parents=True, exist_ok=True)
        return self.dir

    def exists(self) -> bool:
        return self.dir.is_dir()

    def destroy(self) -> None:
        """物理删除工程目录（DELETE /api/projects/{id} 的 hard 模式）。"""

        if self.dir.exists():
            shutil.rmtree(self.dir, ignore_errors=True)

    # ---------- 固定文件 ----------
    @property
    def segments_dir(self) -> Path:
        return self.dir / "segments"

    @property
    def audio_16k(self) -> Path:
        return self.dir / "audio_16k.wav"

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

    @property
    def export_path(self) -> Path:
        return self.dir / "export.vsproj"

    def source_path(self, ext: str) -> Path:
        """source.<ext>：ext 不含点，已做白名单校验（见 sanitize_ext）。"""

        return self.dir / f"source.{sanitize_ext(ext)}"

    def stage_file(self, stage: int) -> Path:
        return self.dir / f"stage_{stage}.json"

    def segment_path(self, utterance_id: str) -> Path:
        return self.segments_dir / f"{utterance_id}.wav"

    def segment_rel(self, utterance_id: str) -> str:
        """入库用的相对路径（相对工程目录），保证工程目录整体可迁移。"""

        return f"segments/{utterance_id}.wav"

    def resolve_rel(self, rel: str) -> Path:
        """把库里的相对路径解析回绝对路径。防止越界（../）访问。"""

        cand = (self.dir / rel).resolve()
        base = self.dir.resolve()
        if base not in cand.parents and cand != base:
            raise ValueError(f"非法相对路径（越界）：{rel}")
        return cand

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

    def write_meta(self, payload: dict[str, Any]) -> None:
        payload.setdefault("schema_version", SCHEMA_VERSION)
        self.write_json(self.meta, payload)

    def list_files(self) -> dict[str, int]:
        """工程目录清单（导出/体检用）：相对路径 → 字节数。"""

        out: dict[str, int] = {}
        if not self.dir.exists():
            return out
        for p in sorted(self.dir.rglob("*")):
            if p.is_file():
                out[str(p.relative_to(self.dir))] = p.stat().st_size
        return out


def sanitize_ext(ext: str) -> str:
    """扩展名白名单化：去掉点与路径分隔符，只留字母数字（防路径穿越/中文名事故）。"""

    cleaned = "".join(ch for ch in str(ext).lstrip(".").lower() if ch.isalnum())
    return cleaned[:8] or "bin"


def projects_root(data_dir: Path) -> Path:
    return Path(data_dir) / "projects"
