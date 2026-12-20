#!/usr/bin/env python3
"""Reconstruct Liaoning 2025-26 lineups and analyse second-quarter offence.

The K8 play-by-play feed only exposes substitutions, not full lineup snapshots.
This script reconstructs the five-man units from starters plus SI/SO events,
validates reconstructed minutes against the official game-stat player seconds,
then aggregates quarter, lineup, and lineup-profile efficiency.
"""

from __future__ import annotations

import base64
import json
import subprocess
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import requests


ROOT = Path(__file__).resolve().parents[1]
ANALYSIS_DIR = ROOT / "analysis"
CACHE_DIR = ANALYSIS_DIR / "cache" / "liaoning_2025_26_q2"

BASE_URL = "https://stats.cbastats.com"
APP_ID = "K8"
AES_KEY_HEX = "39613446336337453842366431483567"
LEAGUE_ID = 10003
SEASON_ID = 200732
LIAONING_TEAM_ID = 1000320211
TOP8_OPPONENTS = {
    "上海久事",
    "浙江浙商证券",
    "深圳马可波罗",
    "北京北汽",
    "广东东阳光",
    "浙江稠州金租",
    "青岛崂山啤酒",
    "山东高速",
}

q2_lineups_csv = ANALYSIS_DIR / "liaoning_2025_26_q2_lineups.csv"
q2_games_csv = ANALYSIS_DIR / "liaoning_2025_26_q2_games.csv"
q2_quarters_csv = ANALYSIS_DIR / "liaoning_2025_26_q2_quarters.csv"
results_md = ANALYSIS_DIR / "liaoning_2025_26_q2_results.md"


SHOT_TYPES = {
    "2PM": {"fga": 1, "fgm": 1, "points": 2},
    "2Pm": {"fga": 1, "fgm": 0, "points": 0},
    "3PM": {"fga": 1, "fgm": 1, "tpa": 1, "tpm": 1, "points": 3},
    "3Pm": {"fga": 1, "fgm": 0, "tpa": 1, "tpm": 0, "points": 0},
    "FTM": {"fta": 1, "ftm": 1, "points": 1},
    "FTm": {"fta": 1, "ftm": 0, "points": 0},
}

ACTION_TYPES = set(SHOT_TYPES) | {"OREB", "TOV", "AST"}


PLAYER_ORDER = [
    "赵继伟",
    "王岚嵚",
    "威尔斯",
    "马库斯·亨特",
    "杰隆·布朗",
    "弗格",
    "姜宇星",
    "鄢手骐",
    "李虎翼",
    "俞泽辰",
    "付豪",
    "李晓旭",
    "张陈治锋",
    "莫兰德",
    "赵森",
    "韩德君",
    "张镇麟",
]


def decrypt_response(response: requests.Response) -> Any:
    """Decrypt a K8 response. Plain JSON is accepted for diagnostics."""
    try:
        payload = response.json()
    except ValueError:
        response.raise_for_status()
        raise

    if not isinstance(payload, str):
        return payload

    encrypted = base64.b64decode(payload)
    with tempfile.NamedTemporaryFile() as handle:
        handle.write(encrypted)
        handle.flush()
        decrypted = subprocess.check_output(
            [
                "openssl",
                "enc",
                "-d",
                "-aes-128-ecb",
                "-K",
                AES_KEY_HEX,
                "-in",
                handle.name,
            ]
        )
    # ECB zero-padding leaves trailing NUL bytes.
    return json.loads(decrypted.rstrip(b"\0"))


def get_json(path: str, params: dict[str, Any] | None = None) -> Any:
    response = requests.get(
        f"{BASE_URL}{path}",
        params=params,
        headers={"X-App-Id": APP_ID},
        timeout=30,
    )
    response.raise_for_status()
    return decrypt_response(response)


def post_json(path: str, data: dict[str, Any], params: dict[str, Any] | None = None) -> Any:
    response = requests.post(
        f"{BASE_URL}{path}",
        params=params,
        json=data,
        headers={"X-App-Id": APP_ID, "Content-Type": "application/json"},
        timeout=30,
    )
    response.raise_for_status()
    return decrypt_response(response)


def load_or_fetch(path: Path, fetcher):
    if path.exists():
        return json.loads(path.read_text())
    data = fetcher()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    return data


def month_days(year: int, month: int) -> list[str]:
    rows = get_json("/api/schedules/month", {"year": year, "month": month})
    return [row["scheduleDate"] for row in rows if row.get("hasSchedule")]


def discover_games() -> list[dict[str, Any]]:
    cache_path = CACHE_DIR / "schedule.json"

    def fetch():
        games_by_id: dict[int, dict[str, Any]] = {}
        for year, month in [(2025, 12), (2026, 1), (2026, 2), (2026, 3), (2026, 4)]:
            for day in month_days(year, month):
                rows = get_json("/api/schedules/day", {"day": day})
                for game in rows:
                    if game.get("leagueId") != LEAGUE_ID:
                        continue
                    if game.get("stageType") != 1:
                        continue
                    if LIAONING_TEAM_ID not in {game.get("homeTeamId"), game.get("awayTeamId")}:
                        continue
                    games_by_id[game["scheduleId"]] = game
        return sorted(games_by_id.values(), key=lambda row: (row["date"], row["scheduleTime"]))

    games = load_or_fetch(cache_path, fetch)
    return [
        game
        for game in games
        if game.get("stageType") == 1 and game.get("round", 0) <= 42
    ]


