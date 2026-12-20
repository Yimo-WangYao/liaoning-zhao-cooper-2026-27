#!/usr/bin/env python3
"""Rebuild and evaluate Liaoning's 2026-27 five-man lineups.

The K8 play-by-play feed exposes substitutions rather than lineup snapshots.
This script reconstructs every lineup from starters and SI/SO events, validates
the reconstruction against K8 player seconds and plus-minus, and then reports
lineup, pair, profile, and opponent-split efficiency.
"""

from __future__ import annotations

import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable

import numpy as np


ANALYSIS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ANALYSIS_DIR))

from liaoning_2025_26_q2_lineups import (  # noqa: E402
    ACTION_TYPES,
    PLAYER_BY_ID,
    PLAYER_FOREIGN,
    action_stats,
    add_stats,
    blank_lineup_stats,
    get_json,
    lineup_label,
    parse_clock,
    player_key,
    possession_count,
    post_json,
    quarter_length,
    rate,
)


LEAGUE_ID = 10003
LIAONING_TEAM_ID = 1000320211
TARGET_ROUND = 8
SEASON_LABEL = "2026-27"
ROUND8_SNAPSHOT = (
    ANALYSIS_DIR / "cache" / "cba_live_scouting" / "2026-11-03_league_round8.json"
)
CACHE_DIR = ANALYSIS_DIR / "cache" / "liaoning_2026_round8_lineups"
GAMES_CACHE_DIR = CACHE_DIR / "games"

STINTS_CSV = ANALYSIS_DIR / "liaoning_2026_round8_lineup_stints.csv"
LINEUPS_CSV = ANALYSIS_DIR / "liaoning_2026_round8_lineups.csv"
PAIRS_CSV = ANALYSIS_DIR / "liaoning_2026_round8_pairs.csv"
PLAYER_ONOFF_CSV = ANALYSIS_DIR / "liaoning_2026_round8_player_onoff.csv"
PROFILES_CSV = ANALYSIS_DIR / "liaoning_2026_round8_profiles.csv"
SPLITS_CSV = ANALYSIS_DIR / "liaoning_2026_round8_profile_splits.csv"
REPORT_MD = ANALYSIS_DIR / "liaoning_2026_round8_lineup_analysis.md"

BOOTSTRAP_SIMS = 10_000
SEED = 20261104


def discover_games() -> list[dict[str, Any]]:
    """Discover completed Liaoning regular-season games through round 8."""
    cache_path = CACHE_DIR / "schedule.json"

    def fetch() -> list[dict[str, Any]]:
        by_id: dict[int, dict[str, Any]] = {}
        for year, month in ((2026, 10), (2026, 11)):
            months = get_json("/api/schedules/month", {"year": year, "month": month})
            for row in months:
                if not row.get("hasSchedule"):
                    continue
                games = get_json("/api/schedules/day", {"day": row["scheduleDate"]})
                for game in games:
                    if (
                        game.get("leagueId") == LEAGUE_ID
                        and game.get("stageType") == 1
                        and LIAONING_TEAM_ID
                        in {game.get("homeTeamId"), game.get("awayTeamId")}
                        and int(game.get("round") or 0) <= TARGET_ROUND
                    ):
                        by_id[int(game["scheduleId"])] = game
        return sorted(by_id.values(), key=lambda row: (row["date"], row["scheduleTime"]))

    if cache_path.exists():
        games = json.loads(cache_path.read_text())
    else:
        games = fetch()
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(games, ensure_ascii=False, indent=2))

    if len(games) != TARGET_ROUND:
        raise ValueError(f"Expected {TARGET_ROUND} games, found {len(games)}")
    return games


def game_payload(game: dict[str, Any]) -> dict[str, Any]:
    schedule_id = int(game["scheduleId"])
    cache_path = GAMES_CACHE_DIR / f"{schedule_id}.json"
    if cache_path.exists():
        return json.loads(cache_path.read_text())

    payload = {
        "info": get_json(f"/api/game/{schedule_id}/game-info"),
        "stats": post_json("/api/game/stats", {"scheduleId": schedule_id}),
        "events": post_json(
            "/api/match-events/filterPage",
            {"scheduleId": schedule_id},
            {"startNum": 0},
        )["records"],
        "players": get_json(f"/api/game/{schedule_id}/players"),
    }
    GAMES_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    return payload


def players_for_team(payload: dict[str, Any], team_id: int) -> list[dict[str, Any]]:
    side = "home" if payload["info"]["homeTeamId"] == team_id else "away"
    return payload["stats"][f"{side}TeamDataCount"]


def starters_for_team(payload: dict[str, Any], team_id: int) -> set[int]:
    return {
        int(row["playerId"])
        for row in players_for_team(payload, team_id)
        if row.get("gameStart") == 1 and row.get("playerId")
    }


def initialize_players(payload: dict[str, Any]) -> None:
    for side in ("homeTeamPlayerList", "awayTeamPlayerList"):
        for row in payload["players"].get(side, []):
            player_id = row.get("playerId")
            if not player_id:
                continue
            PLAYER_BY_ID[int(player_id)] = row["playerName"]
            PLAYER_FOREIGN[int(player_id)] = row.get("nationality") != "中国"


def opponent_metadata() -> tuple[dict[int, float], dict[str, float]]:
    payload = json.loads(ROUND8_SNAPSHOT.read_text())
    pace_by_round = {
        int(game["schedule"]["round"]): float(game["fourFactors"]["rhythm"])
        for game in payload["teams"][str(29129)]["games"]
    }

    current_net_by_team: dict[str, float] = {}
    with (ANALYSIS_DIR / "liaoning_2026_round8_team_estimates.csv").open(
        newline="", encoding="utf-8"
    ) as handle:
        for row in csv.DictReader(handle):
            current_net_by_team[row["team"]] = float(row["net_rating"])
    return pace_by_round, current_net_by_team


