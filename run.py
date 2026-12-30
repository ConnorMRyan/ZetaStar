import os
from datetime import datetime
from pathlib import Path

os.environ["SC2PATH"] = r"Z:\Blizzard\StarCraft II\\"

from sc2 import maps
from sc2.data import Difficulty, Race
from sc2.main import run_game
from sc2.player import Bot, Computer
from sc2.position import Point2
from sc2.unit import UnitOrder

# Safe protobuf monkey patch for unknown abilities
_orig_from_proto = UnitOrder.from_proto


@classmethod
def _safe_from_proto(cls, proto, bot_object):
    if proto.ability_id not in bot_object.game_data.abilities:
        target = None
        if proto.HasField("target_world_space_pos"):
            target = Point2.from_proto(proto.target_world_space_pos)
        elif proto.HasField("target_unit_tag"):
            target = proto.target_unit_tag
        return cls(bot_object.game_data.abilities[1], target, proto.progress)
    return _orig_from_proto(proto, bot_object)


UnitOrder.from_proto = _safe_from_proto

from bot.alphastar_wannabe import AlphaStarWannabe
from bot.ladder_tester import run_ladder_regression_matrix

__all__ = ["AlphaStarWannabe", "run_ladder_regression_matrix"]


if __name__ == "__main__":
    replays_dir = Path("replays")
    replays_dir.mkdir(exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    replay_path = str(replays_dir / f"AlphaStarWannabe_{timestamp}.SC2Replay")
    print(f"Game starting. Replay will be saved to: {replay_path}")

    run_game(
        maps.get("HonorgroundsLE"),
        [
            Bot(Race.Protoss, AlphaStarWannabe()),
            Computer(Race.Terran, Difficulty.VeryHard),
        ],
        realtime=False,  # set to False for fast simulation or True for 1x observation
        save_replay_as=replay_path,
    )