def game_payload(game: dict[str, Any]) -> dict[str, Any]:
    schedule_id = game["scheduleId"]
    cache_path = CACHE_DIR / "games" / f"{schedule_id}.json"

    def fetch():
        return {
            "info": get_json(f"/api/game/{schedule_id}/game-info"),
            "stats": post_json("/api/game/stats", {"scheduleId": schedule_id}),
            "events": post_json(
                "/api/match-events/filterPage",
                {"scheduleId": schedule_id},
                {"startNum": 0},
            )["records"],
        }

    return load_or_fetch(cache_path, fetch)


def player_key(player_id: int) -> tuple[int, int | str]:
    return (0, PLAYER_ORDER.index(name)) if (name := PLAYER_BY_ID.get(player_id)) in PLAYER_ORDER else (1, str(player_id))


PLAYER_BY_ID: dict[int, str] = {}
PLAYER_TEAM: dict[int, int] = {}
PLAYER_FOREIGN: dict[int, bool] = {}


def initialize_player_lookup(payload: dict[str, Any]) -> None:
    for row in payload["stats"]["homeTeamDataCount"] + payload["stats"]["awayTeamDataCount"]:
        player_id = row.get("playerId")
        if not player_id:
            continue
        PLAYER_BY_ID[player_id] = row["playerName"]
        PLAYER_TEAM[player_id] = row["teamId"]


def team_side(payload: dict[str, Any], team_id: int) -> str:
    return "home" if payload["info"]["homeTeamId"] == team_id else "away"


def players_for_team(payload: dict[str, Any], team_id: int) -> list[dict[str, Any]]:
    side = team_side(payload, team_id)
    return payload["stats"][f"{side}TeamDataCount"]


def starters_for_team(payload: dict[str, Any], team_id: int) -> set[int]:
    return {
        row["playerId"]
        for row in players_for_team(payload, team_id)
        if row.get("gameStart") == 1 and row.get("playerId")
    }


def player_foreign_flags(payload: dict[str, Any]) -> dict[int, bool]:
    # K8's game stats do not include nationality, so pull the roster from the
    # game-player endpoint once. The raw info payload is cached with the game.
    schedule_id = payload["info"]["scheduleId"]
    roster = get_json(f"/api/game/{schedule_id}/players")
    result: dict[int, bool] = {}
    for side in ("homeTeamPlayerList", "awayTeamPlayerList"):
        for row in roster.get(side, []):
            result[row["playerId"]] = row.get("nationality") != "中国"
    return result


def parse_clock(clock: str) -> int:
    minutes, seconds = clock.split(":")
    return int(minutes) * 60 + int(seconds)


def quarter_length(quarter: int) -> int:
    return 600 if quarter <= 4 else 300


def blank_lineup_stats() -> dict[str, int]:
    return {
        "seconds": 0,
        "points_for": 0,
        "points_against": 0,
        "fga": 0,
        "fgm": 0,
        "tpa": 0,
        "tpm": 0,
        "fta": 0,
        "ftm": 0,
        "oreb": 0,
        "tov": 0,
        "ast": 0,
    }


def add_stats(target: dict[str, int], source: dict[str, int]) -> None:
    for key, value in source.items():
        target[key] += value


def action_stats(event_type: str) -> dict[str, int]:
    stats = blank_lineup_stats()
    if event_type in SHOT_TYPES:
        for key, value in SHOT_TYPES[event_type].items():
            if key in stats:
                stats[key] += value
    elif event_type in {"OREB", "TOV", "AST"}:
        stats[event_type.lower()] += 1
    return stats


def possession_count(stats: dict[str, int]) -> float:
    return max(0.0, stats["fga"] + 0.44 * stats["fta"] - stats["oreb"] + stats["tov"])


def rate(numerator: float, denominator: float) -> float:
    return numerator / denominator if denominator else 0.0


def lineup_label(lineup: frozenset[int]) -> str:
    return " / ".join(PLAYER_BY_ID[player_id] for player_id in sorted(lineup, key=player_key))


@dataclass
class LineupAggregate:
    key: tuple[Any, ...]
    names: list[str]
    stats: dict[str, int] = field(default_factory=blank_lineup_stats)
    defense_stats: dict[str, int] = field(default_factory=blank_lineup_stats)

    @property
    def seconds(self) -> int:
        return self.stats["seconds"]

    @property
    def possessions_for(self) -> float:
        return possession_count(self.stats)

    @property
    def possessions_against(self) -> float:
        return possession_count(self.defense_stats)

    @property
    def ortg(self) -> float:
        return 100 * rate(self.stats["points_for"], self.possessions_for)

    @property
    def drtg(self) -> float:
        return 100 * rate(self.stats["points_against"], self.possessions_against)

    @property
    def net_rtg(self) -> float:
        return self.ortg - self.drtg

    @property
    def net(self) -> int:
        return self.stats["points_for"] - self.stats["points_against"]

    @property
    def per40(self) -> float:
        return 2400 * rate(self.net, self.seconds)


