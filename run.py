import os
from datetime import datetime
from pathlib import Path

os.environ.setdefault("SC2PATH", r"Z:\Blizzard\StarCraft II")

from sc2 import maps
from sc2.data import Difficulty, Race
from sc2.main import run_game
from sc2.player import Bot, Computer

from bot.common import install_safe_unit_order_patch

install_safe_unit_order_patch()

from bot.alphastar_wannabe import AlphaStarWannabe
from bot.run import  BlinkyBoy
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
            Bot(Race.Protoss, BlinkyBoy()),
        ],
        realtime=False,  # set to False for fast simulation or True for 1x observation
        save_replay_as=replay_path,
    )
