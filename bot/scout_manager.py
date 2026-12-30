from __future__ import annotations

from typing import TYPE_CHECKING
from sc2.ids.unit_typeid import UnitTypeId
from sc2.position import Point2

if TYPE_CHECKING:
    from bot.alphastar_wannabe import AlphaStarWannabe


class ScoutManager:
    """Manages early scouting, rotating observer reconnaissance across enemy bases,
    and maintains a persistent memory ledger of all seen enemy structures and units with timestamps,
    tracking timings, gas counts, expansions, and rush/proxy indicators."""

    def __init__(self, bot: AlphaStarWannabe):
        self.bot = bot
        self.scout_tag: int | None = None
        self.scout_died_time: float = -999.0  # Cooldown tracker so we don't immediately send a new probe
        self.probe_waypoints: list[Point2] = []
        self.current_waypoint_idx: int = 0

        # Memory ledger: tag -> (type_id, position, time_last_seen)
        self.seen_enemy_structures: dict[int, tuple[UnitTypeId, Point2, float]] = {}
        self.seen_enemy_units: dict[int, tuple[UnitTypeId, Point2, float]] = {}
        self.enemy_expansion_locations: list[Point2] = []

        # Scouting Intelligence & Timing Directives
        self.enemy_natural_time: float | None = None
        self.is_enemy_fast_expand: bool = False
        self.is_enemy_one_base: bool = False
        self.enemy_gas_count: int = 0
        self.enemy_gas_first_seen: float | None = None
        self.proxy_detected: bool = False
        self.rush_detected: bool = False

        # Production structure counts (active within TTL)
        self.enemy_barracks_count: int = 0
        self.enemy_factory_count: int = 0
        self.enemy_starport_count: int = 0
        self.enemy_gateway_count: int = 0
        self.enemy_stargate_count: int = 0
        self.enemy_robo_count: int = 0
        self.enemy_dark_shrine_seen: bool = False
        self.enemy_spire_seen: bool = False
        self.enemy_twilight_seen: bool = False

        # Tech & composition indicators
        self.detected_bio: bool = False
        self.detected_mech_armored: bool = False
        self.detected_air: bool = False
        self.detected_cloak: bool = False

    async def on_step(self, iteration: int):
        self.update_enemy_ledger()
        self.analyze_enemy_tech()
        await self.scout_probe()
        self.micro_observers()

    def get_active_structures(self, ttl: float = 180.0) -> list[tuple[UnitTypeId, Point2, float]]:
        cur = self.bot.time
        return [data for data in self.seen_enemy_structures.values() if cur - data[2] <= ttl]

    def get_active_units(self, ttl: float = 120.0) -> list[tuple[UnitTypeId, Point2, float]]:
        cur = self.bot.time
        return [data for data in self.seen_enemy_units.values() if cur - data[2] <= ttl]

    def update_enemy_ledger(self):
        current_time = self.bot.time
        enemy_main = (
            self.bot.enemy_start_locations[0]
            if self.bot.enemy_start_locations
            else self.bot.game_info.map_center
        )

        # 1. Update structure ledger
        for structure in self.bot.enemy_structures:
            self.seen_enemy_structures[structure.tag] = (
                structure.type_id,
                structure.position,
                current_time,
            )

        # 2. Update unit ledger
        for enemy in self.bot.enemy_units:
            self.seen_enemy_units[enemy.tag] = (
                enemy.type_id,
                enemy.position,
                current_time,
            )

        # 3. Clean up destroyed or expired units/structures
        known_structure_tags = list(self.seen_enemy_structures.keys())
        for tag in known_structure_tags:
            _, pos, _ = self.seen_enemy_structures[tag]
            if self.bot.is_visible(pos):
                if not any(s.tag == tag for s in self.bot.enemy_structures):
                    del self.seen_enemy_structures[tag]

        known_unit_tags = list(self.seen_enemy_units.keys())
        for tag in known_unit_tags:
            _, pos, last_seen = self.seen_enemy_units[tag]
            if self.bot.is_visible(pos) and not any(u.tag == tag for u in self.bot.enemy_units):
                del self.seen_enemy_units[tag]
            elif current_time - last_seen > 120.0:
                del self.seen_enemy_units[tag]

        # 4. Intelligence & Timing Analysis
        active_structures = self.get_active_structures(ttl=180.0)
        active_types = [t for t, _, _ in active_structures]

        # Production & tech structure counts
        self.enemy_barracks_count = active_types.count(UnitTypeId.BARRACKS)
        self.enemy_factory_count = active_types.count(UnitTypeId.FACTORY)
        self.enemy_starport_count = active_types.count(UnitTypeId.STARPORT)
        self.enemy_gateway_count = active_types.count(UnitTypeId.GATEWAY) + active_types.count(UnitTypeId.WARPGATE)
        self.enemy_stargate_count = active_types.count(UnitTypeId.STARGATE)
        self.enemy_robo_count = active_types.count(UnitTypeId.ROBOTICSFACILITY)
        self.enemy_dark_shrine_seen = UnitTypeId.DARKSHRINE in active_types
        self.enemy_spire_seen = UnitTypeId.SPIRE in active_types or UnitTypeId.GREATERSPIRE in active_types
        self.enemy_twilight_seen = UnitTypeId.TWILIGHTCOUNCIL in active_types

        # Gas Count & Timing
        gas_types = {UnitTypeId.REFINERY, UnitTypeId.ASSIMILATOR, UnitTypeId.EXTRACTOR}
        self.enemy_gas_count = sum(1 for t in active_types if t in gas_types)
        if self.enemy_gas_count > 0 and self.enemy_gas_first_seen is None:
            self.enemy_gas_first_seen = current_time

        # Enemy Townhall Expansion Tracking (Natural expand timing)
        townhall_types = {
            UnitTypeId.COMMANDCENTER,
            UnitTypeId.ORBITALCOMMAND,
            UnitTypeId.PLANETARYFORTRESS,
            UnitTypeId.NEXUS,
            UnitTypeId.HATCHERY,
            UnitTypeId.LAIR,
            UnitTypeId.HIVE,
        }
        for t, pos, time_seen in active_structures:
            if t in townhall_types and pos.distance_to(enemy_main) > 15:
                if self.enemy_natural_time is None:
                    self.enemy_natural_time = time_seen
                    if time_seen <= 195.0:
                        self.is_enemy_fast_expand = True

        # Proxy Detection: Any enemy tech/production structure closer to our base than enemy main
        my_start = self.bot.start_location
        for t, pos, _ in active_structures:
            if t not in townhall_types:
                if pos.distance_to(my_start) < pos.distance_to(enemy_main) - 15:
                    self.proxy_detected = True

        # Rush / 1-Base Aggression Indicators (requires confirmed aggressive indicators, not just time)
        if 120.0 <= current_time < 330.0:
            if self.enemy_natural_time is None:
                has_rush_structures = (
                    self.proxy_detected
                    or self.enemy_dark_shrine_seen
                    or self.enemy_barracks_count >= 3
                    or (self.enemy_barracks_count >= 2 and current_time < 220.0)
                    or self.enemy_gateway_count >= 3
                    or (self.enemy_gateway_count >= 2 and current_time < 220.0)
                    or (self.enemy_gas_count >= 2 and current_time < 200.0)
                )
                if has_rush_structures:
                    self.is_enemy_one_base = True
                    self.rush_detected = True
                else:
                    self.is_enemy_one_base = False
                    self.rush_detected = False
            else:
                self.is_enemy_one_base = False
                if not self.proxy_detected:
                    self.rush_detected = False
        elif current_time >= 330.0:
            # Beyond early game, clear early rush flags unless active proxy threats remain
            self.is_enemy_one_base = False
            if not self.proxy_detected:
                self.rush_detected = False

    def analyze_enemy_tech(self):
        active_structures = self.get_active_structures(ttl=180.0)
        active_units = self.get_active_units(ttl=120.0)
        seen_structure_types = {t for t, _, _ in active_structures}
        seen_unit_types = {t for t, _, _ in active_units}
        all_active = seen_structure_types.union(seen_unit_types)

        # 1. Bio Detection (Marines, Marauders, Medivacs, Hydralisks)
        bio_indicators = {
            UnitTypeId.BARRACKS,
            UnitTypeId.BARRACKSREACTOR,
            UnitTypeId.BARRACKSTECHLAB,
            UnitTypeId.MARINE,
            UnitTypeId.MARAUDER,
            UnitTypeId.MEDIVAC,
            UnitTypeId.HYDRALISK,
            UnitTypeId.HYDRALISKDEN,
        }
        self.detected_bio = any(t in all_active for t in bio_indicators)

        # 2. Mech / Armored Detection (Factory, Armory, Tanks, Thors, Roaches, Immortals, Stalkers)
        mech_indicators = {
            UnitTypeId.FACTORY,
            UnitTypeId.ARMORY,
            UnitTypeId.SIEGETANK,
            UnitTypeId.SIEGETANKSIEGED,
            UnitTypeId.THOR,
            UnitTypeId.CYCLONE,
            UnitTypeId.HELLION,
            UnitTypeId.HELLIONTANK,
            UnitTypeId.ROACH,
            UnitTypeId.RAVAGER,
            UnitTypeId.ULTRALISK,
            UnitTypeId.ROBOTICSFACILITY,
            UnitTypeId.IMMORTAL,
        }
        self.detected_mech_armored = any(t in all_active for t in mech_indicators)

        # 3. Air Threat Detection
        air_indicators = {
            UnitTypeId.STARPORT,
            UnitTypeId.SPIRE,
            UnitTypeId.GREATERSPIRE,
            UnitTypeId.STARGATE,
            UnitTypeId.FLEETBEACON,
            UnitTypeId.BANSHEE,
            UnitTypeId.BATTLECRUISER,
            UnitTypeId.LIBERATOR,
            UnitTypeId.CARRIER,
            UnitTypeId.TEMPEST,
            UnitTypeId.VOIDRAY,
            UnitTypeId.ORACLE,
            UnitTypeId.PHOENIX,
            UnitTypeId.MUTALISK,
            UnitTypeId.CORRUPTOR,
            UnitTypeId.BROODLORD,
        }
        self.detected_air = any(t in all_active for t in air_indicators)

        # 4. Cloak / Stealth / Mine Detection
        cloak_indicators = {
            UnitTypeId.DARKSHRINE,
            UnitTypeId.DARKTEMPLAR,
            UnitTypeId.GHOSTACADEMY,
            UnitTypeId.GHOST,
            UnitTypeId.BANSHEE,
            UnitTypeId.LURKERDENMP,
            UnitTypeId.LURKERMP,
            UnitTypeId.LURKERMPBURROWED,
            UnitTypeId.WIDOWMINE,
            UnitTypeId.WIDOWMINEBURROWED,
        }
        self.detected_cloak = (
            any(t in all_active for t in cloak_indicators)
            or any(u.is_cloaked for u in self.bot.threats())
            or self.enemy_dark_shrine_seen
        )

    async def scout_probe(self):
        current_time = self.bot.time
        enemy_start_locs = self.bot.enemy_start_locations or []
        if not enemy_start_locs:
            return

        # Initialize waypoint queue:
        # Prioritize all candidate enemy_start_locations first (crucial for 4-player maps like Honorgrounds/CactusValley),
        # followed by the expansion locations ordered by distance from candidate start locations.
        if not self.probe_waypoints:
            primary_enemy_base = enemy_start_locs[0]
            self.enemy_expansion_locations = sorted(
                self.bot.expansion_locations_list,
                key=lambda p: p.distance_to(primary_enemy_base),
            )
            # Waypoints: all enemy start locations first, then expansions
            other_starts = [loc for loc in enemy_start_locs if loc != primary_enemy_base]
            self.probe_waypoints = [primary_enemy_base] + other_starts + self.enemy_expansion_locations
            self.current_waypoint_idx = 0

        # Check if enemy main structure has been confirmed
        enemy_townhall_types = {
            UnitTypeId.COMMANDCENTER,
            UnitTypeId.ORBITALCOMMAND,
            UnitTypeId.PLANETARYFORTRESS,
            UnitTypeId.NEXUS,
            UnitTypeId.HATCHERY,
            UnitTypeId.LAIR,
            UnitTypeId.HIVE,
        }
        enemy_main_confirmed = any(
            t in enemy_townhall_types or t in {UnitTypeId.BARRACKS, UnitTypeId.GATEWAY, UnitTypeId.SPAWNINGPOOL}
            for t, _, _ in self.seen_enemy_structures.values()
        )

        # Retry cooldown: if enemy main is NOT yet confirmed, retry with shorter cooldown (~25s)
        # If enemy main IS confirmed, use longer cooldown (90s)
        retry_cd = 25.0 if not enemy_main_confirmed else 90.0

        # Send early probe scout around 19-20 supply
        if (
            self.bot.supply_workers >= 19
            and self.scout_tag is None
            and current_time < 220.0
            and (current_time - self.scout_died_time >= retry_cd)
            and (not enemy_main_confirmed or self.enemy_natural_time is None or current_time < 160.0)
        ):
            probes = self.bot.workers.gathering
            if probes:
                scout = probes.closest_to(self.bot.start_location)
                self.scout_tag = scout.tag

        if self.scout_tag is not None:
            scout = self.bot.workers.find_by_tag(self.scout_tag)
            if not scout:
                # Scout was killed
                self.scout_tag = None
                self.scout_died_time = current_time
                return

            # Probe Scout Retirement:
            # - Retire if both main and natural are confirmed
            # - DO NOT retire solely on natural_time + 15s if enemy main structure was not confirmed
            # - Hard safety cap at ~220s so probe always returns before mid-game
            should_retire = (
                (enemy_main_confirmed and self.enemy_natural_time is not None and current_time > self.enemy_natural_time + 15.0)
                or current_time >= 220.0
                or (enemy_main_confirmed and self.current_waypoint_idx >= len(self.probe_waypoints))
            )
            if should_retire:
                self.scout_tag = None
                if hasattr(self.bot, "debug_chat"):
                    self.bot.debug_chat("SCOUT", f"Probe scout retired to mining @ {self.bot.time_formatted}")
                if self.bot.townhalls.ready:
                    closest_th = self.bot.townhalls.ready.closest_to(scout)
                    minerals = self.bot.mineral_field.closer_than(10, closest_th)
                    if minerals:
                        scout.gather(minerals.closest_to(closest_th))
                    else:
                        scout.move(closest_th.position)
                return

            threats = self.bot.threats()
            close_threats = threats.closer_than(5, scout)
            if scout.shield_health_percentage < 0.35 and close_threats:
                scout.move(self.bot.retreat_point(scout, close_threats, step=5))
            else:
                # Follow waypoint queue across enemy bases
                target = self.probe_waypoints[self.current_waypoint_idx % len(self.probe_waypoints)]
                if scout.distance_to(target) < 6:
                    self.current_waypoint_idx += 1
                    if self.current_waypoint_idx < len(self.probe_waypoints):
                        target = self.probe_waypoints[self.current_waypoint_idx]
                    else:
                        if enemy_main_confirmed:
                            self.scout_tag = None
                            if self.bot.townhalls.ready:
                                closest_th = self.bot.townhalls.ready.closest_to(scout)
                                minerals = self.bot.mineral_field.closer_than(10, closest_th)
                                if minerals:
                                    scout.gather(minerals.closest_to(closest_th))
                            return
                        else:
                            # Loop waypoints if not yet confirmed
                            self.current_waypoint_idx = 0
                            target = self.probe_waypoints[0]
                scout.move(target)

    def micro_observers(self):
        observers = self.bot.units(UnitTypeId.OBSERVER)
        if not observers:
            return

        if not self.bot.enemy_start_locations:
            return

        enemy_main = self.bot.enemy_start_locations[0]
        if not self.enemy_expansion_locations:
            self.enemy_expansion_locations = sorted(
                self.bot.expansion_locations_list,
                key=lambda p: p.distance_to(enemy_main),
            )

        combat_units = self.bot.units({
            UnitTypeId.STALKER,
            UnitTypeId.IMMORTAL,
            UnitTypeId.ZEALOT,
            UnitTypeId.COLOSSUS,
            UnitTypeId.ARCHON,
            UnitTypeId.HIGHTEMPLAR,
            UnitTypeId.VOIDRAY,
        })
        army_center = combat_units.center if combat_units else self.bot.start_location
        threats = self.bot.threats()

        # Observer Assignment:
        # Observer 0: Follow the main army / combat ball (mobile detection and lead vision)
        # Observer 1+: Dedicated reconnaissance rotating continuously around enemy bases
        for idx, obs in enumerate(observers):
            air_threats = threats.filter(lambda e: e.can_attack_air and obs.distance_to(e) < 8.5)
            if air_threats:
                obs.move(self.bot.retreat_point(obs, air_threats, step=6))
                continue

            if idx == 0:
                # Army detector: Lead slightly ahead of army centroid towards enemy
                lead_pos = army_center.towards(enemy_main, 4)
                if obs.distance_to(lead_pos) > 2.5:
                    obs.move(lead_pos)
            else:
                # Base scout: Continuous rotation across enemy main and all expansion locations
                recon_waypoints = [enemy_main] + self.enemy_expansion_locations
                waypoint_step_time = 12.0  # seconds per base
                target_idx = int(self.bot.time / waypoint_step_time + idx) % len(recon_waypoints)
                target_pos = recon_waypoints[target_idx]
                if obs.distance_to(target_pos) > 3.0:
                    obs.move(target_pos)
