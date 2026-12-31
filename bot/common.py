from __future__ import annotations

from sc2.ids.unit_typeid import UnitTypeId
from sc2.position import Point2
from sc2.unit import UnitOrder

IGNORED_UNIT_TYPES: frozenset[UnitTypeId] = frozenset({
    UnitTypeId.LARVA,
    UnitTypeId.EGG,
})

TOWNHALL_TYPES: frozenset[UnitTypeId] = frozenset({
    UnitTypeId.COMMANDCENTER,
    UnitTypeId.ORBITALCOMMAND,
    UnitTypeId.PLANETARYFORTRESS,
    UnitTypeId.NEXUS,
    UnitTypeId.HATCHERY,
    UnitTypeId.LAIR,
    UnitTypeId.HIVE,
})

STATIC_DEFENSE_TYPES: frozenset[UnitTypeId] = frozenset({
    UnitTypeId.BUNKER,
    UnitTypeId.PLANETARYFORTRESS,
    UnitTypeId.PHOTONCANNON,
    UnitTypeId.SPINECRAWLER,
    UnitTypeId.SPORECRAWLER,
    UnitTypeId.MISSILETURRET,
    UnitTypeId.SHIELDBATTERY,
})


def install_safe_unit_order_patch() -> None:
    """Idempotently wrap UnitOrder.from_proto to tolerate unknown ability IDs."""
    if getattr(UnitOrder.from_proto, "_sc2bot_safe_patch", False):
        return

    orig_from_proto = UnitOrder.from_proto

    @classmethod
    def _safe_from_proto(cls, proto, bot_object):
        if proto.ability_id not in bot_object.game_data.abilities:
            target = None
            if proto.HasField("target_world_space_pos"):
                target = Point2.from_proto(proto.target_world_space_pos)
            elif proto.HasField("target_unit_tag"):
                target = proto.target_unit_tag
            return cls(bot_object.game_data.abilities[1], target, proto.progress)
        return orig_from_proto(proto, bot_object)

    _safe_from_proto.__func__._sc2bot_safe_patch = True
    UnitOrder.from_proto = _safe_from_proto
