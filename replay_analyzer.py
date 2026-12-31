from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import mpyq


def parse_replay_metadata(replay_path: Path) -> dict[str, Any] | None:
    """Extracts summary KPIs from a .SC2Replay archive via replay.gamemetadata.json."""
    try:
        archive = mpyq.MPQArchive(str(replay_path))
        raw = archive.read_file("replay.gamemetadata.json")
        if not raw:
            return None
        meta = json.loads(raw.decode("utf-8", errors="ignore"))
    except Exception:
        return None

    players = meta.get("Players") or []
    bot_player = next((p for p in players if p.get("PlayerID") == 1), None)
    enemy_player = next((p for p in players if p.get("PlayerID") == 2), None)
    if bot_player is None and players:
        bot_player = players[0]
        enemy_player = players[1] if len(players) > 1 else None

    return {
        "file": replay_path.name,
        "dir": str(replay_path.parent),
        "map": meta.get("Title", meta.get("MapName", "Unknown")),
        "version": meta.get("GameVersion", "Unknown"),
        "duration_s": float(meta.get("Duration", 0) or 0),
        "result": (bot_player or {}).get("Result", "Unknown"),
        "bot_race": (bot_player or {}).get("AssignedRace", "Unknown"),
        "bot_apm": float((bot_player or {}).get("APM", 0) or 0),
        "enemy_race": (enemy_player or {}).get("AssignedRace", "Unknown"),
        "enemy_apm": float((enemy_player or {}).get("APM", 0) or 0),
    }


def collect_replays(directories: list[Path]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for directory in directories:
        if not directory.exists():
            continue
        for replay_path in sorted(directory.glob("*.SC2Replay")):
            record = parse_replay_metadata(replay_path)
            if record is not None:
                records.append(record)
    return records


def summarize_replays(records: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(records)
    if total == 0:
        return {"total": 0, "wins": 0, "losses": 0, "win_rate": 0.0, "avg_duration_s": 0.0, "avg_bot_apm": 0.0, "by_matchup": {}}

    wins = sum(1 for r in records if r["result"] == "Win")
    losses = sum(1 for r in records if r["result"] == "Loss")
    avg_duration = sum(r["duration_s"] for r in records) / total
    avg_apm = sum(r["bot_apm"] for r in records) / total

    by_matchup: dict[str, dict[str, Any]] = defaultdict(lambda: {"games": 0, "wins": 0, "losses": 0, "avg_apm": 0.0, "avg_duration_s": 0.0})
    for r in records:
        key = f"{r['bot_race']} vs {r['enemy_race']}"
        entry = by_matchup[key]
        entry["games"] += 1
        entry["wins"] += int(r["result"] == "Win")
        entry["losses"] += int(r["result"] == "Loss")
        entry["avg_apm"] += r["bot_apm"]
        entry["avg_duration_s"] += r["duration_s"]

    for entry in by_matchup.values():
        games = entry["games"]
        entry["win_rate"] = (entry["wins"] / games) * 100.0 if games else 0.0
        entry["avg_apm"] /= games
        entry["avg_duration_s"] /= games

    return {
        "total": total,
        "wins": wins,
        "losses": losses,
        "win_rate": (wins / total) * 100.0,
        "avg_duration_s": avg_duration,
        "avg_bot_apm": avg_apm,
        "by_matchup": dict(sorted(by_matchup.items())),
    }


def print_report(records: list[dict[str, Any]]) -> None:
    if not records:
        print("No readable .SC2Replay files found.")
        return

    print("\n" + "=" * 96)
    print(f"{'REPLAY':<48} | {'MATCHUP':<12} | {'RESULT':<6} | {'TIME':>6} | {'APM':>6} | {'E.APM':>6}")
    print("-" * 96)
    for r in records:
        mins, secs = divmod(int(r["duration_s"]), 60)
        matchup = f"{r['bot_race'][:1]}v{r['enemy_race'][:1]}"
        print(
            f"{r['file'][:48]:<48} | {matchup:<12} | {r['result']:<6} | "
            f"{mins:02d}:{secs:02d}  | {r['bot_apm']:>6.0f} | {r['enemy_apm']:>6.0f}"
        )

    summary = summarize_replays(records)
    print("-" * 96)
    print(
        f"TOTAL: {summary['total']} games | W/L: {summary['wins']}/{summary['losses']} "
        f"({summary['win_rate']:.1f}%) | Avg Time: {summary['avg_duration_s']/60:.1f}m | "
        f"Avg Bot APM: {summary['avg_bot_apm']:.0f}"
    )
    for matchup, stats in summary["by_matchup"].items():
        print(
            f"  {matchup:<16}: {stats['wins']}W-{stats['losses']}L ({stats['win_rate']:.1f}%) | "
            f"Avg Time: {stats['avg_duration_s']/60:.1f}m | Avg APM: {stats['avg_apm']:.0f}"
        )
    print("=" * 96 + "\n")


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    dirs = [Path(p) for p in args] if args else [Path("replays"), Path("bot/replays")]
    records = collect_replays(dirs)
    print_report(records)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
