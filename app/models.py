# -*- coding: utf-8 -*-
"""
Structured dataclasses representing real-time Microsoft Rewards task statuses.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List


@dataclass
class CardTask:
    title: str
    points: int = 0
    category: str = "daily_set"  # daily_set | earn_daily | punch_card
    completed: bool = False
    locked: bool = False
    is_punchcard: bool = False
    url: str = ""
    progress_text: str = ""
    offer_id: str = ""
    hash: str = ""
    promotion_type: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SearchStatus:
    current: int = 0
    max_points: int = 0
    pts_per_search: int = 3
    streak_current: int = 0
    streak_target: int = 1
    streak_days: int = 0
    cooldown_detected: bool = False
    source: str = "unknown"  # points_breakdown | dashboard_tile | api_getuserinfo | fallback

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["completed"] = self.max_points > 0 and self.current >= self.max_points
        return d


@dataclass
class EdgeBrowseStatus:
    available: bool = False
    current_min: int = 0
    target_min: int = 30
    streak_days: int = 0
    completed: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class MobileCheckInStatus:
    available: bool = False
    current: int = 0
    target: int = 1
    streak_days: int = 0
    completed: bool = False
    oauth_ready: bool = False
    read_to_earn_current: int = 0
    read_to_earn_max: int = 0
    dapi_completed: bool = False
    dapi_country: str = ""
    web_country: str = ""
    region_mismatch: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DailySnapshot:
    timestamp: str = ""
    account_id: str = ""
    account_email: str = ""
    account_name: str = ""
    total_points: int = 0
    streak_days: int = 0
    claimable_points: int = 0
    daily_set_current: int = 0
    daily_set_target: int = 3
    daily_set_cards: List[CardTask] = field(default_factory=list)
    earn_daily_cards: List[CardTask] = field(default_factory=list)
    earn_daily_points_current: int = 0
    earn_daily_points_max: int = 0
    punch_cards: List[CardTask] = field(default_factory=list)
    search: SearchStatus = field(default_factory=SearchStatus)
    edge_browse: EdgeBrowseStatus = field(default_factory=EdgeBrowseStatus)
    mobile_checkin: MobileCheckInStatus = field(default_factory=MobileCheckInStatus)
    all_completed: bool = False
    missing_tasks: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "account_id": self.account_id,
            "account_email": self.account_email,
            "account_name": self.account_name,
            "total_points": self.total_points,
            "streak_days": self.streak_days,
            "claimable_points": self.claimable_points,
            "daily_set_current": self.daily_set_current,
            "daily_set_target": self.daily_set_target,
            "daily_set_cards": [c.to_dict() for c in self.daily_set_cards],
            "earn_daily_cards": [c.to_dict() for c in self.earn_daily_cards],
            "earn_daily_points_current": self.earn_daily_points_current,
            "earn_daily_points_max": self.earn_daily_points_max,
            "punch_cards": [c.to_dict() for c in self.punch_cards],
            "search": self.search.to_dict(),
            "edge_browse": self.edge_browse.to_dict(),
            "mobile_checkin": self.mobile_checkin.to_dict(),
            "all_completed": self.all_completed,
            "missing_tasks": list(self.missing_tasks),
            "notes": list(self.notes),
        }


AccountSnapshot = DailySnapshot
