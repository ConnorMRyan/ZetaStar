from __future__ import annotations

from math import hypot
from typing import TYPE_CHECKING
from sc2.data import Race
from sc2.ids.ability_id import AbilityId
from sc2.ids.buff_id import BuffId
from sc2.ids.effect_id import EffectId
from sc2.ids.unit_typeid import UnitTypeId
from sc2.ids.upgrade_id import UpgradeId
from sc2.position import Point2
from sc2.unit import Unit
from sc2.units import Units

from bot.common import IGNORED_UNIT_TYPES, STATIC_DEFENSE_TYPES, TOWNHALL_TYPES

if TYPE_CHECKING:
    from bot.alphastar_wannabe import AlphaStarWannabe

IGNORED = IGNORED_UNIT_TYPES
AIR_COMBAT_TYPES = frozenset({
    UnitTypeId.VOIDRAY,
    UnitTypeId.TEMPEST,
    UnitTypeId.CARRIER,
})
FEEDBACK_TARGET_TYPES = frozenset({
    UnitTypeId.MEDIVAC,
    UnitTypeId.GHOST,
    UnitTypeId.VIPER,
    UnitTypeId.INFESTOR,
    UnitTypeId.RAVEN,
    UnitTypeId.HIGHTEMPLAR,
    UnitTypeId.ORACLE,
    UnitTypeId.BATTLECRUISER,
})
# EffectId -> (dodge_radius, affects_air, ground_only_ranged, is_lethal_for_blink)
HAZARD_EFFECT_SPECS: dict[EffectId, tuple[float, bool, bool, bool]] = {
    EffectId.RAVAGERCORROSIVEBILECP: (1.8, True, False, True),
    EffectId.PSISTORMPERSISTENT: (2.6, True, False, True),
    EffectId.NUKEPERSISTENT: (9.0, True, False, True),
    EffectId.LIBERATORTARGETMORPHDELAYPERSISTENT: (6.0, False, False, False),
    EffectId.LIBERATORTARGETMORPHPERSISTENT: (6.0, False, False, False),
    EffectId.BLINDINGCLOUDCP: (3.0, False, True, False),
    EffectId.LURKERMP: (2.0, False, False, False),
}


