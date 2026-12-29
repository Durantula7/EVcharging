"""Pure calendar arithmetic shared by forecast readers and risk calculations."""
from datetime import date, timedelta

from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN


def compute_next_windows(
    base_date: str,
    base_slot: int,
    horizon: int = 4,
    *,
    min_date: str = VALID_DATE_MIN,
    max_date: str = VALID_DATE_MAX,
) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    """Split the next 15-minute slots into covered and out-of-range windows."""
    day = date.fromisoformat(base_date)
    if not 1 <= base_slot <= 96 or not 1 <= horizon <= 4:
        raise ValueError("起报时段应为 1 至 96，预测跨度应为 1 至 4 段。")
    valid, outside = [], []
    for step in range(horizon):
        offset, index = divmod(base_slot + step, 96)
        target = (day + timedelta(days=offset)).isoformat()
        (valid if min_date <= target <= max_date else outside).append((target, index + 1))
    return valid, outside
