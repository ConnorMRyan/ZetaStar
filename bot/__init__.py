import os

if "SC2PATH" not in os.environ:
    os.environ["SC2PATH"] = r"Z:\Blizzard\StarCraft II\\"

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
]