"""红字发票按项目拆分的核心算法（全部使用整数分，杜绝浮点误差）。

规则（见需求）：
1. 按开票顺序逐张红票处理；每张红票以“各项目当前剩余金额”为权重。
2. 每个项目先向下取整：base_i = floor(R * w_i / W)，其中 W = 剩余权重合计。
3. 还差的分数 L = R - sum(base_i)（即需要补一分的项目数），
   按余数 remainder_i = (R * w_i) mod W 从大到小排序；
   余数相同按项目号（字符串字典序）升序；
   取前 L 个项目各补 1 分。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Allocation:
    project_no: str
    base_cents: int
    remainder_cents: int
    bonus_cents: int
    allocated_cents: int


def split_red_allocations(
    weights: list[tuple[str, int]],
    total_cents: int,
) -> list[Allocation]:
    """把一张红票的冲减总额 ``total_cents`` 按各项目剩余权重拆分。

    ``weights`` 为 ``[(项目号, 剩余金额_分), ...]``，顺序即蓝票项目录入顺序；
    返回结果保持该顺序。调用方需保证 ``0 <= total_cents <= sum(weights)``。
    """
    if not isinstance(total_cents, int) or isinstance(total_cents, bool):
        raise TypeError("冲减额必须是整数分")
    if total_cents < 0:
        raise ValueError("冲减额不能为负")

    cleaned: list[tuple[str, int]] = []
    for project_no, weight in weights:
        if not isinstance(weight, int) or isinstance(weight, bool):
            raise TypeError("项目权重必须是整数分")
        if weight < 0:
            raise ValueError(f"项目 {project_no} 的剩余金额为负")
        cleaned.append((str(project_no), weight))

    total_weight = sum(w for _, w in cleaned)
    if total_cents > total_weight:
        raise ValueError(
            f"红票金额 {total_cents} 分超过当前可冲减权重合计 {total_weight} 分"
        )

    # 特殊情况：所有项目剩余都是 0，只有金额 0 可拆（红票金额要求 > 0，正常不会走到）。
    if total_weight == 0:
        if total_cents != 0:  # pragma: no cover - 由上层累计校验拦截
            raise ValueError("剩余金额合计为 0，无法拆分正金额红票")
        return [
            Allocation(p, 0, 0, 0, 0)
            for p, _ in cleaned
        ]

    rows: list[dict[str, object]] = []
    floor_sum = 0
    for project_no, weight in cleaned:
        base, remainder = divmod(total_cents * weight, total_weight)
        floor_sum += base
        rows.append(
            {
                "project_no": project_no,
                "base_cents": base,
                "remainder_cents": remainder,
            }
        )

    extra = total_cents - floor_sum
    if extra < 0 or extra > len(rows):  # 理论上 extra < 项目数
        raise RuntimeError(f"补分数量异常: extra={extra}, projects={len(rows)}")

    # 余数降序；同余按项目号升序（Python 字符串字典序）。
    ranked = sorted(
        rows,
        key=lambda r: (-int(r["remainder_cents"]), str(r["project_no"])),
    )
    bonus_projects = {str(r["project_no"]) for r in ranked[:extra]}

    result: list[Allocation] = []
    for row in rows:
        project_no = str(row["project_no"])
        base = int(row["base_cents"])
        remainder = int(row["remainder_cents"])
        bonus = 1 if project_no in bonus_projects else 0
        result.append(
            Allocation(
                project_no=project_no,
                base_cents=base,
                remainder_cents=remainder,
                bonus_cents=bonus,
                allocated_cents=base + bonus,
            )
        )

    # 不变量自检：拆分合计必须恰好等于红票总额。
    if sum(a.allocated_cents for a in result) != total_cents:
        raise RuntimeError("拆分合计与红票金额不一致")
    return result
