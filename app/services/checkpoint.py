"""运行态检查点（checkpoint）存取。

用途：一条告警的协作流程跑到一半时把黑板存下来，进程重启 / 本轮异常后
用同一个 run_key 接着跑，而不是从头再来一遍。

设计取舍：
- 一条 run_key 只保留一份最新现场（unique 约束 + upsert），不做历史版本；
- 正常结束标记 DONE、异常标记 FAILED，只有 RUNNING 会被 load 出来续跑；
- 序列化走 `app.agents.snapshot` 的纯函数，存不下就抛错，不静默丢状态。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from app.agents.events import CollaborationBlackboard
from app.agents.snapshot import board_from_dict, board_to_dict
from app.models.entities import RuntimeCheckpoint, now


class CheckpointStore:
    # 检查点读写：对上层暴露的是「黑板 + 轮数」，不是 JSON 细节
    def __init__(self, db: Session):
        self.db = db

    def _row(self, run_key: str) -> RuntimeCheckpoint | None:
        return self.db.query(RuntimeCheckpoint).filter(RuntimeCheckpoint.run_key == run_key).first()

    def load(self, run_key: str) -> dict[str, Any] | None:
        """取回可续跑的现场；没有或已结束则返回 None。"""

        row = self._row(run_key)
        if row is None or row.status != "RUNNING" or not row.payload_json:
            return None
        try:
            data = json.loads(row.payload_json)
        except json.JSONDecodeError:
            return None  # 现场损坏，宁可重跑也不要按半截状态继续
        return {"rounds": row.rounds, "board": board_from_dict(data)}

    def save(self, run_key: str, rounds: int, board: CollaborationBlackboard) -> None:
        """保存第 rounds 轮结束后的现场（RUNNING）。"""

        payload = json.dumps(board_to_dict(board), ensure_ascii=False, default=str)
        row = self._row(run_key)
        if row is None:
            row = RuntimeCheckpoint(run_key=run_key)
            self.db.add(row)
        row.rounds = rounds
        row.status = "RUNNING"
        row.payload_json = payload
        row.error = ""
        row.updated_at = now()
        self.db.commit()

    def complete(self, run_key: str, rounds: int) -> None:
        """正常结束：保留末轮现场做审计，但不再参与续跑。"""

        row = self._row(run_key)
        if row is None:
            row = RuntimeCheckpoint(run_key=run_key)
            self.db.add(row)
        row.rounds = rounds
        row.status = "DONE"
        row.error = ""
        row.updated_at = now()
        self.db.commit()

    def fail(self, run_key: str, error: str) -> None:
        """异常结束：保留最后一轮现场，供人工排查或手动重置后续跑。"""

        row = self._row(run_key)
        if row is None:
            return
        row.status = "FAILED"
        row.error = error[:2000]
        row.updated_at = now()
        self.db.commit()

    def reset(self, run_key: str) -> bool:
        """手动作废现场（例如怀疑状态不一致时强制重跑）。"""

        row = self._row(run_key)
        if row is None:
            return False
        self.db.delete(row)
        self.db.commit()
        return True

    def list_recent(self, limit: int = 50) -> list[RuntimeCheckpoint]:
        return (
            self.db.query(RuntimeCheckpoint)
            .order_by(RuntimeCheckpoint.updated_at.desc())
            .limit(limit)
            .all()
        )