class ArmyDirector:
    """Manages squad-based army movements, engagement win estimation, dynamic base defense,
    multi-base expansion attack targeting, and role-specific micro doctrines."""

    def __init__(self, bot: AlphaStarWannabe):
        self.bot = bot
        self.attacking: bool = False
        self.retreating: bool = False
        self.regroup_started_at: float | None = None
        self.attack_squad_tags: set[int] = set()
        self.attack_supply: int = 24
        self.retreat_supply: int = 8
        self.damage_queued: dict[int, float] = {}
        self.search_points: list[Point2] = []
        self.search_index: int = 0
        self.last_voidray_align_step: dict[int, int] = {}
        self.route_destructibles: dict[int, tuple[int, Point2, Point2]] = {}
        self.route_destructible_last_query_iteration = -1000
        self.route_destructible_destination: Point2 | None = None
        self.base_defense_active: bool = False
        self.defense_clear_since: float | None = None
        self.defense_squad_tags: set[int] = set()
        self.defense_target: Point2 | None = None
        self.last_defense_health: dict[int, float] = {}
        self.current_defense_threats: Units | None = None
        self.defense_threat_is_severe: bool = False
        self.threatened_base_position: Point2 | None = None
        self.last_hallucination_time: float = -999.0
        self.last_mass_recall_time: float = -999.0
        # Per-step caches (cleared after each on_step)
        self._step_threats: Units | None = None
        self._step_defense_threats: Units | None = None
        self._step_rally_point: Point2 | None = None
        self._step_squad_target: Point2 | None = None
        self._step_hazards: list[tuple[Point2, float, bool, bool, bool]] | None = None

    def _threats(self) -> Units:
        if self._step_threats is not None:
            return self._step_threats
        return self.bot.threats()

    def _defense_threats(self) -> Units:
        if self._step_defense_threats is not None:
            return self._step_defense_threats
        return self.get_defense_threats()

    def _rally_point(self) -> Point2:
        if self._step_rally_point is not None:
            return self._step_rally_point
        return self.get_rally_point()

    def _squad_target(self) -> Point2:
        if self._step_squad_target is not None:
            return self._step_squad_target
        return self.get_squad_target()

    def get_active_hazards(self) -> list[tuple[Point2, float, bool, bool, bool]]:
        """Collects active AoE hazards as (position, radius, affects_air, ranged_only, blink_worthy)."""
        hazards: list[tuple[Point2, float, bool, bool, bool]] = []
        state = getattr(self.bot, "state", None)
        effects = getattr(state, "effects", ()) or ()
        for effect in effects:
            spec = HAZARD_EFFECT_SPECS.get(effect.id)
            if spec is None:
                continue
            radius, affects_air, ranged_only, blink_worthy = spec
            for pos in getattr(effect, "positions", ()):
                hazards.append((pos, radius, affects_air, ranged_only, blink_worthy))

        for enemy in self.bot.enemy_units:
            if getattr(enemy, "type_id", None) == UnitTypeId.DISRUPTORPHASED:
                hazards.append((enemy.position, 2.8, False, False, True))
        return hazards

    def _hazards(self) -> list[tuple[Point2, float, bool, bool, bool]]:
        if self._step_hazards is not None:
            return self._step_hazards
        return self.get_active_hazards()

    def dodge_hazards(self, unit: Unit, can_blink: bool = False) -> bool:
        """Moves (or blinks) a unit out of overlapping AoE hazards."""
        hazards = self._hazards()
        if not hazards:
            return False

        is_flying = bool(getattr(unit, "is_flying", False))
        is_ranged_ground = not is_flying and unit.type_id not in {UnitTypeId.ZEALOT}

        overlapping = []
        for pos, radius, affects_air, ranged_only, blink_worthy in hazards:
            if is_flying and not affects_air:
                continue
            if ranged_only and not is_ranged_ground:
                continue
            dist = unit.position.distance_to(pos)
            if dist < radius:
                overlapping.append((dist, pos, radius, blink_worthy))

        if not overlapping:
            return False

        _, hazard_pos, radius, blink_worthy = min(overlapping, key=lambda item: item[0])
        escape_dist = radius + 1.2
        away = hazard_pos.towards(unit.position, escape_dist) if unit.position != hazard_pos else unit.position.towards(self.bot.start_location, escape_dist)
        if not is_flying and (not self.bot.in_map_bounds(away) or not self.bot.in_pathing_grid(away)):
            away = unit.position.towards(self.bot.start_location, escape_dist)

        if can_blink and blink_worthy and self.bot.in_pathing_grid(away):
            unit(AbilityId.EFFECT_BLINK_STALKER, away)
        else:
            unit.move(away)
        return True

    async def on_step(self, iteration: int):
        self.damage_queued.clear()
        self._step_threats = self.bot.threats()
        self._step_defense_threats = self.get_defense_threats()
        self._step_rally_point = self.get_rally_point()
        self._step_hazards = self.get_active_hazards()
        try:
            self.update_defense_state()
            self.update_attack_state()
            # Refresh defense threats & squad target after state updates
            self._step_defense_threats = self.get_defense_threats()
            self._step_squad_target = self.get_squad_target()
            await self.try_mass_recall_to_defense()
            await self.update_route_destructibles(iteration)
            self.micro_high_templars()
            self.micro_colossi()
            self.micro_voidrays()
            self.micro_tempests()
            self.micro_carriers()
            self.micro_immortals()
            self.micro_zealots_and_archons()
            await self.micro_sentries()
            self.micro_warp_prism()
            await self.micro_stalkers()
        finally:
            self._step_threats = None
            self._step_defense_threats = None
            self._step_rally_point = None
            self._step_squad_target = None
            self._step_hazards = None

    def select_best_target(self, unit: Unit, candidates_units: Units | list[Unit], candidates_structures: Units | list[Unit] | None = None) -> Unit | None:
        """Enforces strict priority tiers and overkill ledger tracking:
        Tier 1: Attacking/caster enemy combat units (prioritizing high threat/splash/support).
                Never shoots passive structures when combat units are in range.
        Tier 2: Workers and active static defense only when no Tier 1 units are in range.
        Tier 3: Townhalls and passive structures only when uncontested.
        """
        def effective_hp(e: Unit) -> float:
            return (e.health + e.shield) - self.damage_queued.get(e.tag, 0.0)

        # 1. Classify candidate units into Tier 1 and Tier 2
        tier1_combat: list[Unit] = []
        tier2_workers_static: list[Unit] = []
        tier3_structures: list[Unit] = []

        static_def_types = STATIC_DEFENSE_TYPES
        worker_types = {
            UnitTypeId.SCV,
            UnitTypeId.PROBE,
            UnitTypeId.DRONE,
            UnitTypeId.MULE,
        }
        high_threat_types = {
            UnitTypeId.SIEGETANKSIEGED,
            UnitTypeId.SIEGETANK,
            UnitTypeId.DISRUPTOR,
            UnitTypeId.HIGHTEMPLAR,
            UnitTypeId.LURKERMPBURROWED,
            UnitTypeId.LURKERMP,
            UnitTypeId.COLOSSUS,
            UnitTypeId.MEDIVAC,
            UnitTypeId.LIBERATOR,
            UnitTypeId.LIBERATORAG,
            UnitTypeId.RAVEN,
            UnitTypeId.MUTALISK,
            UnitTypeId.BANELING,
            UnitTypeId.VIPER,
            UnitTypeId.INFESTOR,
            UnitTypeId.GHOST,
            UnitTypeId.WARPPRISM,
            UnitTypeId.BATTLECRUISER,
            UnitTypeId.CARRIER,
        }

        # Filter candidates based on weapon capabilities
        valid_units = []
        for u in (candidates_units or []):
            if u.type_id in IGNORED:
                continue
            if u.is_cloaked and not u.is_revealed:
                continue
            if u.is_flying and not unit.can_attack_air:
                continue
            if not u.is_flying and not unit.can_attack_ground:
                continue
            valid_units.append(u)

        valid_structures = []
        if candidates_structures and unit.can_attack_ground:
            for s in candidates_structures:
                if s.type_id in IGNORED:
                    continue
                if s.is_cloaked and not s.is_revealed:
                    continue
                valid_structures.append(s)

        for u in valid_units:
            if u.type_id in worker_types:
                tier2_workers_static.append(u)
            else:
                tier1_combat.append(u)

        for s in valid_structures:
            if s.type_id in static_def_types:
                tier2_workers_static.append(s)
            else:
                tier3_structures.append(s)

        # Select pool from the highest non-empty tier
        target_pool: list[Unit] = []
        if tier1_combat:
            target_pool = tier1_combat
        elif tier2_workers_static:
            target_pool = tier2_workers_static
        elif tier3_structures:
            target_pool = tier3_structures
        else:
            return None

        # Filter out already killed units according to damage_queued ledger
        alive_pool = [t for t in target_pool if effective_hp(t) > 0]
        final_pool = alive_pool if alive_pool else target_pool

        # Scoring: Score priority targets, threat score, lowest effective HP
        def target_score(target: Unit) -> tuple:
            is_priority = target.type_id in high_threat_types
            hp = max(1.0, effective_hp(target))
            # Lower score = higher priority
            return (
                0 if is_priority else 1,
                -1 if target.is_armored and unit.type_id == UnitTypeId.IMMORTAL else 0,
                hp,
                unit.distance_to(target),
            )

        best_target = min(final_pool, key=target_score)

        return best_target

    def issue_attack(self, unit: Unit, target: Unit):
        unit.attack(target)
        unit_dmg_map = {
            UnitTypeId.STALKER: 18.0 if target.is_armored else 13.0,
            UnitTypeId.IMMORTAL: 50.0 if target.is_armored else 20.0,
            UnitTypeId.COLOSSUS: 20.0 if target.is_light else 12.0,
            UnitTypeId.VOIDRAY: 25.0 if target.is_armored else 16.0,
            UnitTypeId.TEMPEST: 40.0 if target.is_massive or target.is_structure else 30.0,
            UnitTypeId.CARRIER: 15.0,
            UnitTypeId.ZEALOT: 16.0,
            UnitTypeId.ARCHON: 25.0,
        }
        damage = unit_dmg_map.get(unit.type_id, 10.0)
        self.damage_queued[target.tag] = self.damage_queued.get(target.tag, 0.0) + damage

    def move_to_retreat(self, unit: Unit) -> bool:
        if not self.retreating:
            return False
        defense_threats = self._defense_threats()
        if self.base_defense_active and self.should_unit_defend(unit, defense_threats):
            self.issue_defense_order(unit, defense_threats, self._threats())
            return True

        # Kite back: fire when weapon is ready and an enemy is chasing in range
        cooldown = getattr(unit, "weapon_cooldown", 1)
        if (
            isinstance(cooldown, (int, float))
            and cooldown == 0
            and unit.type_id not in {UnitTypeId.HIGHTEMPLAR}
        ):
            threats = self._threats()
            in_range = [
                e for e in threats
                if getattr(e, "is_visible", True) and unit.target_in_range(e)
            ]
            if in_range:
                best_target = self.select_best_target(unit, in_range, None)
                if best_target is not None:
                    self.issue_attack(unit, best_target)
                    return True

        unit.move(self._rally_point())
        return True

    def get_combat_units(self) -> Units:
        return self.bot.units({
            UnitTypeId.STALKER,
            UnitTypeId.IMMORTAL,
            UnitTypeId.ZEALOT,
            UnitTypeId.ARCHON,
            UnitTypeId.HIGHTEMPLAR,
            UnitTypeId.COLOSSUS,
            UnitTypeId.VOIDRAY,
            UnitTypeId.TEMPEST,
            UnitTypeId.CARRIER,
            UnitTypeId.SENTRY,
        })

    def get_enemy_target_location(self) -> Point2:
        scout = getattr(self.bot, "scout_manager", None)
        if scout is not None:
            enemy_main = scout.get_enemy_main_location()
            if isinstance(enemy_main, Point2):
                return enemy_main
        enemy_starts = self.bot.enemy_start_locations or []
        if len(enemy_starts) == 1:
            return enemy_starts[0]
        return self.bot.game_info.map_center

    def get_rally_point(self) -> Point2:
        ready_bases = self.bot.townhalls.ready
        if ready_bases:
            enemy_target = self.get_enemy_target_location()
            threats = self.bot.threats()
            candidates: list[tuple[tuple[int, float, float], Point2]] = []

            for base in ready_bases:
                dx = enemy_target.x - base.position.x
                dy = enemy_target.y - base.position.y
                direction_length = hypot(dx, dy)
                if direction_length == 0:
                    continue
                perpendicular = Point2((-dy / direction_length, dx / direction_length))

                for distance in (4.0, 6.0, 8.0):
                    anchor = base.position.towards(enemy_target, min(distance, direction_length))
                    for offset in (0.0, -3.0, 3.0):
                        candidate = Point2((
                            anchor.x + perpendicular.x * offset,
                            anchor.y + perpendicular.y * offset,
                        ))
                        if not self.bot.in_map_bounds(candidate) or not self.bot.in_pathing_grid(candidate):
                            continue

                        nearby_threats = threats.closer_than(12, candidate)
                        threat_count = len(nearby_threats)
                        nearest_threat_distance = min(
                            (candidate.distance_to(threat) for threat in nearby_threats),
                            default=12.0,
                        )
                        score = (
                            -nearest_threat_distance,
                            threat_count,
                            candidate.distance_to(enemy_target),
                        )
                        candidates.append((score, candidate))

            if candidates:
                return min(candidates, key=lambda item: item[0])[1]
        return self.bot.start_location

    def get_route_destructible(self, unit: Unit, destination: Point2) -> Unit | None:
        if (
            not self.attacking
            or self.base_defense_active
            or unit.tag not in self.attack_squad_tags
            or unit.is_flying
            or not unit.can_attack_ground
        ):
            return None

        selection = self.route_destructibles.get(unit.tag)
        if selection is None:
            return None
        rock_tag, sampled_position, sampled_destination = selection
        if unit.position.distance_to(sampled_position) > 6 or destination.distance_to(sampled_destination) > 2:
            self.route_destructibles.pop(unit.tag, None)
            return None

        destructibles = getattr(self.bot, "destructables", None)
        if not destructibles:
            return None
        return next((rock for rock in destructibles if rock.tag == rock_tag), None)

    async def update_route_destructibles(self, iteration: int):
        if not self.attacking or self.retreating or self.base_defense_active:
            self.route_destructibles.clear()
            self.route_destructible_destination = None
            self.route_destructible_last_query_iteration = iteration
            return

        destination = self.get_squad_target()
        if (
            self.route_destructible_destination is None
            or destination.distance_to(self.route_destructible_destination) > 2
        ):
            self.route_destructibles.clear()
            self.route_destructible_destination = destination
            self.route_destructible_last_query_iteration = -1000

        destructibles = getattr(self.bot, "destructables", None)
        if not destructibles:
            self.route_destructibles.clear()
            self.route_destructible_last_query_iteration = iteration
            return

        current_rock_tags = {rock.tag for rock in destructibles}
        self.route_destructibles = {
            unit_tag: selection
            for unit_tag, selection in self.route_destructibles.items()
            if selection[0] in current_rock_tags
        }
        if iteration - self.route_destructible_last_query_iteration < 8:
            return
        self.route_destructible_last_query_iteration = iteration
        self.route_destructibles.clear()

        pathing_query = getattr(getattr(self.bot, "_client", None), "query_pathings", None)
        if pathing_query is None:
            return

        squad_units = self.bot.units({
            UnitTypeId.COLOSSUS,
            UnitTypeId.IMMORTAL,
            UnitTypeId.ZEALOT,
            UnitTypeId.ARCHON,
            UnitTypeId.SENTRY,
            UnitTypeId.STALKER,
        })
        eligible_units = [
            unit for unit in squad_units
            if unit.tag in self.attack_squad_tags and not unit.is_flying and unit.can_attack_ground
        ]
        eligible_units.sort(key=lambda unit: (unit.distance_to(destination), unit.tag))

        candidate_checks: list[tuple[Unit, Unit, Point2, Point2, float, float]] = []
        for unit in eligible_units:
            start = unit.position
            delta_x = destination.x - start.x
            delta_y = destination.y - start.y
            route_length = hypot(delta_x, delta_y)
            if route_length <= 2:
                continue
            direction_x = delta_x / route_length
            direction_y = delta_y / route_length
            unit_candidates = []
            for rock in destructibles:
                along_route = (rock.position.x - start.x) * direction_x + (rock.position.y - start.y) * direction_y
                if along_route <= 0 or along_route > min(route_length - 1, 32):
                    continue
                closest_x = start.x + direction_x * along_route
                closest_y = start.y + direction_y * along_route
                offset = hypot(rock.position.x - closest_x, rock.position.y - closest_y)
                corridor_width = getattr(rock, "radius", 1.0) + getattr(unit, "radius", 0.5) + 1.0
                if offset > corridor_width:
                    continue

                probe_offset = max(1.5, getattr(rock, "radius", 1.0) + 0.75)
                before_distance = max(0.75, along_route - probe_offset)
                after_distance = min(route_length - 0.75, along_route + probe_offset)
                if after_distance <= before_distance + 0.5:
                    continue
                before = Point2((start.x + direction_x * before_distance, start.y + direction_y * before_distance))
                after = Point2((start.x + direction_x * after_distance, start.y + direction_y * after_distance))
                if any(
                    not self.bot.in_map_bounds(point) or not self.bot.in_pathing_grid(point)
                    for point in (before, after)
                ):
                    continue
                unit_candidates.append((unit.distance_to(rock), rock, before, after, before_distance, after_distance))

            unit_candidates.sort(key=lambda candidate: (candidate[0], candidate[1].tag))
            candidate_checks.extend(
                (unit, rock, before, after, before_distance, after_distance)
                for _, rock, before, after, before_distance, after_distance in unit_candidates[:2]
            )
            if len(candidate_checks) >= 24:
                break

        candidate_checks = candidate_checks[:24]
        if not candidate_checks:
            return

        pathing_pairs = [
            pair
            for unit, _, before, after, _, _ in candidate_checks
            for pair in ((unit, before), (unit, after))
        ]
        pathing_distances = await pathing_query(pathing_pairs)
        estimated_squad_dps = max(14.0, len(eligible_units) * 14.0)
        average_move_speed = 3.5
        selected_units: set[int] = set()
        for index, (unit, rock, _, _, before_direct, after_direct) in enumerate(candidate_checks):
            if unit.tag in selected_units:
                continue
            before_path, after_path = pathing_distances[index * 2:index * 2 + 2]
            if before_path <= 0:
                continue

            before_detour = max(0.0, before_path - before_direct)
            after_detour = max(0.0, after_path - after_direct)
            added_detour = max(0.0, after_detour - before_detour)

            # Hard-blocked path always justifies clearing the rock.
            if after_path <= 0:
                is_blocking = True
            else:
                rock_hp = getattr(rock, "health", 2000.0) + getattr(rock, "shield", 0.0)
                if not isinstance(rock_hp, (int, float)) or rock_hp <= 0:
                    rock_hp = 2000.0
                walk_detour_time = added_detour / average_move_speed
                rock_break_time = rock_hp / estimated_squad_dps
                required_detour = max(24.0, after_direct * 2.0)
                is_blocking = added_detour >= required_detour and walk_detour_time > rock_break_time

            if is_blocking:
                self.route_destructibles[unit.tag] = (rock.tag, unit.position, destination)
                selected_units.add(unit.tag)

    def evaluate_unit_power(self, unit: Unit, is_enemy: bool = False) -> float:
        """Calculates combat strength of a unit factoring in health/shields, DPS, armor/upgrades, and abilities."""
        hp = unit.health + unit.shield
        t = unit.type_id

        dps_map = {
            # Protoss
            UnitTypeId.STALKER: 11.5,
            UnitTypeId.IMMORTAL: 28.0,
            UnitTypeId.ZEALOT: 18.0,
            UnitTypeId.ARCHON: 22.0,
            UnitTypeId.COLOSSUS: 22.0,
            UnitTypeId.VOIDRAY: 20.0,
            UnitTypeId.TEMPEST: 24.0,
            UnitTypeId.CARRIER: 38.0,
            UnitTypeId.HIGHTEMPLAR: 15.0,
            UnitTypeId.SENTRY: 8.0,
            # Terran Bio & Mech
            UnitTypeId.MARINE: 10.0,
            UnitTypeId.MARAUDER: 14.0,
            UnitTypeId.MEDIVAC: 8.0,
            UnitTypeId.SIEGETANK: 18.0,
            UnitTypeId.SIEGETANKSIEGED: 42.0,
            UnitTypeId.THOR: 45.0,
            UnitTypeId.CYCLONE: 16.0,
            UnitTypeId.HELLION: 8.0,
            UnitTypeId.HELLIONTANK: 14.0,
            UnitTypeId.BATTLECRUISER: 50.0,
            UnitTypeId.LIBERATOR: 20.0,
            UnitTypeId.LIBERATORAG: 38.0,
            UnitTypeId.BANSHEE: 18.0,
            UnitTypeId.VIKINGFIGHTER: 14.0,
            UnitTypeId.GHOST: 18.0,
            UnitTypeId.REAPER: 8.0,
            UnitTypeId.PLANETARYFORTRESS: 45.0,
            UnitTypeId.BUNKER: 25.0,
            UnitTypeId.MISSILETURRET: 15.0,
            # Enemy Protoss
            UnitTypeId.PHOTONCANNON: 18.0,
            UnitTypeId.SHIELDBATTERY: 10.0,
            UnitTypeId.DISRUPTOR: 30.0,
            # Enemy Zerg
            UnitTypeId.ZERGLING: 7.0,
            UnitTypeId.ROACH: 11.0,
            UnitTypeId.HYDRALISK: 16.0,
            UnitTypeId.RAVAGER: 14.0,
            UnitTypeId.LURKERMP: 15.0,
            UnitTypeId.LURKERMPBURROWED: 32.0,
            UnitTypeId.MUTALISK: 12.0,
            UnitTypeId.CORRUPTOR: 12.0,
            UnitTypeId.BROODLORD: 28.0,
            UnitTypeId.ULTRALISK: 35.0,
            UnitTypeId.BANELING: 20.0,
            UnitTypeId.SPINECRAWLER: 16.0,
            UnitTypeId.SPORECRAWLER: 14.0,
        }

        base_dps = dps_map.get(t, 8.0 if unit.can_attack_ground or unit.can_attack_air else 0.0)

        # High Templar storm potential
        if t == UnitTypeId.HIGHTEMPLAR and unit.energy >= 75:
            base_dps += 25.0

        # Combat weight: Lanchester-informed combination of HP pool and damage throughput
        power = (hp * 0.05 + base_dps * 1.5)

        if not is_enemy:
            upgrades = self.bot.state.upgrades
            if t in AIR_COMBAT_TYPES:
                weapon_lvl = (
                    (UpgradeId.PROTOSSAIRWEAPONSLEVEL3 in upgrades) * 3
                    or (UpgradeId.PROTOSSAIRWEAPONSLEVEL2 in upgrades) * 2
                    or (UpgradeId.PROTOSSAIRWEAPONSLEVEL1 in upgrades) * 1
                    or 0
                )
                armor_lvl = (
                    (UpgradeId.PROTOSSAIRARMORSLEVEL3 in upgrades) * 3
                    or (UpgradeId.PROTOSSAIRARMORSLEVEL2 in upgrades) * 2
                    or (UpgradeId.PROTOSSAIRARMORSLEVEL1 in upgrades) * 1
                    or 0
                )
            else:
                weapon_lvl = (
                    (UpgradeId.PROTOSSGROUNDWEAPONSLEVEL3 in upgrades) * 3
                    or (UpgradeId.PROTOSSGROUNDWEAPONSLEVEL2 in upgrades) * 2
                    or (UpgradeId.PROTOSSGROUNDWEAPONSLEVEL1 in upgrades) * 1
                    or 0
                )
                armor_lvl = (
                    (UpgradeId.PROTOSSGROUNDARMORSLEVEL3 in upgrades) * 3
                    or (UpgradeId.PROTOSSGROUNDARMORSLEVEL2 in upgrades) * 2
                    or (UpgradeId.PROTOSSGROUNDARMORSLEVEL1 in upgrades) * 1
                    or 0
                )
            shield_lvl = (
                (UpgradeId.PROTOSSSHIELDSLEVEL3 in upgrades) * 3
                or (UpgradeId.PROTOSSSHIELDSLEVEL2 in upgrades) * 2
                or (UpgradeId.PROTOSSSHIELDSLEVEL1 in upgrades) * 1
                or 0
            )
            power *= (1.0 + weapon_lvl * 0.10 + armor_lvl * 0.04 + shield_lvl * 0.03)

        return power

    def estimate_engagement_win_ratio(self, friendly_units: Units, enemy_threats: Units) -> float:
        """Estimates engagement outcome ratio: > 1.25 decisive win, 1.0 - 1.25 favorable, < 0.70 retreat."""
        if not enemy_threats:
            return 999.0
        if not friendly_units:
            return 0.0

        friendly_power = sum(self.evaluate_unit_power(u, is_enemy=False) for u in friendly_units)
        enemy_power = sum(self.evaluate_unit_power(e, is_enemy=True) for e in enemy_threats)

        return friendly_power / max(1.0, enemy_power)

    def get_defense_threats(self) -> Units:
        """Finds any enemy units threatening our townhalls, mineral lines, or production structures."""
        threats = list(self.bot.threats())

        base_positions = [th.position for th in self.bot.townhalls]
        if not base_positions:
            base_positions = [self.bot.start_location]

        def is_threatening(e: Unit) -> bool:
            # Threat within 28 of any base
            if any(e.distance_to(p) <= 28 for p in base_positions):
                return True
            # Threat within 15 of friendly structures
            if self.bot.structures and self.bot.structures.closer_than(15, e.position):
                return True
            # Threat within 10 of friendly workers
            if self.bot.workers and self.bot.workers.closer_than(10, e.position):
                return True
            return False

        threatening = [enemy for enemy in threats if is_threatening(enemy)]
        static_defenses = {
            UnitTypeId.BUNKER,
            UnitTypeId.PLANETARYFORTRESS,
            UnitTypeId.PHOTONCANNON,
            UnitTypeId.SPINECRAWLER,
            UnitTypeId.SPORECRAWLER,
            UnitTypeId.MISSILETURRET,
        }
        known_tags = {enemy.tag for enemy in threatening}
        for structure in self.bot.enemy_structures:
            if (
                structure.is_visible
                and structure.type_id in static_defenses
                and structure.tag not in known_tags
                and (structure.can_attack_ground or structure.can_attack_air)
                and is_threatening(structure)
            ):
                threatening.append(structure)
        return Units(threatening, self.bot)

    def should_respond_to_defense(self, defense_threats: Units) -> bool:
        return self.defense_threat_is_severe or self.is_main_base_under_lethal_pressure(defense_threats)

    def find_threatened_base(self, defense_threats: Units):
        """Returns any friendly townhall (main or expansion) under serious/lethal attack."""
        townhalls = list(self.bot.townhalls)
        if not defense_threats or not townhalls:
            return None

        worker_types = {UnitTypeId.SCV, UnitTypeId.PROBE, UnitTypeId.DRONE, UnitTypeId.MULE}
        severe_single_attackers = {
            UnitTypeId.BANELING,
            UnitTypeId.BATTLECRUISER,
            UnitTypeId.BUNKER,
            UnitTypeId.LIBERATORAG,
            UnitTypeId.LURKERMP,
            UnitTypeId.LURKERMPBURROWED,
            UnitTypeId.PHOTONCANNON,
            UnitTypeId.PLANETARYFORTRESS,
            UnitTypeId.SIEGETANK,
            UnitTypeId.SIEGETANKSIEGED,
            UnitTypeId.SPINECRAWLER,
            UnitTypeId.THOR,
            UnitTypeId.ULTRALISK,
        }
        static_severe_attackers = {
            UnitTypeId.BUNKER,
            UnitTypeId.PHOTONCANNON,
            UnitTypeId.PLANETARYFORTRESS,
            UnitTypeId.SPINECRAWLER,
        }

        # Check main base first, then closest threatened expansion
        townhalls_sorted = sorted(
            townhalls,
            key=lambda th: th.position.distance_to(self.bot.start_location),
        )
        for base in townhalls_sorted:
            local_threats = [
                enemy for enemy in defense_threats
                if enemy.type_id not in worker_types
                and (enemy.can_attack_ground or enemy.type_id in severe_single_attackers)
                and enemy.distance_to(base) <= 22
            ]
            if len(local_threats) >= 3:
                return base
            if any(
                enemy.type_id in severe_single_attackers
                and enemy.distance_to(base) <= (16 if enemy.type_id in static_severe_attackers else 12)
                for enemy in local_threats
            ):
                return base
        return None

    def is_main_base_under_lethal_pressure(self, defense_threats: Units) -> bool:
        return self.find_threatened_base(defense_threats) is not None

    async def try_mass_recall_to_defense(self):
        """Recalls a stranded distant army back to save a base under serious attack."""
        if not self.base_defense_active or not self.defense_threat_is_severe:
            return
        if self.bot.time - self.last_mass_recall_time < 15.0:
            return
        defense_threats = self._defense_threats()
        threatened_base = self.find_threatened_base(defense_threats)
        if threatened_base is None:
            return

        ready_nexuses = [
            th for th in self.bot.townhalls.ready
            if th.energy >= 50 and th.distance_to(threatened_base) <= 12
        ]
        if not ready_nexuses:
            return
        recall_nexus = min(ready_nexuses, key=lambda th: th.distance_to(threatened_base))

        combat_units = list(self.get_combat_units())
        if not combat_units:
            return
        far_units = [u for u in combat_units if u.distance_to(threatened_base) > 28]
        if len(far_units) < 4 and len(far_units) < max(2, int(len(combat_units) * 0.35)):
            return

        abilities = await self.bot.get_available_abilities([recall_nexus])
        if abilities and AbilityId.EFFECT_MASSRECALL_NEXUS in abilities[0]:
            recall_center = self.get_units_center(far_units)
            recall_nexus(AbilityId.EFFECT_MASSRECALL_NEXUS, recall_center)
            self.last_mass_recall_time = self.bot.time

    @staticmethod
    def get_units_center(units: Units) -> Point2:
        return Point2((
            sum(unit.position.x for unit in units) / len(units),
            sum(unit.position.y for unit in units) / len(units),
        ))

    def update_defense_state(self):
        defense_threats = self.get_defense_threats()
        self.current_defense_threats = defense_threats
        townhalls = list(self.bot.townhalls)
        protected_units = townhalls + list(self.bot.workers)
        townhall_tags = {unit.tag for unit in townhalls}
        current_health = {
            unit.tag: unit.health + unit.shield
            for unit in protected_units
        }
        damaged_positions = []
        townhall_damaged_positions = []
        for unit in protected_units:
            if (
                unit.tag in self.last_defense_health
                and self.last_defense_health[unit.tag] - current_health[unit.tag] > 0.5
            ):
                damaged_positions.append(unit.position)
                if unit.tag in townhall_tags:
                    townhall_damaged_positions.append(unit.position)
        self.last_defense_health = current_health

        if defense_threats or damaged_positions:
            self.base_defense_active = True
            self.defense_clear_since = None
            threatened_base = self.find_threatened_base(defense_threats)
            self.defense_threat_is_severe = (
                threatened_base is not None or bool(townhall_damaged_positions)
            )
            if threatened_base is not None:
                self.threatened_base_position = threatened_base.position
            elif townhall_damaged_positions:
                self.threatened_base_position = townhall_damaged_positions[0]
            else:
                self.threatened_base_position = None

            if defense_threats:
                self.defense_target = self.get_units_center(defense_threats)
                target_positions = [enemy.position for enemy in defense_threats]
            else:
                self.defense_target = (
                    townhall_damaged_positions[0]
                    if townhall_damaged_positions
                    else damaged_positions[0]
                )
                target_positions = damaged_positions
            self.assign_defense_squad(target_positions)
        elif self.base_defense_active:
            if self.defense_clear_since is None:
                self.defense_clear_since = self.bot.time
            elif self.bot.time - self.defense_clear_since >= 8.0:
                self.base_defense_active = False
                self.defense_clear_since = None
                self.defense_squad_tags.clear()
                self.defense_target = None
                self.defense_threat_is_severe = False
                self.threatened_base_position = None

        combat_tags = {unit.tag for unit in self.get_combat_units()}
        self.defense_squad_tags.intersection_update(combat_tags)

    def assign_defense_squad(self, target_positions: list[Point2]):
        combat_units = list(self.get_combat_units())
        if not combat_units or not target_positions:
            self.defense_squad_tags.clear()
            return

        threat_count = len(self.current_defense_threats or [])
        is_serious = self.defense_threat_is_severe or threat_count >= 3

        candidates = [unit for unit in combat_units if unit.tag not in self.attack_squad_tags]
        if not candidates and (not self.attacking or is_serious):
            candidates = combat_units
        candidates.sort(
            key=lambda unit: (
                min(unit.distance_to(position) for position in target_positions),
                unit.tag,
            )
        )
        if is_serious:
            # Respond in full force so expansions are actually saved rather than trickling 4 units
            defender_count = len(candidates)
        else:
            defender_count = min(4, max(2, threat_count + 1))
        self.defense_squad_tags = {unit.tag for unit in candidates[:defender_count]}

    def should_unit_defend(self, unit: Unit, defense_threats: Units) -> bool:
        if not self.base_defense_active:
            return False
        if self.should_respond_to_defense(defense_threats):
            return True
        return unit.tag in self.defense_squad_tags

    def issue_defense_order(self, unit: Unit, defense_threats: Units, threats: Units):
        if not defense_threats:
            if self.defense_target is not None:
                unit.move(self.defense_target)
            return
        threats_near = threats.closer_than(15, unit)
        best_target = self.select_best_target(unit, threats_near, None)
        if best_target:
            self.issue_attack(unit, best_target)
        else:
            closest_threat = min(defense_threats, key=lambda enemy: enemy.distance_to(unit))
            if unit.type_id == UnitTypeId.HIGHTEMPLAR:
                unit.move(closest_threat.position)
            else:
                unit.attack(closest_threat.position)

    def get_squad_target(self) -> Point2:
        """Determines the unified strategic destination for the attack squad using intel-weighted scoring:
        1. Defend home bases if under attack
        2. Prioritize exposed tech/proxies during early/timing windows
        3. Score enemy bases (favoring newer/vulnerable expansions over fortified choke walls)
        4. Known enemy production structures
        5. Route systematic sweeps toward the stalest expansion last_seen timestamps
        """
        defense_threats = self._defense_threats()
        if self.should_respond_to_defense(defense_threats):
            return self.get_units_center(defense_threats)

        enemy_main = self.get_enemy_target_location()
        squad_center = self.get_squad_center()

        enemy_townhall_types = TOWNHALL_TYPES

        supply_used = getattr(self.bot, "supply_used", 0)
        if not isinstance(supply_used, (int, float)):
            supply_used = 0

        # 1. Proxies or forward aggressive tech structures
        known_structures_data = self.bot.scout_manager.get_active_structures()
        if self.bot.time < 360.0:
            proxies = [
                pos for type_id, pos, _ in known_structures_data
                if pos.distance_to(self.bot.start_location) < pos.distance_to(enemy_main) - 10
            ]
            if proxies:
                return min(proxies, key=lambda p: p.distance_to(squad_center))

        # 2. Visible enemy townhalls (weighted: prefer non-main expansions when not maxed)
        visible_th = self.bot.enemy_structures.filter(lambda s: s.type_id in enemy_townhall_types)
        if visible_th:
            if supply_used < 180 and len(visible_th) > 1:
                # Prefer expanding bases over main base (avoid fortress wall)
                expansions_th = visible_th.filter(lambda s: s.distance_to(enemy_main) > 15)
                if expansions_th:
                    return expansions_th.closest_to(squad_center).position
            return visible_th.closest_to(squad_center).position

        # 3. Known enemy townhalls from memory ledger
        known_th_data = [
            (type_id, pos, last_seen) for type_id, pos, last_seen in known_structures_data
            if type_id in enemy_townhall_types
        ]
        if known_th_data:
            if supply_used < 180 and len(known_th_data) > 1:
                expansions_th = [pos for _, pos, _ in known_th_data if pos.distance_to(enemy_main) > 15]
                if expansions_th:
                    return min(expansions_th, key=lambda p: p.distance_to(squad_center))
            return min([pos for _, pos, _ in known_th_data], key=lambda p: p.distance_to(squad_center))

        # 4. Known or visible enemy production / tech structures
        if self.bot.enemy_structures:
            return self.bot.enemy_structures.closest_to(squad_center).position

        if known_structures_data:
            return min([pos for _, pos, _ in known_structures_data], key=lambda p: p.distance_to(squad_center))

        # 5. Systematic intel-weighted sweep of enemy expansion locations
        # Order sweep candidates by stalest last_seen / unexplored expansions
        if not self.search_points:
            expansions = self.bot.expansion_locations_list or [enemy_main]
            expansions_by_dist = sorted(
                expansions, key=lambda p: p.distance_to(enemy_main)
            )
            if len(expansions_by_dist) >= 2:
                natural = expansions_by_dist[0]
                third = expansions_by_dist[1]
                others = expansions_by_dist[2:]
                self.search_points = [natural, third, enemy_main] + others
            else:
                self.search_points = [enemy_main] + expansions_by_dist
            self.search_index = 0

        # Progress sweep point when squad centroid reaches it and it's visible
        if self.search_points:
            cur_idx = self.search_index % len(self.search_points)
            cur_target = self.search_points[cur_idx]
            if squad_center.distance_to(cur_target) < 8 and self.bot.is_visible(cur_target):
                self.search_index = (self.search_index + 1) % len(self.search_points)
                cur_target = self.search_points[self.search_index]
            return cur_target

        return enemy_main

    def update_attack_state(self):
        combat_units = self.get_combat_units()
        if not combat_units:
            self.attacking = False
            self.retreating = False
            self.regroup_started_at = None
            self.attack_squad_tags.clear()
            return

        army_supply = getattr(self.bot, "supply_army", 0)
        if isinstance(army_supply, (int, float)):
            pass
        else:
            army_supply = 0

        total_supply_used = getattr(self.bot, "supply_used", 0)
        if not isinstance(total_supply_used, (int, float)):
            total_supply_used = 0
        threats = self.bot.threats()
        rally = self.get_rally_point()
        defense_threats = self.get_defense_threats()
        strat = getattr(self.bot, "strategy_manager", None)
        timing_supply = getattr(strat, "timing_attack_supply", 24) if strat else 24
        self.attack_supply = timing_supply if isinstance(timing_supply, (int, float)) else 24

        # A local poke must not recall the main squad; lethal/heavy pressure on ANY base does.
        severe_defense_needed = self.should_respond_to_defense(defense_threats)
        if severe_defense_needed:
            self.attacking = False
            self.retreating = False
            self.regroup_started_at = None
            self.attack_squad_tags.clear()
            return

        if self.retreating:
            near_rally = combat_units.closer_than(16, rally)
            if len(near_rally) >= max(1, int(len(combat_units) * 0.75)):
                self.retreating = False
                self.attacking = False
                self.regroup_started_at = None
                self.attack_squad_tags.clear()
                return
            else:
                self.attacking = False
                self.regroup_started_at = None
                self.attack_squad_tags.clear()
                return

        # Prune dead unit tags from squad
        current_combat_tags = {u.tag for u in combat_units}
        self.attack_squad_tags.intersection_update(current_combat_tags)

        if not self.attacking:
            minimum_attack_army = max(16, min(24, self.attack_supply // 5))
            if army_supply < minimum_attack_army or severe_defense_needed:
                self.regroup_started_at = None
                return
            if self.regroup_started_at is None:
                self.regroup_started_at = self.bot.time

            # Timing targets are total supply, not army supply; banked resources or a
            # prolonged regroup can break a spread-out army out of the launch gate.
            near_rally = combat_units.closer_than(16, rally)
            army_center = combat_units.center
            grouped_units = combat_units.closer_than(16, army_center)
            timing_ready = total_supply_used >= self.attack_supply
            can_standard_launch = (
                timing_ready
                and not severe_defense_needed
                and (len(near_rally) >= len(combat_units) * 0.7 or len(grouped_units) >= len(combat_units) * 0.75)
            )
            banked_resources = (
                getattr(self.bot, "minerals", 0) >= 1500
                and getattr(self.bot, "vespene", 0) >= 1000
            )
            regroup_timeout = self.bot.time - self.regroup_started_at >= 30.0
            can_force_launch = (
                total_supply_used >= 185
                or army_supply >= 110
                or banked_resources
                or regroup_timeout
            )

            if can_standard_launch or can_force_launch:
                self.attacking = True
                self.retreating = False
                self.regroup_started_at = None
                self.attack_squad_tags = {
                    u.tag for u in combat_units
                    if can_force_launch or u.distance_to(army_center) <= 18 or u.distance_to(rally) <= 18
                }
        else:
            squad_units = combat_units.filter(lambda u: u.tag in self.attack_squad_tags) if hasattr(combat_units, "filter") else [u for u in combat_units if u.tag in self.attack_squad_tags]

            # Reinforcements join attack squad once they catch up (distance <= 10 from squad center)
            if squad_units:
                squad_center = getattr(squad_units, "center", combat_units.center)
                for u in combat_units:
                    if u.tag not in self.attack_squad_tags and u.distance_to(squad_center) <= 10:
                        self.attack_squad_tags.add(u.tag)
                squad_units = combat_units.filter(lambda u: u.tag in self.attack_squad_tags)
                squad_center = squad_units.center if squad_units else combat_units.center
            else:
                squad_center = combat_units.center

            # Engagement Win Estimation for retreat/push decisions:
            nearby_squad_threats = threats.closer_than(16, squad_center) if hasattr(threats, "closer_than") else []
            squad_supply = sum(self.bot.calculate_supply_cost(u.type_id) for u in squad_units) if squad_units else 0

            retreat_threshold = 0.60
            if army_supply >= 170:
                retreat_threshold = 0.40  # Maxed/near-maxed army presses advantage

            if len(squad_units) < 3 or (squad_supply < self.retreat_supply and total_supply_used < 185):
                # Squad depleted: retreat and reform
                self.attacking = False
                self.retreating = True
                self.attack_squad_tags.clear()
            elif nearby_squad_threats:
                win_ratio = self.estimate_engagement_win_ratio(squad_units, nearby_squad_threats)
                if win_ratio < retreat_threshold:
                    # Clear defeat imminent against local enemy army: retreat to base
                    self.attacking = False
                    self.retreating = True
                    self.attack_squad_tags.clear()

    def get_squad_center(self) -> Point2:
        combat_units = self.get_combat_units()
        if not combat_units:
            return self.get_rally_point()
        if hasattr(combat_units, "filter"):
            squad_units = combat_units.filter(lambda u: u.tag in self.attack_squad_tags)
        else:
            squad_units = [u for u in combat_units if u.tag in self.attack_squad_tags]
        if squad_units:
            return getattr(squad_units, "center", getattr(combat_units, "center", self.get_rally_point()))
        return getattr(combat_units, "center", self.get_rally_point())

    def micro_colossi(self):
        colossi = self.bot.units(UnitTypeId.COLOSSUS)
        if not colossi:
            return

        threats = self._threats()
        defense_threats = self._defense_threats()
        guard = self._rally_point()
        target_destination = self._squad_target()

        for colossus in colossi:
            if self.dodge_hazards(colossus):
                continue
            if self.move_to_retreat(colossus):
                continue
            in_squad = colossus.tag in self.attack_squad_tags
            air_threats = threats.filter(lambda e: e.can_attack_air and colossus.distance_to(e) < 10)
            close_ground_threats = threats.filter(lambda e: not e.is_flying and e.can_attack_ground and colossus.distance_to(e) < 6)
            if colossus.shield_percentage < 0.5 and (air_threats or close_ground_threats):
                danger = air_threats if air_threats else close_ground_threats
                colossus.move(self.bot.retreat_point(colossus, danger, step=5))
                continue

            # In attack range candidates
            in_range_units = [u for u in self.bot.enemy_units if u.is_visible and not u.is_flying and colossus.target_in_range(u)]
            in_range_structures = [s for s in self.bot.enemy_structures if s.is_visible and colossus.target_in_range(s)]

            best_target = self.select_best_target(colossus, in_range_units, in_range_structures)
            if best_target:
                self.issue_attack(colossus, best_target)
            elif self.should_unit_defend(colossus, defense_threats):
                self.issue_defense_order(colossus, defense_threats, threats)
            elif self.attacking and in_squad:
                blocker = self.get_route_destructible(colossus, target_destination)
                colossus.attack(blocker or target_destination)
            else:
                if colossus.distance_to(guard) > 5:
                    colossus.move(guard)

    def micro_voidrays(self):
        voidrays = self.bot.units(UnitTypeId.VOIDRAY)
        if not voidrays:
            return

        threats = self._threats()
        defense_threats = self._defense_threats()
        guard = self._rally_point()
        target_destination = self._squad_target()

        for vr in voidrays:
            if self.dodge_hazards(vr):
                continue
            if self.move_to_retreat(vr):
                continue
            in_squad = vr.tag in self.attack_squad_tags
            armored_threats = threats.filter(lambda e: e.is_armored and vr.distance_to(e) < 7)
            if armored_threats:
                if not vr.has_buff(BuffId.VOIDRAYPRISMATICALIGNMENT) and (self.bot.iteration - self.last_voidray_align_step.get(vr.tag, -999) > 80):
                    vr(AbilityId.EFFECT_VOIDRAYPRISMATICALIGNMENT)
                    self.last_voidray_align_step[vr.tag] = self.bot.iteration

            in_range_units = [u for u in self.bot.enemy_units if u.is_visible and vr.target_in_range(u)]
            in_range_structures = [s for s in self.bot.enemy_structures if s.is_visible and vr.target_in_range(s)]

            best_target = self.select_best_target(vr, in_range_units, in_range_structures)
            if best_target:
                self.issue_attack(vr, best_target)
            elif threats.closer_than(10, vr):
                best_threat = self.select_best_target(vr, threats.closer_than(10, vr), None)
                if best_threat:
                    self.issue_attack(vr, best_threat)
                else:
                    vr.attack(threats.closest_to(vr))
            elif self.should_unit_defend(vr, defense_threats):
                self.issue_defense_order(vr, defense_threats, threats)
            elif self.attacking and in_squad:
                vr.attack(target_destination)
            else:
                if vr.distance_to(guard) > 5:
                    vr.move(guard)

    def micro_tempests(self):
        tempests = self.bot.units(UnitTypeId.TEMPEST)
        if not tempests:
            return

        threats = self._threats()
        defense_threats = self._defense_threats()
        guard = self._rally_point()
        target_destination = self._squad_target()

        for tempest in tempests:
            if self.dodge_hazards(tempest):
                continue
            if self.move_to_retreat(tempest):
                continue
            in_squad = tempest.tag in self.attack_squad_tags
            close_threats = threats.filter(lambda e: tempest.distance_to(e) < 7)
            if close_threats and tempest.shield_percentage < 0.5:
                tempest.move(self.bot.retreat_point(tempest, close_threats, step=5))
                continue

            in_range_units = [u for u in self.bot.enemy_units if u.is_visible and tempest.target_in_range(u)]
            in_range_structures = [s for s in self.bot.enemy_structures if s.is_visible and tempest.target_in_range(s)]

            best_target = self.select_best_target(tempest, in_range_units, in_range_structures)
            if best_target:
                self.issue_attack(tempest, best_target)
            elif threats.closer_than(14, tempest):
                best_threat = self.select_best_target(tempest, threats.closer_than(14, tempest), None)
                if best_threat:
                    self.issue_attack(tempest, best_threat)
                else:
                    tempest.attack(threats.closest_to(tempest))
            elif self.should_unit_defend(tempest, defense_threats):
                self.issue_defense_order(tempest, defense_threats, threats)
            elif self.attacking and in_squad:
                tempest.attack(target_destination)
            else:
                if tempest.distance_to(guard) > 5:
                    tempest.move(guard)

    def micro_carriers(self):
        carriers = self.bot.units(UnitTypeId.CARRIER)
        if not carriers:
            return

        threats = self._threats()
        defense_threats = self._defense_threats()
        guard = self._rally_point()
        target_destination = self._squad_target()

        for carrier in carriers:
            if self.dodge_hazards(carrier):
                continue
            if self.move_to_retreat(carrier):
                continue
            in_squad = carrier.tag in self.attack_squad_tags
            # Build Interceptors continuously
            if (
                not any(order.ability.id == AbilityId.BUILD_INTERCEPTORS for order in carrier.orders)
                and self.bot.can_afford(AbilityId.BUILD_INTERCEPTORS)
            ):
                carrier(AbilityId.BUILD_INTERCEPTORS)

            close_threats = threats.filter(lambda e: carrier.distance_to(e) < 6)
            if close_threats and carrier.shield_percentage < 0.4:
                carrier.move(self.bot.retreat_point(carrier, close_threats, step=4))
                continue

            in_range_units = [u for u in self.bot.enemy_units if u.is_visible and carrier.target_in_range(u)]
            in_range_structures = [s for s in self.bot.enemy_structures if s.is_visible and carrier.target_in_range(s)]

            best_target = self.select_best_target(carrier, in_range_units, in_range_structures)
            if best_target:
                self.issue_attack(carrier, best_target)
            elif threats.closer_than(12, carrier):
                best_threat = self.select_best_target(carrier, threats.closer_than(12, carrier), None)
                if best_threat:
                    self.issue_attack(carrier, best_threat)
                else:
                    carrier.attack(threats.closest_to(carrier))
            elif self.should_unit_defend(carrier, defense_threats):
                self.issue_defense_order(carrier, defense_threats, threats)
            elif self.attacking and in_squad:
                carrier.attack(target_destination)
            else:
                if carrier.distance_to(guard) > 5:
                    carrier.move(guard)

    def micro_high_templars(self):
        hts = self.bot.units(UnitTypeId.HIGHTEMPLAR)
        if not hts:
            return

        guard = self._rally_point()
        squad_center = self.get_squad_center()
        threats = self._threats()
        defense_threats = self._defense_threats()
        combat_units = list(self.get_combat_units())
        has_storm = UpgradeId.PSISTORMTECH in self.bot.state.upgrades
        strat = getattr(self.bot, "strategy_manager", None)
        target_archons = getattr(strat, "target_archons", 2) if strat else 2
        get_effective_archon_target = getattr(strat, "get_effective_archon_target", None) if strat else None
        if callable(get_effective_archon_target):
            target_archons = get_effective_archon_target()
        target_high_templars = getattr(strat, "target_high_templars", 0) if strat else 0
        archon_count = len(self.bot.units(UnitTypeId.ARCHON))

        morphing_tags = {
            ht.tag for ht in hts
            if any(o.ability.id == AbilityId.MORPH_ARCHON for o in ht.orders)
        }
        archon_count += len(morphing_tags) // 2
        hts_to_morph = []
        storm_centers: list[Point2] = []
        feedback_targets: set[int] = set()
        is_terran_mech = (
            getattr(self.bot, "enemy_race", None) == Race.Terran
            and getattr(strat, "threat_mech_armored", False)
        )
        emergency_merge = (
            self.base_defense_active
            and is_terran_mech
            and (self.bot.vespene < 300 or len(hts) >= 3)
            and len(hts) - len(morphing_tags) >= 2
        )
        emergency_archon_target = archon_count + 1 if emergency_merge else archon_count
        if emergency_merge:
            target_archons = max(target_archons, emergency_archon_target)

        for ht in hts:
            if self.dodge_hazards(ht):
                continue
            if self.move_to_retreat(ht):
                continue
            if ht.tag in morphing_tags:
                continue

            in_squad = ht.tag in self.attack_squad_tags
            planned_archons = archon_count + len(hts_to_morph) // 2
            if emergency_merge and planned_archons < emergency_archon_target:
                hts_to_morph.append(ht)
                continue

            # 1. Cast Psionic Storm on densest enemy cluster without friendly-fire waste
            if has_storm and ht.energy >= 75:
                in_range_enemies = [
                    e for e in threats
                    if e.distance_to(ht) < 10 and not (hasattr(e, "has_buff") and e.has_buff(BuffId.PSISTORM))
                ]
                best_storm_center: Point2 | None = None
                best_storm_score: tuple[int, int] = (0, 0)
                for candidate in in_range_enemies:
                    pos = candidate.position
                    if any(pos.distance_to(center) < 2.5 for center in storm_centers):
                        continue
                    hits = sum(1 for e in in_range_enemies if e.distance_to(pos) <= 3.0)
                    if hits < 2:
                        continue
                    friendly_hits = sum(1 for u in combat_units if u.distance_to(pos) <= 2.5)
                    if friendly_hits > hits:
                        continue
                    score = (hits, -friendly_hits)
                    if score > best_storm_score:
                        best_storm_score = score
                        best_storm_center = pos
                if best_storm_center is not None:
                    ht(AbilityId.PSISTORM_PSISTORM, best_storm_center)
                    storm_centers.append(best_storm_center)
                    continue

            # 1b. Cast Feedback on high-energy enemy casters (Medivac, Ghost, Viper, Infestor, Raven, BC, HT, Oracle)
            if ht.energy >= 50:
                feedback_candidates = [
                    e for e in threats
                    if e.tag not in feedback_targets
                    and getattr(e, "type_id", None) in FEEDBACK_TARGET_TYPES
                    and getattr(e, "is_visible", True)
                    and ht.distance_to(e) <= 10.0
                    and (e.energy if isinstance(getattr(e, "energy", 0), (int, float)) else 0) >= 50
                ]
                if feedback_candidates:
                    best_caster = max(feedback_candidates, key=lambda e: e.energy)
                    ht(AbilityId.FEEDBACK_FEEDBACK, best_caster)
                    feedback_targets.add(best_caster.tag)
                    continue

            # 2. Deliberate Archon morph: low energy OR deliberate budget quota
            planned_archons = archon_count + len(hts_to_morph) // 2
            banked_resources = self.bot.minerals >= 1500 and self.bot.vespene >= 1000
            reserved_high_templars = max(0, target_high_templars)
            if emergency_merge or (banked_resources and target_archons > archon_count):
                reserved_high_templars = min(reserved_high_templars, 1)
            available_for_archons = len(hts) - len(morphing_tags) - reserved_high_templars - len(hts_to_morph)
            needs_archon = planned_archons < target_archons and available_for_archons > 0
            low_energy_morph = ht.energy < 50 and target_archons > 0 and planned_archons < target_archons
            if needs_archon or low_energy_morph:
                hts_to_morph.append(ht)
            elif self.should_unit_defend(ht, defense_threats):
                if defense_threats:
                    threats_near = threats.closer_than(15, ht)
                    if threats_near:
                        ht.move(self.bot.retreat_point(ht, threats_near, step=4))
                    else:
                        ht.move(defense_threats.center)
                elif self.defense_target is not None:
                    ht.move(self.defense_target)
            elif self.attacking and in_squad:
                safe_pos = squad_center.towards(self.bot.start_location, 4)
                if ht.distance_to(safe_pos) > 2:
                    ht.move(safe_pos)
            else:
                if ht.distance_to(guard) > 5:
                    ht.move(guard)

        while len(hts_to_morph) >= 2:
            ht1 = hts_to_morph.pop(0)
            partner_idx = min(
                range(len(hts_to_morph)),
                key=lambda idx: ht1.distance_to(hts_to_morph[idx]),
            )
            ht2 = hts_to_morph.pop(partner_idx)
            if ht1.tag != ht2.tag:
                ht1(AbilityId.MORPH_ARCHON)
                ht2(AbilityId.MORPH_ARCHON)
                archon_count += 1

        for ht in hts_to_morph:
            close_threats = threats.closer_than(10, ht)
            if close_threats:
                ht.move(self.bot.retreat_point(ht, close_threats, step=4))
            elif ht.distance_to(guard) > 5:
                ht.move(guard)

    def micro_immortals(self):
        immortals = self.bot.units(UnitTypeId.IMMORTAL)
        if not immortals:
            return

        threats = self._threats()
        defense_threats = self._defense_threats()
        guard = self._rally_point()
        target_destination = self._squad_target()

        for immortal in immortals:
            if self.dodge_hazards(immortal):
                continue
            if self.move_to_retreat(immortal):
                continue
            in_squad = immortal.tag in self.attack_squad_tags
            in_range_units = [u for u in self.bot.enemy_units if u.is_visible and not u.is_flying and immortal.target_in_range(u)]
            in_range_structures = [s for s in self.bot.enemy_structures if s.is_visible and immortal.target_in_range(s)]

            best_target = self.select_best_target(immortal, in_range_units, in_range_structures)
            if best_target:
                if immortal.weapon_cooldown == 0:
                    self.issue_attack(immortal, best_target)
                else:
                    danger = threats.filter(lambda e: e.can_attack_ground and e.distance_to(immortal) < 4.5)
                    if danger:
                        immortal.move(self.bot.retreat_point(immortal, danger, step=3))
                continue
            if threats.closer_than(10, immortal):
                best_threat = self.select_best_target(immortal, threats.closer_than(10, immortal), None)
                if best_threat:
                    self.issue_attack(immortal, best_threat)
                else:
                    immortal.attack(threats.closest_to(immortal))
            elif self.should_unit_defend(immortal, defense_threats):
                self.issue_defense_order(immortal, defense_threats, threats)
            elif self.attacking and in_squad:
                blocker = self.get_route_destructible(immortal, target_destination)
                immortal.attack(blocker or target_destination)
            else:
                if immortal.distance_to(guard) > 5:
                    immortal.move(guard)

    def micro_zealots_and_archons(self):
        frontline = self.bot.units({UnitTypeId.ZEALOT, UnitTypeId.ARCHON})
        if not frontline:
            return

        threats = self._threats()
        defense_threats = self._defense_threats()
        guard = self._rally_point()
        target_destination = self._squad_target()

        for unit in frontline:
            if self.dodge_hazards(unit):
                continue
            if self.move_to_retreat(unit):
                continue
            in_squad = unit.tag in self.attack_squad_tags
            in_range_units = [u for u in self.bot.enemy_units if u.is_visible and not u.is_flying and unit.target_in_range(u)]
            in_range_structures = [s for s in self.bot.enemy_structures if s.is_visible and unit.target_in_range(s)]

            best_target = self.select_best_target(unit, in_range_units, in_range_structures)
            if best_target:
                self.issue_attack(unit, best_target)
            elif threats.closer_than(10, unit):
                best_threat = self.select_best_target(unit, threats.closer_than(10, unit), None)
                if best_threat:
                    self.issue_attack(unit, best_threat)
                else:
                    unit.attack(threats.closest_to(unit))
            elif self.should_unit_defend(unit, defense_threats):
                self.issue_defense_order(unit, defense_threats, threats)
            elif self.attacking and in_squad:
                blocker = self.get_route_destructible(unit, target_destination)
                unit.attack(blocker or target_destination)
            else:
                if unit.distance_to(guard) > 5:
                    unit.move(guard)

    def micro_warp_prism(self):
        prisms = self.bot.units({UnitTypeId.WARPPRISM, UnitTypeId.WARPPRISMPHASING})
        if not prisms:
            return
        prism = prisms.first
        stalkers = self.bot.units(UnitTypeId.STALKER)
        threats = self.bot.threats()
        danger = threats.closer_than(8, prism)

        if self.dodge_hazards(prism):
            return
        if self.retreating:
            if prism.type_id == UnitTypeId.WARPPRISMPHASING:
                prism(AbilityId.MORPH_WARPPRISMTRANSPORTMODE)
            else:
                prism.move(self.get_rally_point())
            return

        # 1. Retreat if under direct fire
        if danger and prism.shield_health_percentage < 0.6:
            if prism.type_id == UnitTypeId.WARPPRISMPHASING:
                prism(AbilityId.MORPH_WARPPRISMTRANSPORTMODE)
            else:
                prism.move(self.bot.retreat_point(prism, threats, step=6))
            return

        # 2. Phasing mode for forward warp-ins during attack
        if self.attacking and stalkers and not danger:
            target_spot = stalkers.center.towards(self.get_squad_target(), 2)
            if prism.type_id == UnitTypeId.WARPPRISMPHASING:
                if prism.distance_to(target_spot) > 8:
                    prism(AbilityId.MORPH_WARPPRISMTRANSPORTMODE)
                return
            if prism.type_id == UnitTypeId.WARPPRISM:
                if prism.distance_to(target_spot) < 3:
                    prism(AbilityId.MORPH_WARPPRISMPHASINGMODE)
                else:
                    prism.move(target_spot)
            return

        # 3. Follow army in transport mode
        if prism.type_id == UnitTypeId.WARPPRISMPHASING and not self.attacking:
            prism(AbilityId.MORPH_WARPPRISMTRANSPORTMODE)
        elif prism.type_id == UnitTypeId.WARPPRISM and stalkers:
            safe_spot = stalkers.center.towards(self.bot.start_location, 4.5)
            if prism.distance_to(safe_spot) > 2:
                prism.move(safe_spot)

    async def micro_sentries(self):
        sentries = self.bot.units(UnitTypeId.SENTRY)
        if not sentries:
            return

        threats = self._threats()
        defense_threats = self._defense_threats()
        guard = self._rally_point()
        target_destination = self._squad_target()
        combat_units = list(self.get_combat_units())

        abilities_by_tag: dict[int, list[AbilityId]] = {}
        eligible_sentries = [
            sentry for sentry in sentries
            if sentry.energy >= 50
        ]
        if eligible_sentries:
            all_abilities = await self.bot.get_available_abilities(eligible_sentries)
            for sentry, abils in zip(eligible_sentries, all_abilities):
                abilities_by_tag[sentry.tag] = abils

        shield_positions = [
            sentry.position for sentry in sentries if sentry.has_buff(BuffId.GUARDIANSHIELD)
        ]
        forcefield_positions: list[Point2] = []
        phoenixes = self.bot.units(UnitTypeId.PHOENIX)
        has_hallucinated_phoenix = any(
            getattr(unit, "is_hallucination", False) for unit in phoenixes
        )

        for sentry in sentries:
            if self.dodge_hazards(sentry):
                continue
            if self.move_to_retreat(sentry):
                continue
            nearby_threats = threats.closer_than(10, sentry)
            abils = abilities_by_tag.get(sentry.tag, [])

            # 1. Guardian Shield during active multi-unit skirmishes
            if (
                AbilityId.GUARDIANSHIELD_GUARDIANSHIELD in abils
                and sentry.energy >= 75
                and not sentry.has_buff(BuffId.GUARDIANSHIELD)
                and not any(sentry.distance_to(pos) < 4.5 for pos in shield_positions)
            ):
                attacking_enemies = [
                    e for e in nearby_threats
                    if e.can_attack_ground and sentry.distance_to(e) <= 9.0
                ]
                nearby_allies = [
                    u for u in combat_units if sentry.distance_to(u) <= 5.0
                ]
                if len(attacking_enemies) >= 2 and len(nearby_allies) >= 2:
                    sentry(AbilityId.GUARDIANSHIELD_GUARDIANSHIELD)
                    shield_positions.append(sentry.position)
                    continue

            # 2. Force Field to split or slow clumps of non-massive ground enemies
            if AbilityId.FORCEFIELD_FORCEFIELD in abils and sentry.energy >= 50:
                ground_enemies = [
                    e for e in nearby_threats
                    if not getattr(e, "is_flying", False)
                    and not getattr(e, "is_massive", False)
                    and e.can_attack_ground
                    and 2.0 <= sentry.distance_to(e) <= 9.0
                ]
                if len(ground_enemies) >= 3:
                    avg_x = sum(e.position.x for e in ground_enemies) / len(ground_enemies)
                    avg_y = sum(e.position.y for e in ground_enemies) / len(ground_enemies)
                    ff_pos = Point2((avg_x, avg_y)).towards(sentry.position, 1.8)
                    if (
                        self.bot.in_map_bounds(ff_pos)
                        and self.bot.in_pathing_grid(ff_pos)
                        and not any(ff_pos.distance_to(p) < 2.8 for p in forcefield_positions)
                    ):
                        sentry(AbilityId.FORCEFIELD_FORCEFIELD, ff_pos)
                        forcefield_positions.append(ff_pos)
                        continue

            # 3. Hallucinated Phoenix for free repeatable scouting when safe
            if (
                AbilityId.HALLUCINATION_PHOENIX in abils
                and sentry.energy >= 75
                and not has_hallucinated_phoenix
                and not nearby_threats
                and self.bot.time - self.last_hallucination_time >= 45.0
            ):
                sentry(AbilityId.HALLUCINATION_PHOENIX)
                has_hallucinated_phoenix = True
                self.last_hallucination_time = self.bot.time
                continue

            best_target = self.select_best_target(sentry, nearby_threats, None)
            if best_target:
                self.issue_attack(sentry, best_target)
            elif self.should_unit_defend(sentry, defense_threats):
                self.issue_defense_order(sentry, defense_threats, threats)
            elif self.attacking and sentry.tag in self.attack_squad_tags:
                blocker = self.get_route_destructible(sentry, target_destination)
                sentry.attack(blocker or target_destination)
            elif sentry.distance_to(guard) > 5:
                sentry.move(guard)

    async def micro_stalkers(self):
        stalkers = self.bot.units(UnitTypeId.STALKER)
        if not stalkers:
            return

        threats = self._threats()
        defense_threats = self._defense_threats()
        guard = self._rally_point()
        target_destination = self._squad_target()

        has_blink = UpgradeId.BLINKTECH in self.bot.state.upgrades
        abilities_by_tag: dict[int, list[AbilityId]] = {}
        if has_blink:
            for stalker, abils in zip(stalkers, await self.bot.get_available_abilities(stalkers)):
                abilities_by_tag[stalker.tag] = abils

        # Identify heavy static/sieged danger zones to prevent suicidal offensive Blinks
        static_threat_types = {
            UnitTypeId.BUNKER,
            UnitTypeId.PLANETARYFORTRESS,
            UnitTypeId.PHOTONCANNON,
            UnitTypeId.SPINECRAWLER,
        }
        static_threat_positions = [
            s.position for s in self.bot.enemy_structures if s.type_id in static_threat_types
        ]

        for stalker in stalkers:
            abils = abilities_by_tag.get(stalker.tag, [])
            can_blink = AbilityId.EFFECT_BLINK_STALKER in abils
            if self.dodge_hazards(stalker, can_blink=can_blink):
                continue
            if self.move_to_retreat(stalker):
                continue

            # 1. Earlier, safer defensive Blink when under fire (avoiding unpathable tiles and static defenses)
            nearby_threats_close = threats.closer_than(9, stalker)
            if can_blink and stalker.shield_percentage < 0.45 and nearby_threats_close:
                retreat_vec = self.bot.retreat_point(stalker, nearby_threats_close, step=7)
                if (
                    self.bot.in_pathing_grid(retreat_vec)
                    and not any(retreat_vec.distance_to(sp) < 6.0 for sp in static_threat_positions)
                ):
                    stalker(AbilityId.EFFECT_BLINK_STALKER, retreat_vec)
                    continue

            # 2. Smart Offensive Blink: STRICTLY unit-only (never buildings), gated by local combat odds & pathable safe landing
            if can_blink and stalker.shield_percentage > 0.75 and self.attacking:
                # STRICTLY unit-only filter (never structures)
                mobile_targets = self.bot.enemy_units.filter(
                    lambda e: e.is_visible
                    and e.type_id not in IGNORED
                    and (not e.is_cloaked or e.is_revealed)
                    and 5.0 < stalker.distance_to(e) < 9.5
                    and (
                        e.type_id in {
                            UnitTypeId.MEDIVAC,
                            UnitTypeId.BANSHEE,
                            UnitTypeId.LIBERATOR,
                            UnitTypeId.RAVEN,
                            UnitTypeId.MUTALISK,
                            UnitTypeId.SIEGETANK,
                            UnitTypeId.SIEGETANKSIEGED,
                            UnitTypeId.DISRUPTOR,
                            UnitTypeId.COLOSSUS,
                            UnitTypeId.VIPER,
                            UnitTypeId.INFESTOR,
                            UnitTypeId.WARPPRISM,
                        }
                        or (e.is_armored and e.health_percentage < 0.4)
                    )
                )
                if mobile_targets:
                    snipe_target = min(mobile_targets, key=lambda e: (e.health + e.shield))
                    landing_pos = stalker.position.towards(snipe_target.position, 6.5)

                    # Ensure landing point is pathable and not right inside heavy static defense/bunkers
                    is_pathable = self.bot.in_pathing_grid(landing_pos)
                    is_safe_landing = is_pathable and not any(landing_pos.distance_to(sp) < 7.0 for sp in static_threat_positions)

                    local_friendly = stalkers.closer_than(12, stalker)
                    local_threats = threats.closer_than(12, snipe_target)
                    local_win_ratio = self.estimate_engagement_win_ratio(local_friendly, local_threats)

                    if is_safe_landing and local_win_ratio >= 1.05:
                        stalker(AbilityId.EFFECT_BLINK_STALKER, landing_pos)
                        continue

            # 3. In-range focus fire
            in_range_units = [u for u in self.bot.enemy_units if u.is_visible and stalker.target_in_range(u)]
            in_range_structures = [s for s in self.bot.enemy_structures if s.is_visible and stalker.target_in_range(s)]

            best_target = self.select_best_target(stalker, in_range_units, in_range_structures)
            if best_target:
                if stalker.weapon_cooldown == 0:
                    self.issue_attack(stalker, best_target)
                else:
                    danger = threats.filter(lambda e: e.can_attack_ground and e.distance_to(stalker) < 5)
                    if danger:
                        stalker.move(self.bot.retreat_point(stalker, danger, step=3))
                    else:
                        self.issue_attack(stalker, best_target)
                continue

            # 4. Approaching targets & Squad movement
            in_squad = stalker.tag in self.attack_squad_tags
            nearby_threats = threats.closer_than(10, stalker)
            if nearby_threats:
                best_threat = self.select_best_target(stalker, nearby_threats, None)
                if best_threat:
                    self.issue_attack(stalker, best_threat)
                else:
                    stalker.attack(nearby_threats.closest_to(stalker))
            elif self.should_unit_defend(stalker, defense_threats):
                self.issue_defense_order(stalker, defense_threats, threats)
            elif self.attacking and in_squad:
                blocker = self.get_route_destructible(stalker, target_destination)
                stalker.attack(blocker or target_destination)
            else:
                if stalker.distance_to(guard) > 5:
                    stalker.move(guard)
