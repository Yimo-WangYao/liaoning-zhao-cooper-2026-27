#!/usr/bin/env python3
"""Reconstruct Liaoning's round-15 on-court scoring and pace splits."""

from __future__ import annotations

import argparse
import csv
import json
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable


ANALYSIS_DIR = Path(__file__).resolve().parent
import sys  # noqa: E402

sys.path.insert(0, str(ANALYSIS_DIR))

import liaoning_2026_round8_lineups as lineup_model  # noqa: E402
from liaoning_2025_26_q2_lineups import (  # noqa: E402
    add_stats,
    blank_lineup_stats,
)


SNAPSHOT = (
    ANALYSIS_DIR
    / "cache"
    / "cba_live_scouting"
    / "2026-12-18_league_round15_partial.json"
)
CACHE_DIR = ANALYSIS_DIR / "cache" / "liaoning_2026_round15_lineups"
OLD_GAMES_DIR = (
    ANALYSIS_DIR / "cache" / "liaoning_2026_round8_lineups" / "games"
)
GAMES_DIR = CACHE_DIR / "games"
SCHEDULE_CACHE = CACHE_DIR / "schedule.json"
OUTPUT_CSV = ANALYSIS_DIR / "liaoning_2026_round15_player_onoff.csv"
OUTPUT_MD = ANALYSIS_DIR / "liaoning_2026_round15_onoff.md"
TARGET_ROUND = 15


def discover_games() -> list[dict[str, Any]]:
    if SCHEDULE_CACHE.exists():
        games = json.loads(SCHEDULE_CACHE.read_text())
    else:
        by_id: dict[int, dict[str, Any]] = {}
        for year, month in ((2026, 10), (2026, 11), (2026, 12)):
            months = lineup_model.get_json(
                "/api/schedules/month",
                {"year": year, "month": month},
            )
            for row in months:
                if not row.get("hasSchedule"):
                    continue
                games_for_day = lineup_model.get_json(
                    "/api/schedules/day",
                    {"day": row["scheduleDate"]},
                )
                for game in games_for_day:
                    if (
                        game.get("leagueId") == lineup_model.LEAGUE_ID
                        and game.get("stageType") == 1
                        and lineup_model.LIAONING_TEAM_ID
                        in {
                            int(game.get("homeTeamId") or 0),
                            int(game.get("awayTeamId") or 0),
                        }
                        and int(game.get("round") or 0) <= TARGET_ROUND
                    ):
                        by_id[int(game["scheduleId"])] = game
        games = sorted(
            by_id.values(),
            key=lambda row: (row["date"], row["scheduleTime"]),
        )
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        SCHEDULE_CACHE.write_text(
            json.dumps(games, ensure_ascii=False, indent=2)
        )
    if len(games) != TARGET_ROUND:
        raise ValueError(
            f"Expected {TARGET_ROUND} games, found {len(games)}"
        )
    return games


def game_payload(game: dict[str, Any]) -> dict[str, Any]:
    schedule_id = int(game["scheduleId"])
    cache_path = GAMES_DIR / f"{schedule_id}.json"
    if cache_path.exists():
        return json.loads(cache_path.read_text())
    old_path = OLD_GAMES_DIR / f"{schedule_id}.json"
    if old_path.exists():
        return json.loads(old_path.read_text())

    payload = {
        "info": lineup_model.get_json(
            f"/api/game/{schedule_id}/game-info"
        ),
        "stats": lineup_model.post_json(
            "/api/game/stats",
            {"scheduleId": schedule_id},
        ),
        "events": lineup_model.post_json(
            "/api/match-events/filterPage",
            {"scheduleId": schedule_id},
            {"startNum": 0},
        )["records"],
        "players": lineup_model.get_json(
            f"/api/game/{schedule_id}/players"
        ),
    }
    GAMES_DIR.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2)
    )
    return payload


def matchup_metadata() -> tuple[dict[int, float], dict[str, float]]:
    snapshot = json.loads(SNAPSHOT.read_text())
    liao = snapshot["teams"]["29129"]
    pace_by_round = {
        int(game["schedule"]["round"]): float(
            game["fourFactors"]["rhythm"]
        )
        for game in liao["games"]
    }
    current_net = {
        team["teamName"]: float(
            team["entirety"]["boutSubtractPoints"]
        )
        for team in snapshot["teams"].values()
    }
    return pace_by_round, current_net


