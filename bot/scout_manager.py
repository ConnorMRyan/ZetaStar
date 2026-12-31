from __future__ import annotations

from typing import TYPE_CHECKING
from sc2.ids.unit_typeid import UnitTypeId
from sc2.position import Point2

from bot.common import TOWNHALL_TYPES

if TYPE_CHECKING:
    from bot.alphastar_wannabe import AlphaStarWannabe


class ScoutManager:
    """Manages early scouting, rotating observer reconnaissance across enemy bases,
    and maintains a persistent memory ledger of all seen enemy structures and units with timestamps,
    tracking timings, gas counts, expansions, and rush/proxy indicators."""

    def __init__(self, bot: AlphaStarWannabe):
        self.bot = bot
        self.scout_tag: int | None = None
        self.scout_died_time: float = -999.0
        self.probe_scout_dispatched: bool = False
        self.probe_scout_start_time: float | None = None
        self.probe_scout_timeout: float = 180.0
        self.last_probe_end_reason: str | None = None
        self.last_probe_log_reason: str | None = None
        self.enemy_natural_confirmed: bool = False
        self.natural_confirmation_logged: bool = False
        self.observer_recon_started_at: float | None = None
        self.probe_waypoints: list[Point2] = []
        self.current_waypoint_idx: int = 0

        # Memory ledger: tag -> (type_id, position, time_last_seen)
        self.seen_enemy_structures: dict[int, tuple[UnitTypeId, Point2, float]] = {}
        self.seen_enemy_units: dict[int, tuple[UnitTypeId, Point2, float]] = {}
        self.last_seen_enemy_structures: dict[int, tuple[UnitTypeId, float]] = {}
        self.last_seen_enemy_units: dict[int, tuple[UnitTypeId, float]] = {}
        self.enemy_expansion_locations: list[Point2] = []
        self.enemy_main_location: Point2 | None = None
        self.enemy_base_seen: bool = False
        self.enemy_base_locations: set[Point2] = set()
        self.cleared_enemy_base_locations: set[Point2] = set()
        self.enemy_base_search_complete: bool = False
        self._sorted_expansion_origin: Point2 | None = None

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

        # Cloak indicator (used by observer recon)
        self.detected_cloak: bool = False

    async def on_step(self, iteration: int):
        self.update_enemy_ledger()
        self.analyze_enemy_tech()
        await self.scout_probe()
        self.micro_observers()
        self.micro_hallucinated_phoenixes()

    def get_active_structures(self, ttl: float = 180.0) -> list[tuple[UnitTypeId, Point2, float]]:
        cur = self.bot.time
        return [data for data in self.seen_enemy_structures.values() if cur - data[2] <= ttl]

    def get_active_units(self, ttl: float = 120.0) -> list[tuple[UnitTypeId, Point2, float]]:
        cur = self.bot.time
        return [data for data in self.seen_enemy_units.values() if cur - data[2] <= ttl]

    def get_enemy_composition_status(self) -> str:
        current_sightings = self.get_active_units(ttl=120.0) + self.get_active_structures(ttl=180.0)
        if current_sightings:
            counts: dict[str, int] = {}
            for type_id, _, _ in current_sightings:
                counts[type_id.name] = counts.get(type_id.name, 0) + 1
            composition = ", ".join(f"{count} {name}" for name, count in sorted(counts.items()))
            return f"Current intel: {composition}"

        historical_sightings = list(self.last_seen_enemy_units.values()) + list(self.last_seen_enemy_structures.values())
        if not historical_sightings:
            return "None scouted"

        counts = {}
        for type_id, _ in historical_sightings:
            counts[type_id.name] = counts.get(type_id.name, 0) + 1
        latest_seen = max(last_seen for _, last_seen in historical_sightings)
        age = max(0, int(self.bot.time - latest_seen))
        composition = ", ".join(f"{count} {name}" for name, count in sorted(counts.items()))
        return f"Last seen {age}s ago: {composition}"

    def get_enemy_main_location(self) -> Point2 | None:
        if self.enemy_main_location is not None:
            return self.enemy_main_location

        enemy_starts = self.bot.enemy_start_locations or []
        if not enemy_starts:
            return None

        for type_id, position, _ in self.get_active_structures():
            closest_start = min(enemy_starts, key=lambda start: position.distance_to(start))
            if position.distance_to(closest_start) <= 15:
                self.enemy_main_location = closest_start
                if type_id in TOWNHALL_TYPES:
                    self.enemy_base_seen = True
                return self.enemy_main_location
        return None

    def update_enemy_ledger(self):
        current_time = self.bot.time

        # 1. Update structure ledger
        visible_structure_tags = set()
        visible_townhalls = []
        for structure in self.bot.enemy_structures:
            if not structure.is_visible:
                continue
            visible_structure_tags.add(structure.tag)
            self.seen_enemy_structures[structure.tag] = (
                structure.type_id,
                structure.position,
                current_time,
            )
            self.last_seen_enemy_structures[structure.tag] = (structure.type_id, current_time)
            if structure.type_id in TOWNHALL_TYPES:
                self.enemy_base_seen = True
                self.enemy_base_locations.add(structure.position)
                self.cleared_enemy_base_locations.discard(structure.position)
                visible_townhalls.append(structure)

        # 2. Update unit ledger
        visible_unit_tags = set()
        for enemy in self.bot.enemy_units:
            if not enemy.is_visible:
                continue
            visible_unit_tags.add(enemy.tag)
            self.seen_enemy_units[enemy.tag] = (
                enemy.type_id,
                enemy.position,
                current_time,
            )
            self.last_seen_enemy_units[enemy.tag] = (enemy.type_id, current_time)

        # 3. Clean up destroyed or expired units/structures
        known_structure_tags = list(self.seen_enemy_structures.keys())
        for tag in known_structure_tags:
            _, pos, _ = self.seen_enemy_structures[tag]
            if self.bot.is_visible(pos):
                if tag not in visible_structure_tags:
                    del self.seen_enemy_structures[tag]

        known_unit_tags = list(self.seen_enemy_units.keys())
        for tag in known_unit_tags:
            _, pos, last_seen = self.seen_enemy_units[tag]
            if self.bot.is_visible(pos) and tag not in visible_unit_tags:
                del self.seen_enemy_units[tag]
            elif current_time - last_seen > 120.0:
                del self.seen_enemy_units[tag]

        for position in self.enemy_base_locations:
            if self.bot.is_visible(position):
                if any(position.distance_to(townhall.position) < 10 for townhall in visible_townhalls):
                    self.cleared_enemy_base_locations.discard(position)
                else:
                    self.cleared_enemy_base_locations.add(position)

        self.enemy_base_search_complete = bool(self.enemy_base_locations) and (
            self.enemy_base_locations.issubset(self.cleared_enemy_base_locations)
        )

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

        # Gas Count & Timing
        gas_types = {UnitTypeId.REFINERY, UnitTypeId.ASSIMILATOR, UnitTypeId.EXTRACTOR}
        self.enemy_gas_count = sum(1 for t in active_types if t in gas_types)
        if self.enemy_gas_count > 0 and self.enemy_gas_first_seen is None:
            self.enemy_gas_first_seen = current_time

        # Enemy Townhall Expansion Tracking (Natural expand timing)
        enemy_main = self.get_enemy_main_location()
        has_active_natural = False
        for t, pos, time_seen in active_structures:
            if t in TOWNHALL_TYPES and enemy_main is not None:
                dist_from_main = pos.distance_to(enemy_main)
                if 15 < dist_from_main <= 60:
                    has_active_natural = True
                    if self.enemy_natural_time is None:
                        self.enemy_natural_time = time_seen
                        if time_seen <= 195.0:
                            self.is_enemy_fast_expand = True
                    self.enemy_natural_confirmed = True

        # Proxy Detection: Any enemy tech/production structure closer to our base than enemy main
        my_start = self.bot.start_location
        enemy_starts = self.bot.enemy_start_locations or []
        self.proxy_detected = any(
            t not in TOWNHALL_TYPES
            and enemy_starts
            and pos.distance_to(my_start)
            < min(pos.distance_to(start) for start in enemy_starts) - 15
            for t, pos, _ in active_structures
        )

        # Rush / 1-Base Aggression Indicators (requires confirmed aggressive indicators, not just time)
        if 120.0 <= current_time < 330.0:
            if not has_active_natural:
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
        all_active = {t for t, _, _ in active_structures} | {t for t, _, _ in active_units}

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

        if self.scout_tag is not None or self.scout_died_time > -999.0:
            self.probe_scout_dispatched = True

        if self.enemy_natural_confirmed and not self.natural_confirmation_logged:
            await self.log_probe_state("natural_found", "Enemy natural confirmed; probe scouting complete")
            self.natural_confirmation_logged = True

        # Initialize waypoint queue:
        # Prioritize all candidate enemy_start_locations first (crucial for 4-player maps like Honorgrounds/CactusValley),
        # followed by the expansion locations ordered by distance from candidate start locations.
        if not self.probe_waypoints:
            primary_enemy_base = enemy_start_locs[0]
            known_main = self.get_enemy_main_location()
            expansion_origin = known_main or (
                primary_enemy_base if len(enemy_start_locs) == 1 else self.bot.game_info.map_center
            )
            self.enemy_expansion_locations = sorted(
                self.bot.expansion_locations_list,
                key=lambda p: p.distance_to(expansion_origin),
            )
            # Waypoints: all enemy start locations first, then expansions
            other_starts = [loc for loc in enemy_start_locs if loc != primary_enemy_base]
            self.probe_waypoints = [primary_enemy_base] + other_starts + self.enemy_expansion_locations
            self.current_waypoint_idx = 0

        # A confirmed natural is permanent scouting evidence, even after its ledger entry expires.
        scout_complete = self.enemy_natural_confirmed

        # Send one early probe scout around 19-20 supply; never replace it after loss or timeout.
        if self.scout_tag is None and not scout_complete and not self.probe_scout_dispatched:
            if self.bot.supply_workers >= 19:
                probes = self.bot.workers.gathering
                if probes:
                    scout = probes.closest_to(self.bot.start_location)
                    self.scout_tag = scout.tag
                    self.probe_scout_dispatched = True
                    self.probe_scout_start_time = current_time
                    self.last_probe_log_reason = None

        if self.scout_tag is not None:
            scout = self.bot.workers.find_by_tag(self.scout_tag)
            if not scout:
                # Scout was killed
                self.scout_tag = None
                self.scout_died_time = current_time
                self.probe_scout_start_time = None
                self.last_probe_end_reason = "probe_lost"
                await self.log_probe_state("probe_lost", "Probe scout lost")
                return

            # Probe Scout Retirement:
            if self.probe_scout_start_time is None:
                self.probe_scout_start_time = current_time
            scout_timed_out = current_time - self.probe_scout_start_time >= self.probe_scout_timeout
            should_retire = scout_complete or scout_timed_out
            if should_retire:
                self.scout_tag = None
                self.scout_died_time = current_time
                self.probe_scout_start_time = None
                reason = "natural_found" if scout_complete else "timeout"
                self.last_probe_end_reason = reason
                if scout_complete:
                    self.current_waypoint_idx = 0
                await self.log_probe_state(reason, f"Probe scout returned to mining @ {self.bot.time_formatted}")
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
                        # Continue cycling until a natural is confirmed and the intel is still current.
                        self.current_waypoint_idx = 0
                        target = self.probe_waypoints[0]
                scout.move(target)

    async def log_probe_state(self, reason: str, message: str):
        if reason == self.last_probe_log_reason:
            return
        self.last_probe_log_reason = reason
        if hasattr(self.bot, "debug_chat"):
            await self.bot.debug_chat("SCOUT", f"reason={reason}: {message}")

    def micro_observers(self):
        observers = self.bot.units(UnitTypeId.OBSERVER)
        if not observers:
            return

        enemy_start_locations = self.bot.enemy_start_locations or []
        if not enemy_start_locations:
            return

        enemy_main = self.get_enemy_main_location()
        if enemy_main is None:
            enemy_main = enemy_start_locations[0] if len(enemy_start_locations) == 1 else self.bot.game_info.map_center
        if self._sorted_expansion_origin != enemy_main:
            self._sorted_expansion_origin = enemy_main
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

            scout_after_probe_loss = (
                idx == 0
                and self.scout_tag is None
                and self.probe_scout_dispatched
                and not self.enemy_natural_confirmed
                and not self.detected_cloak
            )
            if scout_after_probe_loss:
                if self.observer_recon_started_at is None:
                    self.observer_recon_started_at = self.bot.time
                recon_waypoints = list(enemy_start_locations)
                recon_waypoints.extend(
                    position for position in self.enemy_expansion_locations
                    if position not in recon_waypoints
                )
                target_idx = int((self.bot.time - self.observer_recon_started_at) / 12.0) % len(recon_waypoints)
                target_pos = recon_waypoints[target_idx]
                if obs.distance_to(target_pos) > 3.0:
                    obs.move(target_pos)
            elif idx == 0:
                self.observer_recon_started_at = None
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

    def micro_hallucinated_phoenixes(self):
        phoenixes = [
            unit for unit in self.bot.units(UnitTypeId.PHOENIX)
            if getattr(unit, "is_hallucination", False)
        ]
        if not phoenixes:
            return

        enemy_start_locations = self.bot.enemy_start_locations or []
        if not enemy_start_locations:
            return

        enemy_main = self.get_enemy_main_location()
        origin = enemy_main or (
            enemy_start_locations[0] if len(enemy_start_locations) == 1 else self.bot.game_info.map_center
        )
        if self._sorted_expansion_origin != origin:
            self._sorted_expansion_origin = origin
            self.enemy_expansion_locations = sorted(
                self.bot.expansion_locations_list,
                key=lambda p: p.distance_to(origin),
            )

        waypoints = list(enemy_start_locations)
        for loc in self.enemy_expansion_locations:
            if loc not in waypoints:
                waypoints.append(loc)
        if not waypoints:
            return

        for idx, phoenix in enumerate(phoenixes):
            target_idx = int(self.bot.time / 10.0 + idx) % len(waypoints)
            target_pos = waypoints[target_idx]
            if phoenix.distance_to(target_pos) > 4.0:
                phoenix.move(target_pos)