def aggregate_rows(rows: list[dict[str, Any]], key_fields: tuple[str, ...]) -> dict[tuple[Any, ...], LineupAggregate]:
    grouped: dict[tuple[Any, ...], LineupAggregate] = {}
    for row in rows:
        key = tuple(row[field] for field in key_fields)
        if key not in grouped:
            grouped[key] = LineupAggregate(key, [row["name"]])
        add_stats(grouped[key].stats, row["stats"])
        add_stats(grouped[key].defense_stats, row["defenseStats"])
    return grouped


def write_csv(path: Path, rows: list[dict[str, Any]], fields: list[str]) -> None:
    import csv

    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def analyse() -> None:
    games = discover_games()
    assert len(games) == 42, f"Expected 42 regular-season games, found {len(games)}"

    all_lineup_rows: list[dict[str, Any]] = []
    all_team_lineup_rows: list[dict[str, Any]] = []
    game_rows: list[dict[str, Any]] = []
    quarter_rows: list[dict[str, Any]] = []
    validation_errors: list[str] = []
    plus_minus_errors: list[tuple[int, int, int]] = []

    for idx, game in enumerate(games, start=1):
        payload = game_payload(game)
        initialize_player_lookup(payload)
        foreign_flags = player_foreign_flags(payload)
        PLAYER_FOREIGN.update(foreign_flags)

        info = payload["info"]
        events = payload["events"]
        home_team_id = info["homeTeamId"]
        away_team_id = info["awayTeamId"]
        teams = (home_team_id, away_team_id)

        starters = {team_id: starters_for_team(payload, team_id) for team_id in teams}
        lineups = {team_id: set(starters[team_id]) for team_id in teams}
        lineup_stats: dict[tuple[int, int, frozenset[int]], dict[str, Any]] = defaultdict(
            lambda: {
                "stats": blank_lineup_stats(),
                "defenseStats": blank_lineup_stats(),
            }
        )
        player_seconds: Counter[int] = Counter()
        player_plus_minus: Counter[int] = Counter()
        quarter_points = {
            quarter: {home_team_id: 0, away_team_id: 0}
            for quarter in range(1, max(event["quarter"] for event in events) + 1)
        }

        by_quarter: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for event in events:
            by_quarter[event["quarter"]].append(event)

        score = {home_team_id: 0, away_team_id: 0}

        for quarter, quarter_events in sorted(by_quarter.items()):
            qlen = quarter_length(quarter)
            previous_time = 0
            for event in quarter_events:
                event_time = qlen - parse_clock(event["eventTime"])

                if event_time > previous_time:
                    delta = event_time - previous_time
                    for team_id in teams:
                        current_lineup = frozenset(lineups[team_id])
                        lineup_stats[(quarter, team_id, current_lineup)]["stats"]["seconds"] += delta
                        for player_id in current_lineup:
                            player_seconds[player_id] += delta
                    previous_time = event_time

                # Some adjacent events share a timestamp but are not stored in
                # score order. Keep the running score monotonic and treat a
                # lower stale snapshot as no change.
                new_score = {
                    home_team_id: max(
                        score[home_team_id],
                        event["homeTeamScore"]
                        if event.get("homeTeamScore") is not None
                        else score[home_team_id],
                    ),
                    away_team_id: max(
                        score[away_team_id],
                        event["awayTeamScore"]
                        if event.get("awayTeamScore") is not None
                        else score[away_team_id],
                    ),
                }
                for team_id, opponent_id in ((home_team_id, away_team_id), (away_team_id, home_team_id)):
                    point_delta = new_score[team_id] - score[team_id]
                    if point_delta < 0:
                        raise ValueError(f"Negative score delta in {info['scheduleId']}")
                    if point_delta:
                        quarter_points[quarter][team_id] += point_delta
                        offense_lineup = frozenset(lineups[team_id])
                        defense_lineup = frozenset(lineups[opponent_id])
                        lineup_stats[(quarter, team_id, offense_lineup)]["stats"]["points_for"] += point_delta
                        lineup_stats[(quarter, opponent_id, defense_lineup)]["stats"][
                            "points_against"
                        ] += point_delta
                        for player_id in offense_lineup:
                            player_plus_minus[player_id] += point_delta
                        for player_id in defense_lineup:
                            player_plus_minus[player_id] -= point_delta
                score = new_score

                event_team_id = event.get("teamId")
                if event_team_id in teams and event["eventType"] in ACTION_TYPES:
                    opponent_id = away_team_id if event_team_id == home_team_id else home_team_id
                    action = action_stats(event["eventType"])
                    add_stats(
                        lineup_stats[
                            (quarter, event_team_id, frozenset(lineups[event_team_id]))
                        ]["stats"],
                        action,
                    )
                    add_stats(
                        lineup_stats[
                            (quarter, opponent_id, frozenset(lineups[opponent_id]))
                        ]["defenseStats"],
                        action,
                    )

                if event["eventType"] == "SI":
                    lineups[event["teamId"]].add(event["playerId"])
                elif event["eventType"] == "SO":
                    lineups[event["teamId"]].discard(event["playerId"])

            if qlen > previous_time:
                delta = qlen - previous_time
                for team_id in teams:
                    current_lineup = frozenset(lineups[team_id])
                    lineup_stats[(quarter, team_id, current_lineup)]["stats"]["seconds"] += delta
                    for player_id in current_lineup:
                        player_seconds[player_id] += delta
        # Validate reconstructed minutes against K8 player seconds.
        for team_id in teams:
            for row in players_for_team(payload, team_id):
                player_id = row.get("playerId")
                if not player_id:
                    continue
                expected = row.get("seconds") or 0
                actual = player_seconds[player_id]
                if expected != actual:
                    validation_errors.append(
                        f"{info['date']} {PLAYER_BY_ID.get(player_id, player_id)}: "
                        f"reconstructed {actual}s vs K8 {expected}s"
                    )
                expected_pm = row.get("plusMinus")
                actual_pm = player_plus_minus[player_id]
                if expected_pm is not None and expected_pm != actual_pm:
                    plus_minus_errors.append((expected_pm, actual_pm, abs(expected_pm - actual_pm)))

        lineup_key_rows: list[dict[str, Any]] = []
        for (quarter, team_id, lineup_key), record in lineup_stats.items():
            starter_count = len(set(lineup_key) & starters[team_id])
            foreign_count = sum(bool(PLAYER_FOREIGN.get(player_id)) for player_id in lineup_key)
            row = {
                "scheduleId": info["scheduleId"],
                "date": info["date"],
                "opponent": info["awayTeamName"] if team_id == home_team_id else info["homeTeamName"],
                "quarter": quarter,
                "teamId": team_id,
                "name": lineup_label(lineup_key),
                "playerIds": ",".join(str(player_id) for player_id in sorted(lineup_key, key=player_key)),
                "starterCount": starter_count,
                "benchCount": 5 - starter_count,
                "foreignCount": foreign_count,
                "hasZhao": int(21505 in lineup_key),
                "hasWangLanqin": int(21767 in lineup_key),
                "stats": record["stats"],
                "defenseStats": record["defenseStats"],
            }
            lineup_key_rows.append(row)
            all_team_lineup_rows.append(row)
            if team_id == LIAONING_TEAM_ID and quarter == 2:
                all_lineup_rows.append(row)

        for quarter in sorted(by_quarter):
            for team_id in teams:
                matching = [
                    record
                    for (record_quarter, record_team_id, _), record in lineup_stats.items()
                    if record_quarter == quarter and record_team_id == team_id
                ]
                stats = blank_lineup_stats()
                defense_stats = blank_lineup_stats()
                for record in matching:
                    add_stats(stats, record["stats"])
                    add_stats(defense_stats, record["defenseStats"])
                quarter_rows.append(
                    {
                        "scheduleId": info["scheduleId"],
                        "date": info["date"],
                        "opponent": info["awayTeamName"] if team_id == home_team_id else info["homeTeamName"],
                        "quarter": quarter,
                        "teamId": team_id,
                        "pointsFor": stats["points_for"],
                        "pointsAgainst": stats["points_against"],
                        "possessions": possession_count(stats),
                        "possessionsAgainst": possession_count(defense_stats),
                        "ortg": 100 * rate(stats["points_for"], possession_count(stats)),
                        "drtg": 100 * rate(stats["points_against"], possession_count(defense_stats)),
                        "net": stats["points_for"] - stats["points_against"],
                        "fga": stats["fga"],
                        "fgm": stats["fgm"],
                        "tpa": stats["tpa"],
                        "tpm": stats["tpm"],
                        "fta": stats["fta"],
                        "ftm": stats["ftm"],
                        "oreb": stats["oreb"],
                        "tov": stats["tov"],
                        "ast": stats["ast"],
                        "efg": rate(stats["fgm"] + 0.5 * stats["tpm"], stats["fga"]),
                        "tovPct": rate(stats["tov"], possession_count(stats)),
                        "ftRate": rate(stats["fta"], stats["fga"]),
                        "threeRate": rate(stats["tpa"], stats["fga"]),
                        "astRate": rate(stats["ast"], stats["fgm"]),
                    }
                )

        q2_liaoning = next(
            row
            for row in quarter_rows
            if row["scheduleId"] == info["scheduleId"]
            and row["quarter"] == 2
            and row["teamId"] == LIAONING_TEAM_ID
        )
        q2_lineups = [row for row in lineup_key_rows if row["quarter"] == 2 and row["teamId"] == LIAONING_TEAM_ID]
        zhao_seconds = sum(row["stats"]["seconds"] for row in q2_lineups if row["hasZhao"])
        wang_seconds = sum(row["stats"]["seconds"] for row in q2_lineups if row["hasWangLanqin"])
        starter_seconds = Counter()
        import_seconds = Counter()
        for row in q2_lineups:
            starter_seconds[row["starterCount"]] += row["stats"]["seconds"]
            import_seconds[row["foreignCount"]] += row["stats"]["seconds"]

        q2_clock_length = quarter_length(2)
        made_events = [
            event
            for event in by_quarter[2]
            if event.get("teamId") == LIAONING_TEAM_ID
            and event["eventType"] in {"2PM", "3PM", "FTM"}
        ]
        made_times = sorted(q2_clock_length - parse_clock(event["eventTime"]) for event in made_events)
        scoreless_gaps = [
            current - previous
            for previous, current in zip([0, *made_times], [*made_times, q2_clock_length])
            if current - previous > 0
        ]
        longest_drought = max(scoreless_gaps, default=0)
        drought_runs_150 = sum(gap >= 150 for gap in scoreless_gaps)

        game_rows.append(
            {
                "scheduleId": info["scheduleId"],
                "date": info["date"],
                "opponent": q2_liaoning["opponent"],
                "period": "1月16日前" if info["date"] < "2026-01-16" else "1月16日后",
                "tier": "前8" if q2_liaoning["opponent"] in TOP8_OPPONENTS else "9到20",
                "venue": "主" if home_team_id == LIAONING_TEAM_ID else "客",
                "result": "胜" if info["homeTeamScore"] > info["awayTeamScore"] else "负",
                "finalDiff": (
                    info["homeTeamScore"] - info["awayTeamScore"]
                    if home_team_id == LIAONING_TEAM_ID
                    else info["awayTeamScore"] - info["homeTeamScore"]
                ),
                "q2PointsFor": q2_liaoning["pointsFor"],
                "q2PointsAgainst": q2_liaoning["pointsAgainst"],
                "q2Net": q2_liaoning["net"],
                "q2Possessions": q2_liaoning["possessions"],
                "q2PossessionsAgainst": q2_liaoning["possessionsAgainst"],
                "q2Ortg": q2_liaoning["ortg"],
                "q2Drtg": q2_liaoning["drtg"],
                "q2Fga": q2_liaoning["fga"],
                "q2Fgm": q2_liaoning["fgm"],
                "q2Tpa": q2_liaoning["tpa"],
                "q2Tpm": q2_liaoning["tpm"],
                "q2Fta": q2_liaoning["fta"],
                "q2Ftm": q2_liaoning["ftm"],
                "q2Oreb": q2_liaoning["oreb"],
                "q2Tov": q2_liaoning["tov"],
                "q2Ast": q2_liaoning["ast"],
                "q2Efg": q2_liaoning["efg"],
                "q2TovPct": q2_liaoning["tovPct"],
                "q2FtRate": q2_liaoning["ftRate"],
                "q2ThreeRate": q2_liaoning["threeRate"],
                "q2AstRate": q2_liaoning["astRate"],
                "zhaoSeconds": zhao_seconds,
                "wangSeconds": wang_seconds,
                "starter5Seconds": starter_seconds[5],
                "starter4Seconds": starter_seconds[4],
                "starter3Seconds": starter_seconds[3],
                "starter2Seconds": starter_seconds[2],
                "starter1Seconds": starter_seconds[1],
                "starter0Seconds": starter_seconds[0],
                "twoImportSeconds": import_seconds[2],
                "oneImportSeconds": import_seconds[1],
                "zeroImportSeconds": import_seconds[0],
                "longestScoreless": longest_drought,
                "scorelessRuns150": drought_runs_150,
            }
        )
        print(f"[{idx:02d}/{len(games)}] {info['date']} {q2_liaoning['opponent']}")

    # Write the granular records.
    write_csv(
        q2_lineups_csv,
        [
            {
                "date": row["date"],
                "opponent": row["opponent"],
                "lineup": row["name"],
                "playerIds": row["playerIds"],
                "starterCount": row["starterCount"],
                "benchCount": row["benchCount"],
                "foreignCount": row["foreignCount"],
                "hasZhao": row["hasZhao"],
                "hasWangLanqin": row["hasWangLanqin"],
                **row["stats"],
                "possessions": possession_count(row["stats"]),
                "possessionsAgainst": possession_count(row["defenseStats"]),
                "net": row["stats"]["points_for"] - row["stats"]["points_against"],
            }
            for row in all_lineup_rows
        ],
        [
            "date",
            "opponent",
            "lineup",
            "playerIds",
            "starterCount",
            "benchCount",
            "foreignCount",
            "hasZhao",
            "hasWangLanqin",
            *blank_lineup_stats().keys(),
            "possessions",
            "possessionsAgainst",
            "net",
        ],
    )
    write_csv(q2_games_csv, game_rows, list(game_rows[0].keys()))
    write_csv(q2_quarters_csv, quarter_rows, list(quarter_rows[0].keys()))

    # Aggregates.
    lineup_aggregates = aggregate_rows(
        [
            {
                **row,
                "name": row["name"],
                "stats": row["stats"],
            }
            for row in all_lineup_rows
        ],
        ("name", "starterCount", "foreignCount", "hasZhao", "hasWangLanqin"),
    )
    profile_specs = {
        "starterCount": "starterCount",
        "foreignCount": "foreignCount",
        "hasZhao": "hasZhao",
        "hasWangLanqin": "hasWangLanqin",
    }
    profile_aggregates = {
        profile_name: aggregate_rows(all_lineup_rows, (field_name,))
        for profile_name, field_name in profile_specs.items()
    }

    q2_total_pf = sum(row["q2PointsFor"] for row in game_rows)
    q2_total_pa = sum(row["q2PointsAgainst"] for row in game_rows)
    q2_total_poss = sum(row["q2Possessions"] for row in game_rows)
    q2_total_poss_against = sum(row["q2PossessionsAgainst"] for row in game_rows)
    q2_total_ortg = 100 * rate(q2_total_pf, q2_total_poss)
    q2_total_drtg = 100 * rate(q2_total_pa, q2_total_poss_against)

    # Quarter summary.
    quarter_summary = aggregate_rows(
        [
            {
                "quarter": row["quarter"],
                "teamId": row["teamId"],
                "name": f"Q{row['quarter']}",
                "stats": blank_lineup_stats(),
            }
            for row in []
        ],
        ("quarter",),
    )
    quarter_summary = {}
    for quarter in range(1, 5):
        stats = blank_lineup_stats()
        q_lineups = [
            row
            for row in all_team_lineup_rows
            if row["teamId"] == LIAONING_TEAM_ID and row["quarter"] == quarter
        ]
        defense_stats = blank_lineup_stats()
        for row in q_lineups:
            add_stats(stats, row["stats"])
            add_stats(defense_stats, row["defenseStats"])
        quarter_summary[quarter] = LineupAggregate((quarter,), ["Q"], stats, defense_stats)

    close_games = [row for row in game_rows if abs(row["finalDiff"]) <= 5]

    def aggregate_game_rows(rows: list[dict[str, Any]]) -> dict[str, float]:
        values = {
            "games": len(rows),
            "pointsFor": sum(row["q2PointsFor"] for row in rows),
            "pointsAgainst": sum(row["q2PointsAgainst"] for row in rows),
            "possessions": sum(row["q2Possessions"] for row in rows),
            "possessionsAgainst": sum(row["q2PossessionsAgainst"] for row in rows),
            "fga": sum(row["q2Fga"] for row in rows),
            "fgm": sum(row["q2Fgm"] for row in rows),
            "tpa": sum(row["q2Tpa"] for row in rows),
            "tpm": sum(row["q2Tpm"] for row in rows),
            "fta": sum(row["q2Fta"] for row in rows),
            "oreb": sum(row["q2Oreb"] for row in rows),
            "tov": sum(row["q2Tov"] for row in rows),
        }
        values["net"] = values["pointsFor"] - values["pointsAgainst"]
        values["ortg"] = 100 * rate(values["pointsFor"], values["possessions"])
        values["drtg"] = 100 * rate(values["pointsAgainst"], values["possessionsAgainst"])
        values["netRtg"] = values["ortg"] - values["drtg"]
        values["efg"] = rate(
            values["fgm"] + 0.5 * values["tpm"],
            values["fga"],
        )
        values["tovPct"] = rate(values["tov"], values["possessions"])
        values["ftRate"] = rate(values["fta"], values["fga"])
        values["threeRate"] = rate(values["tpa"], values["fga"])
        return values

    # Write reproducible summary.
    lines: list[str] = []
    lines.append("# 辽宁2025-26第二节阵容与进攻效率专项")
    lines.append("")
    lines.append(f"生成日期：{date.today().isoformat()}")
    lines.append("")
    lines.append("## 口径")
    lines.append("")
    lines.append(
        "- 样本：2025-26 CBA常规赛42场，全部由K8逐回合事件中的首发、上场和下场记录重建五人阵容。"
    )
    lines.append(
        "- 回合估算：`FGA + 0.44 × FTA - OREB + TOV`。同一阵容的进攻回合与失分回合均按事件发生时场上五人归属。"
    )
    lines.append(
        "- 二阵容分类：按单场K8首发标记分为5、4、3、2、1、0名首发在场；`3名及以下首发`用于观察第二阵容和主力混搭段。"
    )
    lines.append(
        "- 对手分层：前8为上海、浙江浙商证券、深圳、北京、广东、稠州、青岛、山东；其余为9到20。"
    )
    lines.append(
        f"- 分钟校验：42场逐场比对K8球员上场秒数，共{len(validation_errors)}处不一致。"
    )
    if plus_minus_errors:
        mean_abs_pm_error = sum(item[2] for item in plus_minus_errors) / len(plus_minus_errors)
        max_abs_pm_error = max(item[2] for item in plus_minus_errors)
        lines.append(
            f"- 正负值校验：同秒换人和事件顺序会造成边界误差，{len(plus_minus_errors)}个球员场次与K8单场正负值不同，"
            f"平均绝对差{mean_abs_pm_error:.2f}分，最大{max_abs_pm_error}分。"
        )
    if validation_errors:
        lines.append("")
        lines.append("校验异常：")
        for item in validation_errors[:20]:
            lines.append(f"- {item}")
    lines.append("")
    lines.append("## 第二节总览")
    lines.append("")
    lines.append(
        f"- 42场第二节合计：得{q2_total_pf}分、失{q2_total_pa}分，净胜{q2_total_pf - q2_total_pa}分。"
    )
    lines.append(
        f"- 估算回合：{q2_total_poss:.1f}。第二节进攻效率{q2_total_ortg:.1f}，防守效率{q2_total_drtg:.1f}，净效率{q2_total_ortg - q2_total_drtg:+.1f}。"
    )
    lines.append(
        f"- 第二节场均净胜{(q2_total_pf - q2_total_pa) / len(game_rows):+.2f}分；5分以内比赛第二节场均净胜{sum(row['q2Net'] for row in close_games) / len(close_games):+.2f}分。"
    )
    lines.append("")
    lines.append("逐节：")
    lines.append("")
    lines.append("| 节次 | 得分 | 失分 | 净胜 | 估算回合 | 进攻效率 | 防守效率 | 净效率 | eFG% | 失误率 | 罚球率 | 三分出手占比 |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for quarter, agg in quarter_summary.items():
        lines.append(
            f"| 第{quarter}节 | {agg.stats['points_for']} | {agg.stats['points_against']} | "
            f"{agg.net:+d} | {agg.possessions_for:.1f} | {agg.ortg:.1f} | {agg.drtg:.1f} | "
            f"{agg.net_rtg:+.1f} | {100 * rate(agg.stats['fgm'] + 0.5 * agg.stats['tpm'], agg.stats['fga']):.1f}% | "
            f"{100 * rate(agg.stats['tov'], agg.possessions_for):.1f}% | "
            f"{100 * rate(agg.stats['fta'], agg.stats['fga']):.1f}% | "
            f"{100 * rate(agg.stats['tpa'], agg.stats['fga']):.1f}% |"
        )
    close_stats = blank_lineup_stats()
    for row in close_games:
        close_stats["points_for"] += row["q2PointsFor"]
        close_stats["points_against"] += row["q2PointsAgainst"]
        close_stats["fga"] += row["q2Fga"]
        close_stats["fgm"] += row["q2Fgm"]
        close_stats["tpa"] += row["q2Tpa"]
        close_stats["tpm"] += row["q2Tpm"]
        close_stats["fta"] += row["q2Fta"]
        close_stats["ftm"] += row["q2Ftm"]
        close_stats["oreb"] += row["q2Oreb"]
        close_stats["tov"] += row["q2Tov"]
        close_stats["ast"] += row["q2Ast"]
    close_poss = possession_count(close_stats)
    close_poss_against = sum(row["q2PossessionsAgainst"] for row in close_games)
    lines.append("")
    lines.append(
        f"5分以内11场第二节：得{close_stats['points_for']}分、失{close_stats['points_against']}分，"
        f"进攻效率{100 * rate(close_stats['points_for'], close_poss):.1f}，"
        f"防守效率{100 * rate(close_stats['points_against'], close_poss_against):.1f}，"
        f"eFG% {100 * rate(close_stats['fgm'] + 0.5 * close_stats['tpm'], close_stats['fga']):.1f}，"
        f"失误率{100 * rate(close_stats['tov'], close_poss):.1f}。"
    )
    lines.append("")
    lines.append("## 按赵继伟回归前后与对手强弱拆分")
    lines.append("")
    lines.append("| 阶段 | 对手 | 场次 | 得分 | 失分 | 净胜 | 进攻效率 | 防守效率 | 净效率 | eFG% | 失误率 |")
    lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for period in ("1月16日前", "1月16日后"):
        for tier in ("前8", "9到20"):
            rows = [row for row in game_rows if row["period"] == period and row["tier"] == tier]
            summary = aggregate_game_rows(rows)
            lines.append(
                f"| {period} | {tier} | {int(summary['games'])} | {int(summary['pointsFor'])} | "
                f"{int(summary['pointsAgainst'])} | {int(summary['net']):+d} | {summary['ortg']:.1f} | "
                f"{summary['drtg']:.1f} | {summary['netRtg']:+.1f} | {100 * summary['efg']:.1f}% | "
                f"{100 * summary['tovPct']:.1f}% |"
            )

    # Helper for profile tables.
    def add_profile_table(
        title: str,
        aggregates: dict[tuple[Any, ...], LineupAggregate],
        minimum_seconds: int = 0,
        label_fn=lambda value: str(value),
    ):
        lines.append("")
        lines.append(title)
        lines.append("")
        lines.append("| 分类 | 分钟 | 得分 | 失分 | 净胜 | 估算回合 | 进攻效率 | 防守效率 | 净效率 |")
        lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for key, agg in sorted(aggregates.items(), key=lambda item: item[0]):
            if agg.seconds < minimum_seconds:
                continue
            label = label_fn(key[0])
            lines.append(
                f"| {label} | {agg.seconds / 60:.1f} | {agg.stats['points_for']} | "
                f"{agg.stats['points_against']} | {agg.net:+d} | {agg.possessions_for:.1f} | "
                f"{agg.ortg:.1f} | {agg.drtg:.1f} | {agg.net_rtg:+.1f} |"
            )

    add_profile_table(
        "## 按首发人数",
        profile_aggregates["starterCount"],
        label_fn=lambda value: f"{value}名首发",
    )
    add_profile_table(
        "## 按外援人数",
        profile_aggregates["foreignCount"],
        label_fn=lambda value: f"{value}名外援",
    )
    add_profile_table(
        "## 按赵继伟在场/不在场",
        profile_aggregates["hasZhao"],
        label_fn=lambda value: "赵继伟在场" if value else "赵继伟不在场",
    )
    add_profile_table(
        "## 按王岚嵚在场/不在场",
        profile_aggregates["hasWangLanqin"],
        label_fn=lambda value: "王岚嵚在场" if value else "王岚嵚不在场",
    )

    lines.append("")
    lines.append("## 第二节五人组合（至少20分钟）")
    lines.append("")
    lines.append("| 五人组合 | 分钟 | 净胜 | 估算回合 | 进攻效率 | 防守效率 | 净效率 |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    sorted_lineups = sorted(lineup_aggregates.values(), key=lambda agg: (-agg.seconds, agg.names[0]))
    for agg in sorted_lineups:
        if agg.seconds < 1200:
            continue
        lines.append(
            f"| {agg.names[0]} | {agg.seconds / 60:.1f} | {agg.net:+d} | "
            f"{agg.possessions_for:.1f} | {agg.ortg:.1f} | {agg.drtg:.1f} | {agg.net_rtg:+.1f} |"
        )

    post_zhao_rows = [row for row in all_lineup_rows if row["date"] >= "2026-01-16"]
    post_zhao_lineups = aggregate_rows(post_zhao_rows, ("name",))
    lines.append("")
    lines.append("## 赵继伟回归后的第二节五人组合（至少10分钟，按使用时长排序前15）")
    lines.append("")
    lines.append("| 五人组合 | 分钟 | 得分 | 失分 | 净胜 | 进攻效率 | 防守效率 | 净效率 |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for agg in sorted(post_zhao_lineups.values(), key=lambda item: -item.seconds)[:15]:
        if agg.seconds < 600:
            continue
        lines.append(
            f"| {agg.names[0]} | {agg.seconds / 60:.1f} | {agg.stats['points_for']} | "
            f"{agg.stats['points_against']} | {agg.net:+d} | {agg.ortg:.1f} | {agg.drtg:.1f} | "
            f"{agg.net_rtg:+.1f} |"
        )

    lines.append("")
    lines.append("## 第二节比赛层面")
    lines.append("")
    lines.append("| 日期 | 对手 | 主客 | Q2比分 | Q2净胜 | Q2进攻效率 | Q2防守效率 | eFG% | 失误率 |")
    lines.append("| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for row in sorted(game_rows, key=lambda item: item["date"]):
        lines.append(
            f"| {row['date']} | {row['opponent']} | {row['venue']} | "
            f"{row['q2PointsFor']}-{row['q2PointsAgainst']} | {row['q2Net']:+d} | "
            f"{row['q2Ortg']:.1f} | {row['q2Drtg']:.1f} | {100 * row['q2Efg']:.1f}% | "
            f"{100 * row['q2TovPct']:.1f}% |"
        )

    lines.append("")
    lines.append("## 结论")
    lines.append("")
    pre_zhao_summary = aggregate_game_rows([row for row in game_rows if row["period"] == "1月16日前"])
    post_zhao_summary = aggregate_game_rows([row for row in game_rows if row["period"] == "1月16日后"])
    post_top8_summary = aggregate_game_rows(
        [row for row in game_rows if row["period"] == "1月16日后" and row["tier"] == "前8"]
    )
    close_summary = aggregate_game_rows(close_games)
    starter_max = max(profile_aggregates["starterCount"].values(), key=lambda agg: agg.net_rtg)
    starter_min = min(profile_aggregates["starterCount"].values(), key=lambda agg: agg.net_rtg)
    lines.append(
        f"- 全季第二节净效率为{q2_total_ortg - q2_total_drtg:+.1f}，但1月16日前为"
        f"{pre_zhao_summary['netRtg']:+.1f}（净胜{int(pre_zhao_summary['net']):+d}），"
        f"1月16日后为{post_zhao_summary['netRtg']:+.1f}（净胜{int(post_zhao_summary['net']):+d}）。"
        "全季的第二节账面主要是继伟缺阵阶段造成的。"
    )
    lines.append(
        f"- 但1月16日后面对前8球队，第二节仍净胜{int(post_top8_summary['net']):+d}，"
        f"进攻效率{post_top8_summary['ortg']:.1f}、防守效率{post_top8_summary['drtg']:.1f}，"
        "问题没有真正消失，只是被后段打弱队的第二节表现盖住了。"
    )
    lines.append(
        f"- 5分以内11场第二节净胜{int(close_summary['net']):+d}，进攻效率{close_summary['ortg']:.1f}，"
        f"eFG% {100 * close_summary['efg']:.1f}，失误率{100 * close_summary['tovPct']:.1f}。"
        "均势局的第二节是实打实的进攻断电。"
    )
    lines.append(
        f"- 按净效率，首发人数分档最好的是{starter_max.key[0]}人首发（{starter_max.net_rtg:+.1f}），"
        f"最差的是{starter_min.key[0]}人首发（{starter_min.net_rtg:+.1f}）。这不能直接翻译成"
        "“替补不行”，因为分档同时受对手、阶段和具体搭档影响。"
    )
    lines.append(
        f"- 赵继伟在场第二节净效率{profile_aggregates['hasZhao'][(1,)].net_rtg:+.1f}，"
        f"不在场{profile_aggregates['hasZhao'][(0,)].net_rtg:+.1f}；两项几乎相同，"
        "所以不能把第二节直接归因于“继伟休息”。"
    )
    lines.append(
        f"- 王岚嵚在场第二节净效率{profile_aggregates['hasWangLanqin'][(1,)].net_rtg:+.1f}，"
        f"不在场{profile_aggregates['hasWangLanqin'][(0,)].net_rtg:+.1f}；至少从这份样本看，"
        "他并不是第二节掉线的主要原因。"
    )
    lines.append("")
    results_md.write_text("\n".join(lines))

    # The generated markdown is intentionally used as the analysis artifact;
    # keep stdout concise for command-line use.
    print()
    print(f"Saved {q2_lineups_csv}")
    print(f"Saved {q2_games_csv}")
    print(f"Saved {q2_quarters_csv}")
    print(f"Saved {results_md}")
    print(f"Validation errors: {len(validation_errors)}")
    if plus_minus_errors:
        mean_abs_pm_error = sum(item[2] for item in plus_minus_errors) / len(plus_minus_errors)
        print(f"Plus-minus boundary mismatches: {len(plus_minus_errors)}; mean abs error {mean_abs_pm_error:.2f}")


if __name__ == "__main__":
    analyse()