def official_window_metrics(
    snapshot: dict[str, Any],
    from_round: int,
    to_round: int,
) -> dict[str, float]:
    team = snapshot["teams"]["29129"]
    games = [
        game
        for game in team["games"]
        if from_round
        <= int(game["schedule"]["round"])
        <= to_round
    ]
    points_for = sum(
        float(game["schedule"]["points"]) for game in games
    )
    points_against = sum(
        float(game["schedule"]["acrossPoints"]) for game in games
    )
    possessions_for = sum(
        float(game["schedule"]["points"])
        / (float(game["fourFactors"]["pointsHundredRound"]) / 100.0)
        for game in games
    )
    possessions_against = sum(
        float(game["schedule"]["acrossPoints"])
        / (
            float(game["fourFactors"]["otherPointsHundredRound"])
            / 100.0
        )
        for game in games
    )
    ortg = 100.0 * points_for / possessions_for
    drtg = 100.0 * points_against / possessions_against
    return {
        "games": len(games),
        "pace": statistics.mean(
            float(game["fourFactors"]["rhythm"])
            for game in games
        ),
        "ortg": ortg,
        "drtg": drtg,
        "net": ortg - drtg,
    }


def summarize(
    rows: list[dict[str, Any]],
) -> dict[str, Any]:
    stats = blank_lineup_stats()
    defense_stats = blank_lineup_stats()
    games: set[int] = set()
    for row in rows:
        add_stats(stats, row["stats"])
        add_stats(defense_stats, row["defenseStats"])
        games.add(row["scheduleId"])
    result = lineup_model.metric(stats, defense_stats)
    minutes = stats["seconds"] / 60.0
    possessions = result["possessions"]
    possessions_against = result["possessionsAgainst"]
    pace_off_40 = (
        40.0 * possessions / minutes if minutes else 0.0
    )
    pace_def_40 = (
        40.0 * possessions_against / minutes if minutes else 0.0
    )
    return {
        "games": len(games),
        "minutes": minutes,
        "possessions": possessions,
        "possessions_against": possessions_against,
        "pace_off_40": pace_off_40,
        "pace_def_40": pace_def_40,
        "pace_40": (pace_off_40 + pace_def_40) / 2.0,
        "ortg": result["ortg"],
        "drtg": result["drtg"],
        "net": result["netRtg"],
        "points_for": stats["points_for"],
        "points_against": stats["points_against"],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--from-round", type=int, default=1)
    parser.add_argument("--to-round", type=int, default=TARGET_ROUND)
    parser.add_argument("--output-csv", type=Path, default=OUTPUT_CSV)
    parser.add_argument("--output-md", type=Path, default=OUTPUT_MD)
    args = parser.parse_args()

    lineup_model.GAMES_CACHE_DIR = GAMES_DIR
    lineup_model.game_payload = game_payload

    games = [
        game
        for game in discover_games()
        if args.from_round <= int(game["round"]) <= args.to_round
    ]
    if not games:
        raise ValueError("No games in requested round window")
    pace_by_round, current_net = matchup_metadata()
    stints: list[dict[str, Any]] = []
    errors: list[tuple[int, str]] = []
    for game in games:
        game_stints, seconds_errors, pm_errors = (
            lineup_model.reconstruct_game(
                game,
                pace_by_round,
                current_net,
                include_zero_minute_events=True,
            )
        )
        stints.extend(game_stints)
        errors.extend(seconds_errors)
        errors.extend(pm_errors)

    target_errors = [
        error
        for error in errors
        if "赵继伟" in error[1] or "库珀" in error[1]
    ]
    max_target_error = max(
        (error[0] for error in target_errors),
        default=0,
    )
    if max_target_error > 2:
        raise ValueError(
            "Target-player reconstruction validation failed: "
            + "; ".join(error[1] for error in target_errors[:5])
        )

    player_ids = {
        name: player_id
        for player_id, name in lineup_model.PLAYER_BY_ID.items()
    }
    zhao_id = player_ids["赵继伟"]
    cooper_id = player_ids["库珀"]
    snapshot = json.loads(SNAPSHOT.read_text())
    team = snapshot["teams"]["29129"]
    team_entirety = team["entirety"]
    official = official_window_metrics(
        snapshot,
        args.from_round,
        args.to_round,
    )

    scenarios: list[
        tuple[str, Callable[[set[int]], bool]]
    ] = [
        ("全队", lambda players: True),
        ("赵继伟在场", lambda players: zhao_id in players),
        ("库珀在场", lambda players: cooper_id in players),
        (
            "赵继伟单独带队（库珀不在）",
            lambda players: zhao_id in players and cooper_id not in players,
        ),
        (
            "库珀单独带队（赵继伟不在）",
            lambda players: cooper_id in players and zhao_id not in players,
        ),
        (
            "赵继伟+库珀同时在场",
            lambda players: {zhao_id, cooper_id} <= players,
        ),
        (
            "两人都不在场",
            lambda players: zhao_id not in players and cooper_id not in players,
        ),
    ]

    raw_rows = []
    for label, predicate in scenarios:
        matched = [
            row
            for row in stints
            if predicate(
                set(map(int, row["playerIds"].split(",")))
            )
        ]
        summary = summarize(matched)
        raw_rows.append({"scenario": label, **summary})

    raw_team = raw_rows[0]
    official_pace = official["pace"]
    official_ortg = official["ortg"]
    official_drtg = official["drtg"]
    pace_factor = official_pace / raw_team["pace_40"]
    ortg_factor = official_ortg / raw_team["ortg"]
    drtg_factor = official_drtg / raw_team["drtg"]

    output_rows = []
    for raw in raw_rows:
        row = dict(raw)
        row["raw_pace_40"] = raw["pace_40"]
        row["raw_ortg"] = raw["ortg"]
        row["raw_drtg"] = raw["drtg"]
        row["pace_40"] = raw["pace_40"] * pace_factor
        row["ortg"] = raw["ortg"] * ortg_factor
        row["drtg"] = raw["drtg"] * drtg_factor
        row["net"] = row["ortg"] - row["drtg"]
        output_rows.append(row)

    fields = list(output_rows[0].keys())
    with args.output_csv.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(output_rows)

    window_label = (
        f"第{args.from_round}轮"
        if args.from_round == args.to_round
        else f"第{args.from_round}到{args.to_round}轮"
    )
    lines = [
        f"# 辽宁{window_label}节奏与持球核心在场拆分",
        "",
        f"样本：{window_label}，共{len(games)}场。",
        "",
        "## 该区间球队整体",
        "",
        f"- CBA官方节奏：每40分钟{official['pace']:.1f}回合。",
        f"- 百回合得分：{official['ortg']:.1f}。",
        f"- 百回合失分：{official['drtg']:.1f}。",
        f"- 净效率：{official['net']:+.1f}。",
        "",
        "## 在场拆分",
        "",
        "| 情景 | 场次 | 时间 | 节奏（每40分钟） | 百回合得分 | 百回合失分 | 净效率 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in output_rows:
        lines.append(
            f"| {row['scenario']} | {row['games']} | "
            f"{row['minutes']:.1f}分钟 | {row['pace_40']:.1f} | "
            f"{row['ortg']:.1f} | {row['drtg']:.1f} | "
            f"{row['net']:+.1f} |"
        )

    lines.extend(
        [
            "",
            "## 说明",
            "",
            "- 逐回合阵容由K8首发、换人、得分和出手事件重建；时间与官方球员出场时间逐场校验。",
        f"- 赵继伟、库珀两人的出场时间及正负值校验最大误差为{max_target_error}（时间误差按秒、正负值按分）；个别非核心球员存在同秒事件排序造成的1到4分偏差。",
        f"- 事件重建的全队原始口径为节奏{raw_team['pace_40']:.1f}、百回合得分{raw_team['ortg']:.1f}、失分{raw_team['drtg']:.1f}；已按比例校准到CBA官方的{official_pace:.1f}、{official_ortg:.1f}、{official_drtg:.1f}，不改变组间相对高低。",
            "- “单独带队”指两名控卫另一人不在场，不表示场上没有其他外援。",
            "- 单段表现会受到对手强弱、主客场和同时在场阵容影响，属于描述性拆分，不是因果结论。",
            "",
            "## 复现",
            "",
            "```bash",
            (
                "python3 analysis/liaoning_2026_round15_onoff.py "
                f"--from-round {args.from_round} "
                f"--to-round {args.to_round} "
                f"--output-csv {args.output_csv} "
                f"--output-md {args.output_md}"
            ),
            "```",
            "",
        ]
    )
    args.output_md.write_text("\n".join(lines))
    print(
        f"Reconstructed {len(games)} games, "
        f"target-player max validation error {max_target_error}"
    )
    for row in output_rows:
        print(
            f"{row['scenario']}: pace {row['pace_40']:.1f}, "
            f"ORtg {row['ortg']:.1f}, DRtg {row['drtg']:.1f}"
        )
    print(f"Wrote {args.output_csv}")
    print(f"Wrote {args.output_md}")


if __name__ == "__main__":
    main()
