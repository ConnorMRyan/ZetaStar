from __future__ import annotations

import os
import zlib
from datetime import datetime
from pathlib import Path

os.environ.setdefault("SC2PATH", r"Z:\Blizzard\StarCraft II")

from sc2 import maps
from sc2.data import Difficulty, Race
from sc2.main import run_game
from sc2.player import Bot, Computer

from bot.alphastar_wannabe import AlphaStarWannabe


def run_ladder_regression_matrix(
    maps_list: list[str] | None = None,
    races: list[Race] | None = None,
    difficulties: list[Difficulty] | None = None,
):
    """Runs a ladder regression benchmark matrix across multiple maps, races, and difficulties."""
    if maps_list is None:
        maps_list = [
            "AbyssalReefLE",
            "BelShirVestigeLE",
            "CactusValleyLE",
            "HonorgroundsLE",
            "NewkirkPrecinctTE",
            "PaladinoTerminalLE",
            "ProximaStationLE",
        ]
    if races is None:
        races = [Race.Terran, Race.Zerg, Race.Protoss]
    if difficulties is None:
        difficulties = [Difficulty.VeryHard, Difficulty.CheatMoney, Difficulty.CheatVision]

    replays_dir = Path("replays")
    replays_dir.mkdir(exist_ok=True)
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")

    results = []
    print("\n" + "=" * 80)
    print("STARTING LADDER REGRESSION MATRIX BENCHMARK")
    print(f"Maps: {maps_list} | Races: {[r.name for r in races]} | Difficulties: {[d.name for d in difficulties]}")
    print("=" * 80 + "\n")

    for map_name in maps_list:
        for enemy_race in races:
            for diff in difficulties:
                print(f"\n--- Testing on {map_name} vs {enemy_race.name} ({diff.name}) ---")
                bot = AlphaStarWannabe()
                random_seed = zlib.crc32(f"{map_name}|{enemy_race.name}|{diff.name}".encode("utf-8")) & 0x7FFFFFFF
                replay_file = str(
                    replays_dir
                    / f"Regression_{run_id}_{map_name}_{enemy_race.name}_{diff.name}_seed{random_seed}.SC2Replay"
                )

                actual_map_name = map_name
                effective_map_key = map_name
                try:
                    map_obj = maps.get(map_name)
                except Exception as e:
                    print(f"Map {map_name} not available or failed to load: {e}. Falling back to HonorgroundsLE.")
                    try:
                        map_obj = maps.get("HonorgroundsLE")
                        effective_map_key = "HonorgroundsLE"
                        actual_map_name = "HonorgroundsLE (Fallback)"
                    except Exception as fallback_error:
                        print(f"Fallback map HonorgroundsLE is also unavailable: {fallback_error}")
                        map_obj = None
                        actual_map_name = f"{map_name} (Unavailable)"

                if effective_map_key != map_name:
                    random_seed = (
                        zlib.crc32(f"{effective_map_key}|{enemy_race.name}|{diff.name}".encode("utf-8"))
                        & 0x7FFFFFFF
                    )
                    replay_file = str(
                        replays_dir
                        / f"Regression_{run_id}_{effective_map_key}_{enemy_race.name}_{diff.name}_seed{random_seed}.SC2Replay"
                    )

                if map_obj is None:
                    result = "Error"
                else:
                    try:
                        result = run_game(
                            map_obj,
                            [
                                Bot(Race.Protoss, bot),
                                Computer(enemy_race, diff),
                            ],
                            realtime=False,
                            save_replay_as=replay_file,
                            random_seed=random_seed,
                        )
                    except Exception as ex:
                        print(f"Game run encountered exception: {ex}")
                        result = "Error"

                nat_time = (
                    f"{bot.scout_manager.enemy_natural_time:.1f}s"
                    if getattr(bot.scout_manager, "enemy_natural_time", None) is not None
                    else "Not scouted"
                )
                timing_phase = (
                    bot.strategy_manager.timing_phase_name
                    if hasattr(bot, "strategy_manager")
                    else "Standard"
                )
                nexus_stalls = (
                    f"{bot.saving_for_nexus_stall_count} (total {bot.saving_for_nexus_total_stall_time:.1f}s)"
                    if hasattr(bot, "saving_for_nexus_stall_count")
                    else "0"
                )

                record = {
                    "map": actual_map_name,
                    "enemy_race": enemy_race.name,
                    "difficulty": diff.name,
                    "random_seed": random_seed,
                    "result": str(result),
                    "game_length_s": round(bot.time, 1) if hasattr(bot, "time") else 0.0,
                    "bases_taken": getattr(bot, "max_bases_taken", bot.townhalls.amount if hasattr(bot, "townhalls") else 0),
                    "workers_5min": bot.metric_workers_5min,
                    "unspent_7min": bot.metric_unspent_7min,
                    "army_5min": bot.metric_army_5min,
                    "army_10min": bot.metric_army_10min,
                    "army_15min": bot.metric_army_15min,
                    "first_attack_launch": f"{bot.metric_first_attack_launch_time}s" if bot.metric_first_attack_launch_time is not None else "Never",
                    "first_trade": bot.metric_first_major_trade,
                    "opening_plan": timing_phase,
                    "nexus_stalls": nexus_stalls,
                    "supply_blocked_s": round(getattr(bot, "supply_blocked_seconds", 0.0), 1),
                    "scouted_natural": nat_time,
                    "mop_up_stall": getattr(bot, "mop_up_stall", False),
                    "opponent_functionally_defeated": getattr(bot, "opponent_functionally_defeated", False),
                }
                results.append(record)

                print("\n[GAME SUMMARY]")
                print(f"  Result: {record['result']}")
                print(f"  Random Seed: {record['random_seed']}")
                print(f"  Game Length: {record['game_length_s']}s | Max Bases Taken: {record['bases_taken']}")
                print(f"  Opening Plan Directive: {record['opening_plan']}")
                print(f"  First Attack Launch: {record['first_attack_launch']}")
                print(f"  Scouted Enemy Natural: {record['scouted_natural']}")
                print(f"  Saving-for-Nexus Stalls: {record['nexus_stalls']} | Supply Blocked: {record['supply_blocked_s']}s")
                print(f"  Mop-Up Stall / Opponent Defeated: {record['mop_up_stall']} / {record['opponent_functionally_defeated']}")
                print(f"  Workers @ 5:00: {record['workers_5min']}")
                print(f"  Unspent Resources @ 7:00: {record['unspent_7min']}")
                print(f"  Army @ 5:00: {record['army_5min']}")
                print(f"  Army @ 10:00: {record['army_10min']}")
                print(f"  Army @ 15:00: {record['army_15min']}")
                print(f"  First Major Trade: {record['first_trade']}\n")

    print("\n" + "=" * 80)
    print("LADDER REGRESSION MATRIX COMPLETE")
    print("=" * 80)
    for r in results:
        print(f"{r['map']:<18} | vs {r['enemy_race']:<8} ({r['difficulty']:<11}) | Result: {r['result']:<8} | Length: {str(r['game_length_s'])+'s':<8} | Bases: {str(r['bases_taken']):<3} | Workers@5m: {str(r['workers_5min']):<4} | Unspent@7m: {str(r['unspent_7min']):<6}")

    if results:
        valid_lengths = [r["game_length_s"] for r in results if r["game_length_s"] > 0]
        valid_bases = [r["bases_taken"] for r in results if r["bases_taken"] > 0]
        avg_len = sum(valid_lengths) / len(valid_lengths) if valid_lengths else 0.0
        avg_bases = sum(valid_bases) / len(valid_bases) if valid_bases else 0.0
        print("-" * 80)
        print(f"Summary Metrics across {len(results)} matches: Average Game Length: {avg_len:.1f}s | Average Bases Taken: {avg_bases:.1f}")
        print("=" * 80 + "\n")

    return results


if __name__ == "__main__":
    # Example single quick run or full matrix invocation
    run_ladder_regression_matrix(
        maps_list=["HonorgroundsLE"],
        races=[Race.Terran, Race.Zerg, Race.Protoss],
        difficulties=[Difficulty.VeryHard],
    )