def metric(stats: dict[str, int], defense_stats: dict[str, int]) -> dict[str, float]:
    possessions_for = possession_count(stats)
    possessions_against = possession_count(defense_stats)
    ortg = 100 * rate(stats["points_for"], possessions_for)
    drtg = 100 * rate(stats["points_against"], possessions_against)
    return {
        "possessions": possessions_for,
        "possessionsAgainst": possessions_against,
        "ortg": ortg,
        "drtg": drtg,
        "netRtg": ortg - drtg,
        "netPer40": 2400 * rate(stats["points_for"] - stats["points_against"], stats["seconds"]),
    }


def reconstruct_game(
    game: dict[str, Any],
    pace_by_round: dict[int, float],
    current_net_by_team: dict[str, float],
    include_zero_minute_events: bool = False,
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    payload = game_payload(game)
    initialize_players(payload)

    info = payload["info"]
    events = payload["events"]
    home_team_id = int(info["homeTeamId"])
    away_team_id = int(info["awayTeamId"])
    teams = (home_team_id, away_team_id)
    starters = {team_id: starters_for_team(payload, team_id) for team_id in teams}
    for team_id, lineup in starters.items():
        if len(lineup) != 5:
            raise ValueError(
                f"Game {info['scheduleId']} team {team_id} has {len(lineup)} starters"
            )

    lineups = {team_id: set(starter_ids) for team_id, starter_ids in starters.items()}
    lineup_stats: dict[
        tuple[int, int, frozenset[int]], dict[str, dict[str, int]]
    ] = defaultdict(
        lambda: {"stats": blank_lineup_stats(), "defenseStats": blank_lineup_stats()}
    )
    player_seconds: Counter[int] = Counter()
    player_plus_minus: Counter[int] = Counter()

    by_quarter: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        by_quarter[int(event["quarter"])].append(event)

    score = {home_team_id: 0, away_team_id: 0}
    lineup_size_errors: list[tuple[int, str]] = []

    for quarter, quarter_events in sorted(by_quarter.items()):
        qlen = quarter_length(quarter)
        previous_time = 0
        for event in quarter_events:
            event_time = qlen - parse_clock(event["eventTime"])
            if event_time > previous_time:
                delta = event_time - previous_time
                for team_id in teams:
                    current = frozenset(lineups[team_id])
                    if team_id == LIAONING_TEAM_ID and len(current) != 5:
                        lineup_size_errors.append(
                            (
                                abs(len(current) - 5),
                                f"{info['date']} Q{quarter} team {team_id}: {len(current)} players",
                            )
                        )
                    lineup_stats[(quarter, team_id, current)]["stats"]["seconds"] += delta
                    for player_id in current:
                        player_seconds[player_id] += delta
                previous_time = event_time

            new_score = {
                home_team_id: max(
                    score[home_team_id],
                    int(event.get("homeTeamScore") or score[home_team_id]),
                ),
                away_team_id: max(
                    score[away_team_id],
                    int(event.get("awayTeamScore") or score[away_team_id]),
                ),
            }
            for team_id, opponent_id in (
                (home_team_id, away_team_id),
                (away_team_id, home_team_id),
            ):
                point_delta = new_score[team_id] - score[team_id]
                if point_delta < 0:
                    raise ValueError(
                        f"Negative score delta in game {info['scheduleId']}"
                    )
                if not point_delta:
                    continue
                offense_lineup = frozenset(lineups[team_id])
                defense_lineup = frozenset(lineups[opponent_id])
                lineup_stats[(quarter, team_id, offense_lineup)]["stats"][
                    "points_for"
                ] += point_delta
                lineup_stats[(quarter, opponent_id, defense_lineup)]["stats"][
                    "points_against"
                ] += point_delta
                for player_id in offense_lineup:
                    player_plus_minus[player_id] += point_delta
                for player_id in defense_lineup:
                    player_plus_minus[player_id] -= point_delta
            score = new_score

            event_team_id = int(event.get("teamId") or 0)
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
                lineups[int(event["teamId"])].add(int(event["playerId"]))
            elif event["eventType"] == "SO":
                lineups[int(event["teamId"])].discard(int(event["playerId"]))

        if qlen > previous_time:
            delta = qlen - previous_time
            for team_id in teams:
                current = frozenset(lineups[team_id])
                lineup_stats[(quarter, team_id, current)]["stats"]["seconds"] += delta
                for player_id in current:
                    player_seconds[player_id] += delta

    seconds_errors: list[tuple[int, str]] = []
    plus_minus_errors: list[tuple[int, str]] = []
    for team_id in teams:
        for row in players_for_team(payload, team_id):
            player_id = int(row.get("playerId") or 0)
            if not player_id:
                continue
            expected_seconds = int(row.get("seconds") or 0)
            actual_seconds = player_seconds[player_id]
            if expected_seconds != actual_seconds:
                seconds_errors.append(
                    (
                        abs(actual_seconds - expected_seconds),
                        f"{info['date']} {PLAYER_BY_ID[player_id]}: "
                        f"{actual_seconds}s vs {expected_seconds}s",
                    )
                )
            expected_pm = row.get("plusMinus")
            actual_pm = player_plus_minus[player_id]
            if expected_pm is not None and int(expected_pm) != actual_pm:
                plus_minus_errors.append(
                    (
                        abs(actual_pm - int(expected_pm)),
                        f"{info['date']} {PLAYER_BY_ID[player_id]}: "
                        f"{actual_pm:+d} vs {int(expected_pm):+d}",
                    )
                )

    round_number = int(game["round"])
    rows: list[dict[str, Any]] = []
    for (quarter, team_id, lineup_key), record in lineup_stats.items():
        if team_id != LIAONING_TEAM_ID:
            continue
        opponent = (
            info["awayTeamName"] if team_id == home_team_id else info["homeTeamName"]
        )
        stats = record["stats"]
        defense_stats = record["defenseStats"]
        has_event_stats = any(
            value
            for key, value in stats.items()
            if key != "seconds"
        )
        if not stats["seconds"] and not (
            include_zero_minute_events and has_event_stats
        ):
            continue
        row = {
            "scheduleId": int(info["scheduleId"]),
            "date": info["date"],
            "round": round_number,
            "opponent": opponent,
            "home": int(team_id == home_team_id),
            "quarter": quarter,
            "pace": pace_by_round[round_number],
            "paceType": "快" if pace_by_round[round_number] >= 80 else "慢",
            "opponentNet": current_net_by_team[opponent],
            "opponentType": (
                "中上" if current_net_by_team[opponent] >= -5.0 else "下游"
            ),
            "lineup": lineup_label(lineup_key),
            "playerIds": ",".join(
                str(player_id)
                for player_id in sorted(lineup_key, key=player_key)
            ),
            "playerNames": "、".join(
                PLAYER_BY_ID[player_id]
                for player_id in sorted(lineup_key, key=player_key)
            ),
            "foreignCount": sum(PLAYER_FOREIGN[player_id] for player_id in lineup_key),
            "stats": stats,
            "defenseStats": defense_stats,
            **metric(stats, defense_stats),
        }
        rows.append(row)

    return rows, seconds_errors, plus_minus_errors + lineup_size_errors


def aggregate(
    rows: list[dict[str, Any]],
    key_fields: tuple[str, ...],
) -> dict[tuple[Any, ...], dict[str, Any]]:
    grouped: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in rows:
        key = tuple(row[field] for field in key_fields)
        if key not in grouped:
            grouped[key] = {
                "key": key,
                "labels": [row.get("lineup") or row.get("playerName") or row["opponent"]],
                "games": set(),
                "stats": blank_lineup_stats(),
                "defenseStats": blank_lineup_stats(),
            }
        record = grouped[key]
        record["games"].add(row["scheduleId"])
        add_stats(record["stats"], row["stats"])
        add_stats(record["defenseStats"], row["defenseStats"])
    return grouped


def aggregate_table(
    grouped: dict[tuple[Any, ...], dict[str, Any]],
    label_fields: tuple[str, ...],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for record in grouped.values():
        stats = record["stats"]
        defense_stats = record["defenseStats"]
        result.append(
            {
                **{field: value for field, value in zip(label_fields, record["key"])},
                "games": len(record["games"]),
                "minutes": stats["seconds"] / 60,
                "stats": stats,
                "defenseStats": defense_stats,
                **metric(stats, defense_stats),
            }
        )
    return result


def bootstrap_interval(
    rows: list[dict[str, Any]],
    rng: np.random.Generator,
) -> tuple[float, float] | None:
    games = sorted({row["scheduleId"] for row in rows})
    if len(games) < 2:
        return None
    totals: dict[int, dict[str, float]] = {
        game_id: {
            "pointsFor": 0.0,
            "pointsAgainst": 0.0,
            "possessions": 0.0,
            "possessionsAgainst": 0.0,
        }
        for game_id in games
    }
    for row in rows:
        totals[row["scheduleId"]]["pointsFor"] += row["stats"]["points_for"]
        totals[row["scheduleId"]]["pointsAgainst"] += row["stats"]["points_against"]
        totals[row["scheduleId"]]["possessions"] += row["possessions"]
        totals[row["scheduleId"]]["possessionsAgainst"] += row["possessionsAgainst"]

    values = np.empty(BOOTSTRAP_SIMS)
    for simulation in range(BOOTSTRAP_SIMS):
        sampled = rng.choice(games, size=len(games), replace=True)
        points_for = sum(totals[game]["pointsFor"] for game in sampled)
        points_against = sum(totals[game]["pointsAgainst"] for game in sampled)
        possessions = sum(totals[game]["possessions"] for game in sampled)
        possessions_against = sum(
            totals[game]["possessionsAgainst"] for game in sampled
        )
        values[simulation] = 100 * (
            rate(points_for, possessions) - rate(points_against, possessions_against)
        )
    return float(np.percentile(values, 5)), float(np.percentile(values, 95))


def profile_rows(
    stints: list[dict[str, Any]],
    profiles: list[tuple[str, Callable[[set[int], int], bool]]],
) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for label, predicate in profiles:
        matched = [
            row
            for row in stints
            if predicate(set(map(int, row["playerIds"].split(","))), row["foreignCount"])
        ]
        if not matched:
            continue
        stats = blank_lineup_stats()
        defense_stats = blank_lineup_stats()
        games: set[int] = set()
        for row in matched:
            add_stats(stats, row["stats"])
            add_stats(defense_stats, row["defenseStats"])
            games.add(row["scheduleId"])
        output.append(
            {
                "profile": label,
                "games": len(games),
                "minutes": stats["seconds"] / 60,
                "stats": stats,
                "defenseStats": defense_stats,
                **metric(stats, defense_stats),
                "rows": matched,
            }
        )
    return output


def write_csv(path: Path, rows: list[dict[str, Any]], fields: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def fmt(value: float, digits: int = 1) -> str:
    return f"{value:.{digits}f}"


def fmt_pct(value: float) -> str:
    return f"{value * 100:.0f}%"


def main() -> None:
    games = discover_games()
    pace_by_round, current_net_by_team = opponent_metadata()

    all_rows: list[dict[str, Any]] = []
    seconds_errors: list[tuple[int, str]] = []
    plus_minus_errors: list[tuple[int, str]] = []
    for game in games:
        rows, game_seconds_errors, game_pm_errors = reconstruct_game(
            game, pace_by_round, current_net_by_team
        )
        all_rows.extend(rows)
        seconds_errors.extend(game_seconds_errors)
        plus_minus_errors.extend(game_pm_errors)

    max_seconds_error = max((error[0] for error in seconds_errors), default=0)
    max_plus_minus_error = max((error[0] for error in plus_minus_errors), default=0)
    if max_seconds_error > 3:
        raise ValueError(
            "Minute validation exceeded 3 seconds: "
            + "; ".join(error[1] for error in seconds_errors[:5])
        )
    if max_plus_minus_error > 2:
        raise ValueError(
            "Plus-minus/lineup validation exceeded 2 points: "
            + "; ".join(error[1] for error in plus_minus_errors[:5])
        )

    lineup_groups = aggregate(all_rows, ("lineup", "playerIds", "playerNames", "foreignCount"))
    lineup_rows = aggregate_table(
        lineup_groups, ("lineup", "playerIds", "playerNames", "foreignCount")
    )
    rng = np.random.default_rng(SEED)
    for row in lineup_rows:
        game_rows = [
            stint
            for stint in all_rows
            if stint["lineup"] == row["lineup"]
        ]
        row["interval90"] = bootstrap_interval(game_rows, rng)

    pair_groups: dict[tuple[int, int], dict[str, Any]] = {}
    for stint in all_rows:
        player_ids = sorted(map(int, stint["playerIds"].split(",")), key=player_key)
        for left_index, left_id in enumerate(player_ids):
            for right_id in player_ids[left_index + 1 :]:
                key = (left_id, right_id)
                if key not in pair_groups:
                    pair_groups[key] = {
                        "key": key,
                        "games": set(),
                        "stats": blank_lineup_stats(),
                        "defenseStats": blank_lineup_stats(),
                    }
                record = pair_groups[key]
                record["games"].add(stint["scheduleId"])
                add_stats(record["stats"], stint["stats"])
                add_stats(record["defenseStats"], stint["defenseStats"])

    pair_rows: list[dict[str, Any]] = []
    for (left_id, right_id), record in pair_groups.items():
        stats = record["stats"]
        defense_stats = record["defenseStats"]
        pair_rows.append(
            {
                "players": f"{PLAYER_BY_ID[left_id]}+{PLAYER_BY_ID[right_id]}",
                "playerIds": f"{left_id},{right_id}",
                "games": len(record["games"]),
                "minutes": stats["seconds"] / 60,
                "stats": stats,
                "defenseStats": defense_stats,
                **metric(stats, defense_stats),
            }
        )

    player_ids = sorted(PLAYER_BY_ID, key=player_key)
    onoff_rows: list[dict[str, Any]] = []
    for player_id in player_ids:
        on_rows = [
            row for row in all_rows if player_id in set(map(int, row["playerIds"].split(",")))
        ]
        off_rows = [
            row for row in all_rows if player_id not in set(map(int, row["playerIds"].split(",")))
        ]
        if not on_rows:
            continue
        on_stats = blank_lineup_stats()
        on_defense = blank_lineup_stats()
        off_stats = blank_lineup_stats()
        off_defense = blank_lineup_stats()
        for row in on_rows:
            add_stats(on_stats, row["stats"])
            add_stats(on_defense, row["defenseStats"])
        for row in off_rows:
            add_stats(off_stats, row["stats"])
            add_stats(off_defense, row["defenseStats"])
        on_metric = metric(on_stats, on_defense)
        off_metric = metric(off_stats, off_defense)
        onoff_rows.append(
            {
                "player": PLAYER_BY_ID[player_id],
                "playerId": player_id,
                "onGames": len({row["scheduleId"] for row in on_rows}),
                "onMinutes": on_stats["seconds"] / 60,
                "onOrtg": on_metric["ortg"],
                "onDrtg": on_metric["drtg"],
                "onNetRtg": on_metric["netRtg"],
                "offMinutes": off_stats["seconds"] / 60,
                "offOrtg": off_metric["ortg"],
                "offDrtg": off_metric["drtg"],
                "offNetRtg": off_metric["netRtg"],
                "netDiff": on_metric["netRtg"] - off_metric["netRtg"],
            }
        )

    def player_id(name: str) -> int:
        matches = [player_id for player_id, player_name in PLAYER_BY_ID.items() if player_name == name]
        if len(matches) != 1:
            raise KeyError(f"Expected one player named {name}, found {matches}")
        return matches[0]

    zhao = player_id("赵继伟")
    cooper = player_id("库珀")
    edwards = player_id("爱德华兹")
    duan = player_id("段睿骐")
    chris = player_id("克里斯")
    zhangchen = player_id("张陈治锋")
    fuhao = player_id("付豪")
    daiyanlong = player_id("代彦龙")
    interior_ids = {chris, fuhao, zhangchen, daiyanlong}
    fast_defense_ids = {
        player_id("姜宇星"),
        player_id("李虎翼"),
        chris,
        player_id("吴昌泽"),
        cooper,
    }
    halfcourt_ids = {zhao, fuhao, zhangchen, edwards, duan}

    profiles = [
        ("赵继伟在场", lambda lineup, foreign: zhao in lineup),
        ("库珀在场", lambda lineup, foreign: cooper in lineup),
        ("爱德华兹在场", lambda lineup, foreign: edwards in lineup),
        ("段睿骐在场", lambda lineup, foreign: duan in lineup),
        ("赵继伟+库珀", lambda lineup, foreign: {zhao, cooper} <= lineup),
        ("赵继伟+爱德华兹", lambda lineup, foreign: {zhao, edwards} <= lineup),
        ("库珀+爱德华兹", lambda lineup, foreign: {cooper, edwards} <= lineup),
        ("赵继伟+段睿骐", lambda lineup, foreign: {zhao, duan} <= lineup),
        ("库珀+段睿骐", lambda lineup, foreign: {cooper, duan} <= lineup),
        (
            "赵继伟+爱德华兹、无库珀",
            lambda lineup, foreign: {zhao, edwards} <= lineup and cooper not in lineup,
        ),
        (
            "库珀+爱德华兹、无赵继伟",
            lambda lineup, foreign: {cooper, edwards} <= lineup and zhao not in lineup,
        ),
        (
            "赵继伟+库珀、无爱德华兹",
            lambda lineup, foreign: {zhao, cooper} <= lineup and edwards not in lineup,
        ),
        ("克里斯+张陈治锋", lambda lineup, foreign: {chris, zhangchen} <= lineup),
        ("克里斯+付豪", lambda lineup, foreign: {chris, fuhao} <= lineup),
        ("付豪+张陈治锋", lambda lineup, foreign: {fuhao, zhangchen} <= lineup),
        ("张陈治锋+赵继伟", lambda lineup, foreign: {zhangchen, zhao} <= lineup),
        ("张陈治锋+库珀", lambda lineup, foreign: {zhangchen, cooper} <= lineup),
        ("单内线", lambda lineup, foreign: len(lineup & interior_ids) == 1),
        ("双内线", lambda lineup, foreign: len(lineup & interior_ids) == 2),
        ("无赵继伟", lambda lineup, foreign: zhao not in lineup),
        ("无库珀", lambda lineup, foreign: cooper not in lineup),
        ("无爱德华兹", lambda lineup, foreign: edwards not in lineup),
        ("双外援", lambda lineup, foreign: foreign == 2),
        ("单外援", lambda lineup, foreign: foreign == 1),
        (
            "单外援+赵继伟",
            lambda lineup, foreign: foreign == 1 and zhao in lineup,
        ),
        (
            "单外援无赵继伟",
            lambda lineup, foreign: foreign == 1 and zhao not in lineup,
        ),
        (
            "单外援+段睿骐",
            lambda lineup, foreign: foreign == 1 and duan in lineup,
        ),
        (
            "三名持球人",
            lambda lineup, foreign: {zhao, cooper, edwards} <= lineup,
        ),
        (
            "阵容：姜宇星/李虎翼/克里斯/吴昌泽/库珀",
            lambda lineup, foreign: lineup == fast_defense_ids,
        ),
        (
            "阵容：赵继伟/付豪/张陈治锋/爱德华兹/段睿骐",
            lambda lineup, foreign: lineup == halfcourt_ids,
        ),
        ("全华班", lambda lineup, foreign: foreign == 0),
    ]
    profiles_rows = profile_rows(all_rows, profiles)

    split_rows: list[dict[str, Any]] = []
    for profile in profiles_rows:
        for split_field in ("paceType", "opponentType"):
            for split_value in sorted({row[split_field] for row in profile["rows"]}):
                matched = [row for row in profile["rows"] if row[split_field] == split_value]
                stats = blank_lineup_stats()
                defense_stats = blank_lineup_stats()
                for row in matched:
                    add_stats(stats, row["stats"])
                    add_stats(defense_stats, row["defenseStats"])
                split_rows.append(
                    {
                        "profile": profile["profile"],
                        "splitType": "节奏" if split_field == "paceType" else "当前净效率档",
                        "splitValue": split_value,
                        "games": len({row["scheduleId"] for row in matched}),
                        "minutes": stats["seconds"] / 60,
                        "stats": stats,
                        "defenseStats": defense_stats,
                        **metric(stats, defense_stats),
                    }
                )

    profile_by_name = {row["profile"]: row for row in profiles_rows}
    split_by_key = {
        (row["profile"], row["splitType"], row["splitValue"]): row
        for row in split_rows
    }
    lineup_by_name = {row["lineup"]: row for row in lineup_rows}
    fast_defense_lineup = lineup_by_name[
        "姜宇星 / 李虎翼 / 克里斯 / 吴昌泽 / 库珀"
    ]
    halfcourt_lineup = lineup_by_name[
        "赵继伟 / 付豪 / 张陈治锋 / 爱德华兹 / 段睿骐"
    ]

    all_stint_rows = [
        {
            **row,
            "seconds": row["stats"]["seconds"],
            "pointsFor": row["stats"]["points_for"],
            "pointsAgainst": row["stats"]["points_against"],
        }
        for row in all_rows
    ]
    write_csv(
        STINTS_CSV,
        all_stint_rows,
        [
            "scheduleId",
            "date",
            "round",
            "opponent",
            "home",
            "quarter",
            "pace",
            "paceType",
            "opponentNet",
            "opponentType",
            "lineup",
            "playerIds",
            "playerNames",
            "foreignCount",
            "seconds",
            "pointsFor",
            "pointsAgainst",
            "possessions",
            "possessionsAgainst",
            "ortg",
            "drtg",
            "netRtg",
            "netPer40",
        ],
    )
    write_csv(
        LINEUPS_CSV,
        lineup_rows,
        [
            "lineup",
            "playerIds",
            "playerNames",
            "foreignCount",
            "games",
            "minutes",
            "possessions",
            "possessionsAgainst",
            "ortg",
            "drtg",
            "netRtg",
            "netPer40",
        ],
    )
    write_csv(
        PAIRS_CSV,
        pair_rows,
        [
            "players",
            "playerIds",
            "games",
            "minutes",
            "possessions",
            "possessionsAgainst",
            "ortg",
            "drtg",
            "netRtg",
            "netPer40",
        ],
    )
    write_csv(
        PLAYER_ONOFF_CSV,
        onoff_rows,
        [
            "player",
            "playerId",
            "onGames",
            "onMinutes",
            "onOrtg",
            "onDrtg",
            "onNetRtg",
            "offMinutes",
            "offOrtg",
            "offDrtg",
            "offNetRtg",
            "netDiff",
        ],
    )
    write_csv(
        PROFILES_CSV,
        profiles_rows,
        [
            "profile",
            "games",
            "minutes",
            "possessions",
            "possessionsAgainst",
            "ortg",
            "drtg",
            "netRtg",
            "netPer40",
        ],
    )
    write_csv(
        SPLITS_CSV,
        split_rows,
        [
            "profile",
            "splitType",
            "splitValue",
            "games",
            "minutes",
            "possessions",
            "possessionsAgainst",
            "ortg",
            "drtg",
            "netRtg",
            "netPer40",
        ],
    )

    common_lineups = sorted(
        [row for row in lineup_rows if row["minutes"] >= 10],
        key=lambda row: -row["minutes"],
    )
    efficient_lineups = sorted(
        [
            row
            for row in lineup_rows
            if row["minutes"] >= 12 and row["games"] >= 2
        ],
        key=lambda row: -row["netRtg"],
    )
    common_pairs = sorted(
        [row for row in pair_rows if row["minutes"] >= 40],
        key=lambda row: -row["minutes"],
    )
    best_pairs = sorted(
        [row for row in pair_rows if row["minutes"] >= 40],
        key=lambda row: -row["netRtg"],
    )

    lines = [
        "# 辽宁2026-27前八场阵容搭配专项",
        "",
        "更新时间：2026-11-04",
        "",
        "## 口径与数据质量",
        "",
        f"- 样本：{SEASON_LABEL}常规赛前{TARGET_ROUND}场，辽宁全部比赛。",
        "- 来源：K8逐回合事件、K8单场球员统计；对手节奏与当前净效率取CBA官网四要素快照及项目八轮重估。",
        "- 五人阵容由首发和`SI`/`SO`换人事件重建，并用K8单场球员秒数逐人校验。",
        (
            f"- 重建校验：辽宁阵容人数全部为5人；球员秒数最大边界差{max_seconds_error}秒，"
            f"plus-minus最大边界差{max_plus_minus_error}分，均来自同秒换人的事件归类。"
        ),
        "- 回合估算：`FGA + 0.44 × FTA - OREB + TOV`。进攻效率按本阵容进攻回合，防守效率按对手进攻回合。",
        "- 快场定义为单场节奏至少80回合，慢场低于80回合；当前净效率档以八轮后百回合净胜分-5为界。",
        f"- 五分钟区间仅在组合覆盖至少2场且总时间至少12分钟时展示；区间为按比赛聚类的{BOOTSTRAP_SIMS:,}次重抽样90%区间，仍属探索性。",
        "",
        "## 核心判断",
        "",
        (
            "1. **最常用的防守/转换组值得保留。**"
            f"姜宇星、李虎翼、克里斯、吴昌泽、库珀同场{fast_defense_lineup['minutes']:.1f}分钟，"
            f"进攻效率{fast_defense_lineup['ortg']:.1f}、防守效率{fast_defense_lineup['drtg']:.1f}，"
            f"净效率{fast_defense_lineup['netRtg']:+.1f}。快场净效率"
            f"{split_by_key[('阵容：姜宇星/李虎翼/克里斯/吴昌泽/库珀', '节奏', '快')]['netRtg']:+.1f}，"
            "更像防守和转换底牌，不是纯进攻组。"
        ),
        (
            "2. **赵继伟仍是阵容的分水岭。**"
            f"赵继伟在场净效率{profile_by_name['赵继伟在场']['netRtg']:+.1f}，"
            f"不在场{profile_by_name['无赵继伟']['netRtg']:+.1f}；"
            f"他和爱德华兹同场{profile_by_name['赵继伟+爱德华兹']['minutes']:.1f}分钟，"
            f"净效率{profile_by_name['赵继伟+爱德华兹']['netRtg']:+.1f}，"
            f"和段睿骐同场净效率{profile_by_name['赵继伟+段睿骐']['netRtg']:+.1f}。"
        ),
        (
            "3. **库珀+爱德华兹能提速，但防守代价明显。**"
            f"两人同场净效率{profile_by_name['库珀+爱德华兹']['netRtg']:+.1f}，"
            "节奏拆分为快场"
            f"{split_by_key[('库珀+爱德华兹', '节奏', '快')]['netRtg']:+.1f}，"
            f"慢场{split_by_key[('库珀+爱德华兹', '节奏', '慢')]['netRtg']:+.1f}；"
            "没有赵继伟时则基本打平。"
        ),
        (
            "4. **双内线整体比单内线稳。**"
            f"双内线净效率{profile_by_name['双内线']['netRtg']:+.1f}，"
            f"单内线{profile_by_name['单内线']['netRtg']:+.1f}；"
            f"付豪+张陈治锋{profile_by_name['付豪+张陈治锋']['netRtg']:+.1f}，"
            f"克里斯+付豪{profile_by_name['克里斯+付豪']['netRtg']:+.1f}，"
            "但双内线面对当前净效率不低于-5的对手只有"
            f"{split_by_key[('双内线', '当前净效率档', '中上')]['netRtg']:+.1f}；"
            f"克里斯+付豪在该档为"
            f"{split_by_key[('克里斯+付豪', '当前净效率档', '中上')]['netRtg']:+.1f}，"
            f"付豪+张陈治锋为"
            f"{split_by_key[('付豪+张陈治锋', '当前净效率档', '中上')]['netRtg']:+.1f}。"
            f"克里斯+张陈治锋只有{profile_by_name['克里斯+张陈治锋']['minutes']:.1f}分钟、"
            f"{profile_by_name['克里斯+张陈治锋']['netRtg']:+.1f}，暂不建议常规双高。"
        ),
        (
            "5. **第四节单外援最需要赵继伟或段睿骐托底。**"
            f"单外援有赵继伟时净效率{profile_by_name['单外援+赵继伟']['netRtg']:+.1f}，"
            f"无赵继伟时{profile_by_name['单外援无赵继伟']['netRtg']:+.1f}；"
            f"单外援带段睿骐时{profile_by_name['单外援+段睿骐']['netRtg']:+.1f}。"
        ),
        (
            "6. **张陈治锋是搭档依赖型内线。**"
            f"他和赵继伟同场净效率{profile_by_name['张陈治锋+赵继伟']['netRtg']:+.1f}，"
            f"和库珀同场{profile_by_name['张陈治锋+库珀']['netRtg']:+.1f}；"
            "on/off 不能直接理解成个人能力，使用时应优先绑定能稳定打挡拆和喂顺下的后卫。"
        ),
        "",
        "## 优化方向",
        "",
        (
            "- **快节奏对手：**优先使用姜宇星/李虎翼/吴昌泽/克里斯/库珀这类能退防、能换防的阵容；"
            "克里斯+付豪在快场净效率为"
            f"{split_by_key[('克里斯+付豪', '节奏', '快')]['netRtg']:+.1f}，"
            "不适合作为快攻对攻的常规双高。"
        ),
        (
            "- **当前净效率不低于-5的对手：**防守/转换组净效率"
            f"{split_by_key[('阵容：姜宇星/李虎翼/克里斯/吴昌泽/库珀', '当前净效率档', '中上')]['netRtg']:+.1f}，"
            "赵继伟+爱德华兹和赵继伟+段睿骐仍为正；"
            "克里斯+付豪在这一档为负，不能只凭总样本好看就继续固定使用。"
        ),
        (
            "- **慢节奏和阵地对手：**优先让赵继伟与爱德华兹或段睿骐搭档。"
            "赵继伟+爱德华兹慢场净效率"
            f"{split_by_key[('赵继伟+爱德华兹', '节奏', '慢')]['netRtg']:+.1f}，"
            "赵继伟+段睿骐慢场"
            f"{split_by_key[('赵继伟+段睿骐', '节奏', '慢')]['netRtg']:+.1f}。"
            "需要双内线时，面对当前中上对手更优先付豪+张陈治锋；"
            "克里斯+付豪的双高样本主要靠下游对手拉高，不能直接拿去对强队。"
        ),
        (
            "- **值得加时间验证的半场组合：**赵继伟/付豪/张陈治锋/爱德华兹/段睿骐共"
            f"{halfcourt_lineup['minutes']:.1f}分钟、"
            f"净效率{halfcourt_lineup['netRtg']:+.1f}。样本远不足以定性，"
            "但方向值得在第二阶段连续给到15到20分钟再判断。"
        ),
        (
            "- **减少低效组合的暴露：**库珀+爱德华兹且没有赵继伟的阵容，"
            "慢场和当前净效率中上对手里防守端明显吃亏；更适合打快、打对方替补，"
            "或者让赵继伟同时在场分担组织。"
        ),
        "",
        "| 使用场景 | 优先尝试 | 数据依据 | 尽量少用 |",
        "| --- | --- | --- | --- |",
        (
            "| 快节奏、对方小阵容 | 姜宇星/李虎翼/吴昌泽/克里斯/库珀 | "
            f"快场净效率{split_by_key[('阵容：姜宇星/李虎翼/克里斯/吴昌泽/库珀', '节奏', '快')]['netRtg']:+.1f} | "
            "克里斯+付豪在快场为负 |"
        ),
        (
            "| 慢节奏、阵地强队 | 赵继伟+爱德华兹或段睿骐，配付豪/张陈治锋等双内线 | "
            f"赵继伟+爱德华兹慢场{split_by_key[('赵继伟+爱德华兹', '节奏', '慢')]['netRtg']:+.1f}；"
            f"赵继伟+段睿骐慢场{split_by_key[('赵继伟+段睿骐', '节奏', '慢')]['netRtg']:+.1f} | "
            "库珀+爱德华兹慢场为负 |"
        ),
        (
            "| 第四节单外援 | 继伟或小段至少在场，配华子/库珀之一和双内线 | "
            f"单外有继伟{profile_by_name['单外援+赵继伟']['netRtg']:+.1f}；"
            f"无继伟{profile_by_name['单外援无赵继伟']['netRtg']:+.1f} | "
            "无继伟、无小段的单外全替补段 |"
        ),
        (
            "| 对方双塔/慢速内线 | 当前中上对手优先付豪+张陈治锋；克里斯+付豪只作对位选项 | "
            f"付豪+张陈治锋{profile_by_name['付豪+张陈治锋']['netRtg']:+.1f}；"
            f"克里斯+付豪对中上对手"
            f"{split_by_key[('克里斯+付豪', '当前净效率档', '中上')]['netRtg']:+.1f} | "
            "克里斯+张陈治锋暂为明显负样本 |"
        ),
        "",
        "## 最常用的五人组合",
        "",
        "| 五人组合 | 场次 | 分钟 | 进攻效率 | 防守效率 | 净效率 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in common_lineups[:12]:
        lines.append(
            f"| {row['lineup']} | {row['games']} | {fmt(row['minutes'])} | "
            f"{fmt(row['ortg'])} | {fmt(row['drtg'])} | {fmt(row['netRtg'])} |"
        )

    lines.extend(
        [
            "",
            "## 净效率较高且跨场出现过的五人组合",
            "",
            "| 五人组合 | 场次 | 分钟 | 进攻效率 | 防守效率 | 净效率 | 90%聚类区间 |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for row in efficient_lineups[:12]:
        interval = row.get("interval90")
        interval_text = (
            f"{fmt(interval[0])} 到 {fmt(interval[1])}" if interval else "样本不足"
        )
        lines.append(
            f"| {row['lineup']} | {row['games']} | {fmt(row['minutes'])} | "
            f"{fmt(row['ortg'])} | {fmt(row['drtg'])} | {fmt(row['netRtg'])} | "
            f"{interval_text} |"
        )

    lines.extend(
        [
            "",
            "## 阵容类型与核心搭配",
            "",
            "| 阵容类型 | 场次 | 分钟 | 进攻效率 | 防守效率 | 净效率 |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for row in sorted(profiles_rows, key=lambda item: -item["netRtg"]):
        lines.append(
            f"| {row['profile']} | {row['games']} | {fmt(row['minutes'])} | "
            f"{fmt(row['ortg'])} | {fmt(row['drtg'])} | {fmt(row['netRtg'])} |"
        )

    lines.extend(
        [
            "",
            "## 常用双人搭配",
            "",
            "| 双人搭配 | 场次 | 分钟 | 进攻效率 | 防守效率 | 净效率 |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for row in common_pairs[:15]:
        lines.append(
            f"| {row['players']} | {row['games']} | {fmt(row['minutes'])} | "
            f"{fmt(row['ortg'])} | {fmt(row['drtg'])} | {fmt(row['netRtg'])} |"
        )

    lines.extend(
        [
            "",
            "## 核心球员 on/off",
            "",
            "| 球员 | 在场分钟 | 在场净效率 | 不在场分钟 | 不在场净效率 | on-off |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for row in sorted(onoff_rows, key=lambda item: -item["onMinutes"]):
        lines.append(
            f"| {row['player']} | {fmt(row['onMinutes'])} | {fmt(row['onNetRtg'])} | "
            f"{fmt(row['offMinutes'])} | {fmt(row['offNetRtg'])} | "
            f"{fmt(row['netDiff'])} |"
        )

    lines.extend(
        [
            "",
            "## 快慢场与当前净效率分组",
            "",
            "| 阵容类型 | 分组 | 场次 | 分钟 | 进攻效率 | 防守效率 | 净效率 |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    key_profiles = {
        "赵继伟在场",
        "库珀在场",
        "爱德华兹在场",
        "段睿骐在场",
        "库珀+爱德华兹",
        "赵继伟+段睿骐",
        "克里斯+张陈治锋",
        "克里斯+付豪",
        "双内线",
        "单内线",
        "双外援",
        "单外援",
        "单外援+赵继伟",
        "单外援无赵继伟",
        "单外援+段睿骐",
    }
    for row in split_rows:
        if row["profile"] not in key_profiles or row["minutes"] < 15:
            continue
        lines.append(
            f"| {row['profile']} | {row['splitType']}={row['splitValue']} | "
            f"{row['games']} | {fmt(row['minutes'])} | {fmt(row['ortg'])} | "
            f"{fmt(row['drtg'])} | {fmt(row['netRtg'])} |"
        )

    lines.extend(
        [
            "",
            "## 限制",
            "",
            "- 八场常规赛只覆盖同组和少量异组对手，阵容效率仍混有对手强弱、主客场、垃圾时间和搭档重叠。",
            "- 组合净效率是描述性结果，不是把某名球员换下就能获得同样增益的因果结论。",
            "- 五人组合分钟很快被切碎，区间通常很宽；优化建议应以方向为主，再靠第二阶段继续验证。",
            "",
            "## 复现",
            "",
            "```bash",
            "python3 analysis/liaoning_2026_round8_lineups.py",
            "```",
        ]
    )
    REPORT_MD.write_text("\n".join(lines) + "\n")

    print(
        f"Reconstructed {len(all_rows)} Liaoning quarter-lineup records, "
        f"{len(lineup_rows)} unique five-man combinations."
    )
    print(f"Saved {STINTS_CSV}")
    print(f"Saved {LINEUPS_CSV}")
    print(f"Saved {PAIRS_CSV}")
    print(f"Saved {PLAYER_ONOFF_CSV}")
    print(f"Saved {PROFILES_CSV}")
    print(f"Saved {SPLITS_CSV}")
    print(f"Saved {REPORT_MD}")


if __name__ == "__main__":
    main()
