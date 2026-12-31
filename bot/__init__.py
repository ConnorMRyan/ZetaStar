import os

os.environ.setdefault("SC2PATH", r"Z:\Blizzard\StarCraft II")

from bot.common import install_safe_unit_order_patch

install_safe_unit_order_patch()

from bot.alphastar_wannabe import AlphaStarWannabe
from bot.army_director import ArmyDirector
from bot.economy_manager import EconomyManager
from bot.production_manager import ProductionManager
from bot.scout_manager import ScoutManager
from bot.strategy_manager import StrategyManager

__all__ = [
    "AlphaStarWannabe",
    "ArmyDirector",
    "EconomyManager",
    "ProductionManager",
    "ScoutManager",
    "StrategyManager",
]