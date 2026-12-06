"""拆分算法的手算对拍与边界用例。"""

from __future__ import annotations

import random

import pytest

from app.money import split_red_allocations


def alloc_map(allocations):
    return {a.project_no: a for a in allocations}


def test_exact_proportional_full_offset():
    out = split_red_allocations([("P01", 4000), ("P02", 6000)], 10000)
    m = alloc_map(out)
    assert m["P01"].allocated_cents == 4000
    assert m["P02"].allocated_cents == 6000
    assert all(a.bonus_cents == 0 and a.remainder_cents == 0 for a in out)


def test_largest_remainder_bonus_goes_to_biggest_remainder():
    # W=600, R=100
    # P1: 100*100/600 = 16 余 400
    # P2: 100*200/600 = 33 余 200
    # P3: 100*300/600 = 50 余 0
    # 基础合计 99，差 1 分 -> 余数最大的 P1 补 1 分
    out = split_red_allocations([("P1", 100), ("P2", 200), ("P3", 300)], 100)
    m = alloc_map(out)
    assert (m["P1"].base_cents, m["P1"].remainder_cents, m["P1"].bonus_cents,
            m["P1"].allocated_cents) == (16, 400, 1, 17)
    assert (m["P2"].base_cents, m["P2"].remainder_cents, m["P2"].bonus_cents,
            m["P2"].allocated_cents) == (33, 200, 0, 33)
    assert (m["P3"].base_cents, m["P3"].remainder_cents, m["P3"].bonus_cents,
            m["P3"].allocated_cents) == (50, 0, 0, 50)
    assert [a.allocated_cents for a in out] == [17, 33, 50]


def test_tie_remainder_broken_by_project_no_ascending():
    # 两个项目剩余相等、余数相等，唯一 1 分补给项目号较小者
    out = split_red_allocations([("A", 200), ("B", 200)], 1)
    assert [a.allocated_cents for a in out] == [1, 0]
    assert out[0].bonus_cents == 1 and out[1].bonus_cents == 0

    # 三项目同余：即使录入顺序是 C,A,B，补分仍按项目号 A
    out3 = split_red_allocations([("C", 100), ("A", 100), ("B", 100)], 1)
    assert [a.project_no for a in out3] == ["C", "A", "B"]  # 保持录入顺序
    assert [a.allocated_cents for a in out3] == [0, 1, 0]


def test_zero_weight_project_never_receives_bonus():
    out = split_red_allocations([("P01", 500), ("P02", 500), ("P03", 0)], 999)
    m = alloc_map(out)
    # P01/P02: floor 499 余 500；P03: 0 余 0；基础合计 998，补 1 分 -> P01（同余项目号升序）
    assert m["P01"].allocated_cents == 500
    assert m["P02"].allocated_cents == 499
    assert m["P03"].allocated_cents == 0
    assert sum(a.allocated_cents for a in out) == 999


def test_demo_dataset_first_red_exact_values():
    # README/demo 使用的 B-DEMO-001 第一张红票 12345 分
    out = split_red_allocations(
        [("P01", 40000), ("P02", 35000), ("P03", 25000)], 12345
    )
    assert [a.allocated_cents for a in out] == [4938, 4321, 3086]
    assert [a.bonus_cents for a in out] == [0, 1, 0]


@pytest.mark.parametrize("seed", range(60))
def test_randomized_invariants(seed):
    rng = random.Random(seed)
    n = rng.randint(1, 6)
    weights = [(f"P{i:02d}", rng.randint(1, 5000)) for i in range(n)]
    total_weight = sum(w for _, w in weights)
    total = rng.randint(0, total_weight)
    out = split_red_allocations(weights, total)

    assert len(out) == n
    assert sum(a.allocated_cents for a in out) == total  # 合计精确
    for alloc, (_, weight) in zip(out, weights):
        assert 0 <= alloc.allocated_cents <= weight  # 不超项目剩余
        assert alloc.allocated_cents == alloc.base_cents + alloc.bonus_cents
        assert alloc.bonus_cents in (0, 1)
    # 补分数量等于差额
    bonus_count = sum(a.bonus_cents for a in out)
    floor_sum = sum(a.base_cents for a in out)
    assert bonus_count == total - floor_sum


def test_deterministic():
    weights = [("P01", 12345), ("P02", 6789), ("P03", 4321)]
    first = split_red_allocations(weights, 7777)
    second = split_red_allocations(weights, 7777)
    assert [a.__dict__ for a in first] == [a.__dict__ for a in second]


def test_reject_amount_over_weight():
    with pytest.raises(ValueError):
        split_red_allocations([("P01", 100)], 101)


def test_reject_negative_amount():
    with pytest.raises(ValueError):
        split_red_allocations([("P01", 100)], -1)
