from __future__ import annotations

from typing import TYPE_CHECKING
from sc2.ids.ability_id import AbilityId
from sc2.ids.buff_id import BuffId
from sc2.ids.unit_typeid import UnitTypeId
from sc2.ids.upgrade_id import UpgradeId
from sc2.position import Point2
from sc2.unit import Unit
from sc2.units import Units

if TYPE_CHECKING:
    from bot.alphastar_wannabe import AlphaStarWannabe

IGNORED = {UnitTypeId.LARVA, UnitTypeId.EGG}


class ArmyDirector:
    """Manages squad-based army movements, engagement win estimation, dynamic base defense,
    multi-base expansion attack targeting, and role-specific micro doctrines."""

    def __init__(self, bot: AlphaStarWannabe):
        self.bot = bot
        self.attacking: bool = False
        self.attack_squad_tags: set[int] = set()
        self.attack_supply: int = 24
        self.retreat_supply: int = 8
        self.damage_queued: dict[int, float] = {}
        self.search_points: list[Point2] = []
        self.search_index: int = 0
        self.last_voidray_align_step: dict[int, int] = {}
        self.squad_target: Point2 | None = None

    async def on_step(self, iteration: int):
        self.damage_queued.clear()
        self.update_attack_state()
        self.micro_high_templars()
        self.micro_colossi()
        self.micro_voidrays()
        self.micro_tempests()
        self.micro_carriers()
        self.micro_immortals()
        self.micro_zealots_and_archons()
        self.micro_warp_prism()
        await self.micro_stalkers()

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

        static_def_types = {
            UnitTypeId.BUNKER,
            UnitTypeId.PLANETARYFORTRESS,
            UnitTypeId.PHOTONCANNON,
            UnitTypeId.SPINECRAWLER,
            UnitTypeId.SPORECRAWLER,
            UnitTypeId.MISSILETURRET,
            UnitTypeId.SHIELDBATTERY,
        }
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

        # Record queued damage for the attacker
        unit_dmg_map = {
            UnitTypeId.STALKER: 18.0 if best_target.is_armored else 13.0,
            UnitTypeId.IMMORTAL: 50.0 if best_target.is_armored else 20.0,
            UnitTypeId.COLOSSUS: 20.0 if best_target.is_light else 12.0,
            UnitTypeId.VOIDRAY: 25.0 if best_target.is_armored else 16.0,
            UnitTypeId.TEMPEST: 40.0 if (best_target.is_massive or best_target.is_structure) else 30.0,
            UnitTypeId.CARRIER: 15.0,
            UnitTypeId.ZEALOT: 16.0,
            UnitTypeId.ARCHON: 25.0,
        }
        dmg = unit_dmg_map.get(unit.type_id, 10.0)
        self.damage_queued[best_target.tag] = self.damage_queued.get(best_target.tag, 0.0) + dmg

        return best_target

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

    def get_rally_point(self) -> Point2:
        if self.bot.townhalls.ready:
            # Rally at forward expansion choke
            forward_base = self.bot.townhalls.ready.closest_to(self.bot.enemy_start_locations[0])
            return forward_base.position.towards(self.bot.game_info.map_center, 8)
        return self.bot.start_location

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
            weapon_lvl = (
                (UpgradeId.PROTOSSGROUNDWEAPONSLEVEL3 in upgrades) * 3
                or (UpgradeId.PROTOSSGROUNDWEAPONSLEVEL2 in upgrades) * 2
                or (UpgradeId.PROTOSSGROUNDWEAPONSLEVEL1 in upgrades) * 1
                or 0
            )
            power *= (1.0 + weapon_lvl * 0.10)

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
        threats = self.bot.threats()
        if not threats:
            return threats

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

        return threats.filter(is_threatening)

    def get_squad_target(self) -> Point2:
        """Determines the unified strategic destination for the attack squad using intel-weighted scoring:
        1. Defend home bases if under attack
        2. Prioritize exposed tech/proxies during early/timing windows
        3. Score enemy bases (favoring newer/vulnerable expansions over fortified choke walls)
        4. Known enemy production structures
        5. Route systematic sweeps toward the stalest expansion last_seen timestamps
        """
        defense_threats = self.get_defense_threats()
        if defense_threats:
            return defense_threats.center

        enemy_main = (
            self.bot.enemy_start_locations[0]
            if self.bot.enemy_start_locations
            else self.bot.game_info.map_center
        )
        squad_center = self.get_squad_center()

        enemy_townhall_types = {
            UnitTypeId.COMMANDCENTER,
            UnitTypeId.ORBITALCOMMAND,
            UnitTypeId.PLANETARYFORTRESS,
            UnitTypeId.NEXUS,
            UnitTypeId.HATCHERY,
            UnitTypeId.LAIR,
            UnitTypeId.HIVE,
        }

        supply_used = getattr(self.bot, "supply_used", 0)
        if not isinstance(supply_used, (int, float)):
            supply_used = 0

        # 1. Proxies or forward aggressive tech structures
        known_structures_data = list(self.bot.scout_manager.seen_enemy_structures.values())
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

        # Defense severity check: Only break an active attack push if there is a severe attack (>=3 units or direct threat to townhall)
        severe_defense_needed = len(defense_threats) >= 3 or any(
            defense_threats.closer_than(10, th.position) for th in self.bot.townhalls
        )
        if severe_defense_needed and army_supply < 185:
            self.attacking = False
            self.attack_squad_tags.clear()
            return

        # Prune dead unit tags from squad
        current_combat_tags = {u.tag for u in combat_units}
        self.attack_squad_tags.intersection_update(current_combat_tags)

        if not self.attacking:
            # Check if we should form an attack squad and launch attack
            near_rally = combat_units.closer_than(16, rally)
            army_center = combat_units.center
            grouped_units = combat_units.closer_than(16, army_center)

            # High supply launch override: launch when near maxed (supply_used >= 185 or army_supply >= attack_supply + 30)
            # even if multi-base spread prevents 70%/75% clustering within radius 16.
            can_force_launch = (total_supply_used >= 185) or (army_supply >= self.attack_supply + 30)
            can_standard_launch = (
                army_supply >= self.attack_supply
                and not severe_defense_needed
                and (len(near_rally) >= len(combat_units) * 0.7 or len(grouped_units) >= len(combat_units) * 0.75)
            )

            if can_force_launch or can_standard_launch:
                self.attacking = True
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
                self.attack_squad_tags.clear()
            elif nearby_squad_threats:
                win_ratio = self.estimate_engagement_win_ratio(squad_units, nearby_squad_threats)
                if win_ratio < retreat_threshold:
                    # Clear defeat imminent against local enemy army: retreat to base
                    self.attacking = False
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

        threats = self.bot.threats()
        defense_threats = self.get_defense_threats()
        guard = self.get_rally_point()
        target_destination = self.get_squad_target()

        for colossus in colossi:
            in_squad = colossus.tag in self.attack_squad_tags
            air_threats = threats.filter(lambda e: e.can_attack_air and colossus.distance_to(e) < 10)
            if air_threats and colossus.shield_percentage < 0.5:
                colossus.move(self.bot.retreat_point(colossus, air_threats, step=5))
                continue

            # In attack range candidates
            in_range_units = [u for u in self.bot.enemy_units if u.is_visible and not u.is_flying and colossus.target_in_range(u)]
            in_range_structures = [s for s in self.bot.enemy_structures if s.is_visible and colossus.target_in_range(s)]

            best_target = self.select_best_target(colossus, in_range_units, in_range_structures)
            if best_target:
                colossus.attack(best_target)
            elif defense_threats:
                threats_near = threats.closer_than(15, colossus)
                if threats_near:
                    best_def_target = self.select_best_target(colossus, threats_near, None)
                    if best_def_target:
                        colossus.attack(best_def_target)
                    else:
                        colossus.attack(defense_threats.center)
                else:
                    colossus.attack(defense_threats.center)
            elif self.attacking and in_squad:
                colossus.attack(target_destination)
            else:
                if colossus.distance_to(guard) > 5:
                    colossus.move(guard)

    def micro_voidrays(self):
        voidrays = self.bot.units(UnitTypeId.VOIDRAY)
        if not voidrays:
            return

        threats = self.bot.threats()
        defense_threats = self.get_defense_threats()
        guard = self.get_rally_point()
        target_destination = self.get_squad_target()

        for vr in voidrays:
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
                vr.attack(best_target)
            elif threats.closer_than(10, vr):
                best_threat = self.select_best_target(vr, threats.closer_than(10, vr), None)
                if best_threat:
                    vr.attack(best_threat)
                else:
                    vr.attack(threats.closest_to(vr))
            elif defense_threats:
                vr.attack(defense_threats.center)
            elif self.attacking and in_squad:
                vr.attack(target_destination)
            else:
                if vr.distance_to(guard) > 5:
                    vr.move(guard)

    def micro_tempests(self):
        tempests = self.bot.units(UnitTypeId.TEMPEST)
        if not tempests:
            return

        threats = self.bot.threats()
        defense_threats = self.get_defense_threats()
        guard = self.get_rally_point()
        target_destination = self.get_squad_target()

        for tempest in tempests:
            in_squad = tempest.tag in self.attack_squad_tags
            close_threats = threats.filter(lambda e: tempest.distance_to(e) < 7)
            if close_threats and tempest.shield_percentage < 0.5:
                tempest.move(self.bot.retreat_point(tempest, close_threats, step=5))
                continue

            in_range_units = [u for u in self.bot.enemy_units if u.is_visible and tempest.target_in_range(u)]
            in_range_structures = [s for s in self.bot.enemy_structures if s.is_visible and tempest.target_in_range(s)]

            best_target = self.select_best_target(tempest, in_range_units, in_range_structures)
            if best_target:
                tempest.attack(best_target)
            elif threats.closer_than(14, tempest):
                best_threat = self.select_best_target(tempest, threats.closer_than(14, tempest), None)
                if best_threat:
                    tempest.attack(best_threat)
                else:
                    tempest.attack(threats.closest_to(tempest))
            elif defense_threats:
                tempest.attack(defense_threats.center)
            elif self.attacking and in_squad:
                tempest.attack(target_destination)
            else:
                if tempest.distance_to(guard) > 5:
                    tempest.move(guard)

    def micro_carriers(self):
        carriers = self.bot.units(UnitTypeId.CARRIER)
        if not carriers:
            return

        threats = self.bot.threats()
        defense_threats = self.get_defense_threats()
        guard = self.get_rally_point()
        target_destination = self.get_squad_target()

        for carrier in carriers:
            in_squad = carrier.tag in self.attack_squad_tags
            # Build Interceptors continuously
            if carrier.interceptor_count < 8 and self.bot.can_afford(AbilityId.BUILD_INTERCEPTORS):
                carrier(AbilityId.BUILD_INTERCEPTORS)

            close_threats = threats.filter(lambda e: carrier.distance_to(e) < 6)
            if close_threats and carrier.shield_percentage < 0.4:
                carrier.move(self.bot.retreat_point(carrier, close_threats, step=4))
                continue

            in_range_units = [u for u in self.bot.enemy_units if u.is_visible and carrier.target_in_range(u)]
            in_range_structures = [s for s in self.bot.enemy_structures if s.is_visible and carrier.target_in_range(s)]

            best_target = self.select_best_target(carrier, in_range_units, in_range_structures)
            if best_target:
                carrier.attack(best_target)
            elif threats.closer_than(12, carrier):
                best_threat = self.select_best_target(carrier, threats.closer_than(12, carrier), None)
                if best_threat:
                    carrier.attack(best_threat)
                else:
                    carrier.attack(threats.closest_to(carrier))
            elif defense_threats:
                carrier.attack(defense_threats.center)
            elif self.attacking and in_squad:
                carrier.attack(target_destination)
            else:
                if carrier.distance_to(guard) > 5:
                    carrier.move(guard)

    def micro_high_templars(self):
        hts = self.bot.units(UnitTypeId.HIGHTEMPLAR)
        if not hts:
            return

        guard = self.get_rally_point()
        squad_center = self.get_squad_center()
        threats = self.bot.threats()
        defense_threats = self.get_defense_threats()
        has_storm = UpgradeId.PSISTORMTECH in self.bot.state.upgrades
        strat = getattr(self.bot, "strategy_manager", None)
        target_archons = getattr(strat, "target_archons", 2) if strat else 2
        archon_count = len(self.bot.units(UnitTypeId.ARCHON))

        morphing_tags = {
            ht.tag for ht in hts
            if any(o.ability.id == AbilityId.MORPH_ARCHON for o in ht.orders)
        }
        hts_to_morph = []

        for ht in hts:
            if ht.tag in morphing_tags:
                continue

            in_squad = ht.tag in self.attack_squad_tags
            # 1. Cast Psionic Storm on enemy clusters
            if has_storm and ht.energy >= 75:
                enemy_clusters = threats.filter(lambda e: not e.is_flying and e.distance_to(ht) < 10)
                if enemy_clusters:
                    center_target = enemy_clusters.center
                    if len(enemy_clusters.closer_than(3, center_target)) >= 2:
                        ht(AbilityId.PSISTORM_PSISTORM, center_target)
                        continue

            # 2. Deliberate Archon morph: low energy OR deliberate budget quota
            needs_archon = archon_count < target_archons and len(hts) >= 2
            if ht.energy < 50 or (needs_archon and (not has_storm or ht.energy < 75 or len(hts) > 4)):
                hts_to_morph.append(ht)
            elif defense_threats:
                threats_near = threats.closer_than(15, ht)
                if threats_near:
                    ht.move(self.bot.retreat_point(ht, threats_near, step=4))
                else:
                    ht.move(defense_threats.center)
            elif self.attacking and in_squad:
                safe_pos = squad_center.towards(self.bot.start_location, 4)
                if ht.distance_to(safe_pos) > 2:
                    ht.move(safe_pos)
            else:
                if ht.distance_to(guard) > 5:
                    ht.move(guard)

        while len(hts_to_morph) >= 2:
            ht1 = hts_to_morph.pop(0)
            ht2 = hts_to_morph.pop(0)
            if ht1.tag != ht2.tag:
                ht1(AbilityId.MORPH_ARCHON, target=ht2)
                ht2(AbilityId.MORPH_ARCHON, target=ht1)
                archon_count += 1

    def micro_immortals(self):
        immortals = self.bot.units(UnitTypeId.IMMORTAL)
        if not immortals:
            return

        threats = self.bot.threats()
        defense_threats = self.get_defense_threats()
        guard = self.get_rally_point()
        target_destination = self.get_squad_target()

        for immortal in immortals:
            in_squad = immortal.tag in self.attack_squad_tags
            in_range_units = [u for u in self.bot.enemy_units if u.is_visible and not u.is_flying and immortal.target_in_range(u)]
            in_range_structures = [s for s in self.bot.enemy_structures if s.is_visible and immortal.target_in_range(s)]

            best_target = self.select_best_target(immortal, in_range_units, in_range_structures)
            if immortal.weapon_cooldown == 0 and best_target:
                immortal.attack(best_target)
            elif threats.closer_than(10, immortal):
                best_threat = self.select_best_target(immortal, threats.closer_than(10, immortal), None)
                if best_threat:
                    immortal.attack(best_threat)
                else:
                    immortal.attack(threats.closest_to(immortal))
            elif defense_threats:
                immortal.attack(defense_threats.center)
            elif self.attacking and in_squad:
                immortal.attack(target_destination)
            else:
                if immortal.distance_to(guard) > 5:
                    immortal.move(guard)

    def micro_zealots_and_archons(self):
        frontline = self.bot.units({UnitTypeId.ZEALOT, UnitTypeId.ARCHON})
        if not frontline:
            return

        threats = self.bot.threats()
        defense_threats = self.get_defense_threats()
        guard = self.get_rally_point()
        target_destination = self.get_squad_target()

        for unit in frontline:
            in_squad = unit.tag in self.attack_squad_tags
            in_range_units = [u for u in self.bot.enemy_units if u.is_visible and not u.is_flying and unit.target_in_range(u)]
            in_range_structures = [s for s in self.bot.enemy_structures if s.is_visible and unit.target_in_range(s)]

            best_target = self.select_best_target(unit, in_range_units, in_range_structures)
            if best_target:
                unit.attack(best_target)
            elif threats.closer_than(10, unit):
                best_threat = self.select_best_target(unit, threats.closer_than(10, unit), None)
                if best_threat:
                    unit.attack(best_threat)
                else:
                    unit.attack(threats.closest_to(unit))
            elif defense_threats:
                unit.attack(defense_threats.center)
            elif self.attacking and in_squad:
                unit.attack(target_destination)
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

    async def micro_stalkers(self):
        stalkers = self.bot.units(UnitTypeId.STALKER)
        if not stalkers:
            return

        enemies = (self.bot.enemy_units + self.bot.enemy_structures).filter(
            lambda e: e.type_id not in IGNORED and (not e.is_cloaked or e.is_revealed)
        )
        threats = self.bot.threats()
        defense_threats = self.get_defense_threats()
        guard = self.get_rally_point()
        target_destination = self.get_squad_target()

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

            # 1. Earlier, safer defensive Blink when under fire
            nearby_threats_close = threats.closer_than(9, stalker)
            if can_blink and stalker.shield_percentage < 0.45 and nearby_threats_close:
                retreat_vec = self.bot.retreat_point(stalker, nearby_threats_close, step=7)
                stalker(AbilityId.EFFECT_BLINK_STALKER, retreat_vec)
                continue

            # 2. Smart Offensive Blink: STRICTLY unit-only (never buildings), gated by local combat odds & pathable safe landing
            if can_blink and stalker.shield_percentage > 0.75 and self.attacking:
                # STRICTLY unit-only filter (never structures)
                mobile_targets = self.bot.enemy_units.filter(
                    lambda e: e.type_id not in IGNORED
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
                    stalker.attack(best_target)
                else:
                    danger = threats.filter(lambda e: e.can_attack_ground and e.distance_to(stalker) < 5)
                    if danger:
                        stalker.move(self.bot.retreat_point(stalker, danger, step=3))
                    else:
                        stalker.attack(best_target)
                continue

            # 4. Approaching targets & Squad movement
            in_squad = stalker.tag in self.attack_squad_tags
            nearby_threats = threats.closer_than(10, stalker)
            if nearby_threats:
                best_threat = self.select_best_target(stalker, nearby_threats, None)
                if best_threat:
                    stalker.attack(best_threat)
                else:
                    stalker.attack(nearby_threats.closest_to(stalker))
            elif defense_threats:
                stalker.attack(defense_threats.center)
            elif self.attacking and in_squad:
                stalker.attack(target_destination)
            else:
                if stalker.distance_to(guard) > 5:
                    stalker.move(guard)

    def focus_fire(self, stalker: Unit, in_range: Units):
        """Shoot the most urgent, weakest target that isn't already dead this step."""
        damage = 18.0 if any(e.is_armored for e in in_range) else 13.0

        def effective_hp(e: Unit) -> float:
            return (e.health + e.shield) - self.damage_queued.get(e.tag, 0.0)

        alive = in_range.filter(lambda e: effective_hp(e) > 0)
        pool = alive or in_range

        priority_types = {
            UnitTypeId.SIEGETANKSIEGED,
            UnitTypeId.COLOSSUS,
            UnitTypeId.MEDIVAC,
            UnitTypeId.BANSHEE,
            UnitTypeId.MUTALISK,
            UnitTypeId.VOIDRAY,
            UnitTypeId.LIBERATOR,
        }
        target = min(pool, key=lambda e: (e.type_id not in priority_types, effective_hp(e)))

        self.damage_queued[target.tag] = self.damage_queued.get(target.tag, 0.0) + damage
        stalker.attack(target)
