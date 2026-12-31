from __future__ import annotations

from enum import Enum, auto
from typing import TYPE_CHECKING
from sc2.data import Race
from sc2.ids.unit_typeid import UnitTypeId
from sc2.ids.upgrade_id import UpgradeId

if TYPE_CHECKING:
    from bot.alphastar_wannabe import AlphaStarWannabe


class BuildPathDirective(Enum):
    DEFENSIVE_BLINK_BATTERY_HOLD = auto()
    ALL_IN_TIMING = auto()
    THREE_BASE_MACRO_PRISM_TIMING = auto()
    ROBO_FIRST_SAFETY = auto()
    STANDARD_THREE_BASE_CIA = auto()


class OpeningPlan(Enum):
    STANDARD_MACRO = auto()
    DEFENSIVE_RUSH = auto()
    PUNISH_GREED = auto()
    ALL_IN_TIMING = auto()


class StrategyManager:
    """Translates scouting data, opponent race, and game time into target unit compositions,
    explicit build-path directives, tech priorities, and upgrade paths, allowing flags to dynamically switch off."""

    def __init__(self, bot: AlphaStarWannabe):
        self.bot = bot

        # Active build-path directive & opening plan
        self.build_path: BuildPathDirective = BuildPathDirective.STANDARD_THREE_BASE_CIA
        self.opening_plan: OpeningPlan = OpeningPlan.STANDARD_MACRO
        self.delay_third_base: bool = False
        self.prioritize_gateways: bool = False
        self.early_shield_battery: bool = False
        self.timing_attack_supply: int = 140
        self.timing_phase_name: str = "Standard 3-Base CIA / Blink-Robo"
        self.worker_cap: int = 70
        self.is_all_in: bool = False

        # Active strategic threat flags (dynamically toggleable)
        self.threat_bio: bool = False
        self.threat_mech_armored: bool = False
        self.threat_heavy_air: bool = False
        self.threat_cloak_or_mines: bool = False
        self.threat_siege_tanks: bool = False
        self.threat_lurkers: bool = False
        self.threat_ling_bane_swarm: bool = False

        # Target composition quotas
        self.desired_observers: int = 1
        self.target_colossi: int = 0
        self.target_immortals: int = 2
        self.target_voidrays: int = 0
        self.target_tempests: int = 0
        self.target_carriers: int = 0
        self.target_high_templars: int = 0
        self.target_archons: int = 0
        self.target_stalkers: int = 8  # Dynamic stalker cap to prevent 15-min mass stalker stagnation
        self.max_zealot_share: float = 0.35  # Zealots capped share of army

    async def on_step(self, iteration: int):
        self.evaluate_threats()
        self.update_target_composition()

    def get_effective_archon_target(self) -> int:
        target = self.target_archons
        if target <= 0 or self.bot.minerals < 1500 or self.bot.vespene < 1000:
            return target
        extra_archons = min(2, 1 + (self.bot.vespene - 1000) // 600)
        return target + extra_archons

    def evaluate_threats(self):
        """Read scout ledger and active game state to set/clear threat flags and update build paths."""
        scout = self.bot.scout_manager
        current_time = self.bot.time
        enemy_race = self.bot.enemy_race

        active_structures = scout.get_active_structures(ttl=180.0)
        active_units = scout.get_active_units(ttl=120.0)

        # 0. Threat Evaluation
        # 0.1 Cloak / Stealth / Burrow / Widow Mine
        cloak_units = {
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
            UnitTypeId.ROACHBURROWED,
        }
        self.threat_cloak_or_mines = (
            any(t in cloak_units for t, _, _ in active_structures)
            or any(t in cloak_units for t, _, _ in active_units)
            or any(u.is_cloaked for u in self.bot.enemy_units)
            or scout.enemy_dark_shrine_seen
        )

        # 0.2 Heavy Air threats
        high_tier_air_tech = {
            UnitTypeId.FLEETBEACON,
            UnitTypeId.GREATERSPIRE,
            UnitTypeId.FUSIONCORE,
        }
        has_high_tier_air_tech = any(t in high_tier_air_tech for t, _, _ in active_structures)
        air_prod_structures = sum(
            1 for t, _, _ in active_structures
            if t in {UnitTypeId.STARPORT, UnitTypeId.STARGATE, UnitTypeId.SPIRE}
        )
        air_combat_unit_types = {
            UnitTypeId.BATTLECRUISER,
            UnitTypeId.LIBERATOR,
            UnitTypeId.BANSHEE,
            UnitTypeId.CARRIER,
            UnitTypeId.TEMPEST,
            UnitTypeId.VOIDRAY,
            UnitTypeId.MUTALISK,
            UnitTypeId.CORRUPTOR,
            UnitTypeId.BROODLORD,
        }
        seen_air_combat_units = sum(
            1 for t, _, _ in active_units
            if t in air_combat_unit_types
        )
        self.threat_heavy_air = (
            has_high_tier_air_tech
            or air_prod_structures >= 2
            or seen_air_combat_units >= 2
        )

        # 0.3 Mech / Armored, Siege Tanks & Lurkers
        tank_types = {UnitTypeId.SIEGETANK, UnitTypeId.SIEGETANKSIEGED}
        self.threat_siege_tanks = any(t in tank_types for t, _, _ in active_units)

        lurker_types = {UnitTypeId.LURKERDENMP, UnitTypeId.LURKERMP, UnitTypeId.LURKERMPBURROWED}
        self.threat_lurkers = (
            any(t in lurker_types for t, _, _ in active_structures)
            or any(t in lurker_types for t, _, _ in active_units)
        )

        mech_types = {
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
        }
        self.threat_mech_armored = (
            any(t in mech_types for t, _, _ in active_structures)
            or any(t in mech_types for t, _, _ in active_units)
        )

        # 0.4 Bio & Swarm
        if enemy_race == Race.Terran:
            terran_bio_units = {
                UnitTypeId.MARINE,
                UnitTypeId.MARAUDER,
                UnitTypeId.MEDIVAC,
            }
            terran_mech_units = {
                UnitTypeId.SIEGETANK,
                UnitTypeId.SIEGETANKSIEGED,
                UnitTypeId.THOR,
                UnitTypeId.CYCLONE,
                UnitTypeId.HELLION,
                UnitTypeId.HELLIONTANK,
            }
            observed_bio = sum(1 for t, _, _ in active_units if t in terran_bio_units)
            observed_mech = sum(1 for t, _, _ in active_units if t in terran_mech_units)
            if observed_bio or observed_mech:
                self.threat_bio = observed_bio > observed_mech
                self.threat_mech_armored = observed_mech >= observed_bio
            else:
                terran_bio_structures = {
                    UnitTypeId.BARRACKS,
                    UnitTypeId.BARRACKSREACTOR,
                    UnitTypeId.BARRACKSTECHLAB,
                }
                self.threat_bio = not self.threat_mech_armored and (
                    any(t in terran_bio_structures for t, _, _ in active_structures)
                    or self.bot.time > 180
                )
        elif enemy_race == Race.Zerg:
            zerg_hydra_bio = {UnitTypeId.HYDRALISKDEN, UnitTypeId.HYDRALISK}
            self.threat_bio = (
                any(t in zerg_hydra_bio for t, _, _ in active_units)
                or any(t in zerg_hydra_bio for t, _, _ in active_structures)
            )

            zerg_swarm = {UnitTypeId.BANELINGNEST, UnitTypeId.BANELING, UnitTypeId.ZERGLING}
            swarm_count = sum(1 for t, _, _ in active_units if t in zerg_swarm)
            self.threat_ling_bane_swarm = swarm_count >= 12 or any(t == UnitTypeId.BANELINGNEST for t, _, _ in active_structures)
        else:
            self.threat_bio = False
            self.threat_ling_bane_swarm = False

        # 1. Explicit Build-Path Directives Driven by Scout Intel
        # Case A: Hard Early All-In Timing (Driven explicitly by config/flag `bot.config_all_in`)
        # 2-base Blink/Immortal/Prism or Chargelot/Immortal push, 46-50 workers, 6-8 gates, launches @ 95-115 supply
        if getattr(self.bot, "config_all_in", False) is True:
            self.build_path = BuildPathDirective.ALL_IN_TIMING
            self.opening_plan = OpeningPlan.ALL_IN_TIMING
            self.delay_third_base = True
            self.prioritize_gateways = True
            self.early_shield_battery = False
            self.timing_attack_supply = 95
            self.worker_cap = 48
            self.is_all_in = True
            self.timing_phase_name = "Hard 2-Base All-In Timing Push (95-115 Supply)"
        # Case B: Defensive Blink / Battery Hold (Proxy, rush, 2-base all-in, or unconfirmed natural past early scouting)
        elif scout.rush_detected or scout.proxy_detected or (scout.is_enemy_one_base and current_time < 360.0):
            self.build_path = BuildPathDirective.DEFENSIVE_BLINK_BATTERY_HOLD
            self.opening_plan = OpeningPlan.DEFENSIVE_RUSH
            self.delay_third_base = True
            self.prioritize_gateways = True
            self.early_shield_battery = True
            self.timing_attack_supply = 115
            self.worker_cap = 66
            self.is_all_in = False
            self.timing_phase_name = "Defensive Blink / Battery Hold (Proxy/Rush Defense)"
        # Case C: Robo-First Safety (early tech rush: Factory/Starport/Stargate/Dark Shrine on 1-2 bases)
        elif (
            (scout.enemy_dark_shrine_seen or self.threat_cloak_or_mines or (scout.enemy_gas_count >= 2 and current_time < 220.0))
            and current_time < 360.0
        ):
            self.build_path = BuildPathDirective.ROBO_FIRST_SAFETY
            self.opening_plan = OpeningPlan.STANDARD_MACRO
            self.delay_third_base = False
            self.prioritize_gateways = False
            self.early_shield_battery = True
            self.timing_attack_supply = 130
            self.worker_cap = 70
            self.is_all_in = False
            self.timing_phase_name = "Robo-First Safety (Early Observers + Tech Counter)"
        # Case D: 3-Base Macro -> Prism Timing (confirmed fast expand / greedy opening)
        elif scout.is_enemy_fast_expand and not scout.rush_detected and current_time < 420.0:
            self.build_path = BuildPathDirective.THREE_BASE_MACRO_PRISM_TIMING
            self.opening_plan = OpeningPlan.PUNISH_GREED
            self.delay_third_base = False
            self.prioritize_gateways = False
            self.early_shield_battery = False
            self.timing_attack_supply = 125
            self.worker_cap = 70
            self.is_all_in = False
            self.timing_phase_name = "3-Base Macro -> Prism Timing (Greed Punish)"
        # Case E: Standard 3-Base CIA / Blink-Robo (default / unscouted macro)
        else:
            self.build_path = BuildPathDirective.STANDARD_THREE_BASE_CIA
            self.opening_plan = OpeningPlan.STANDARD_MACRO
            self.delay_third_base = False
            self.prioritize_gateways = False
            self.early_shield_battery = False
            self.timing_attack_supply = 135
            self.worker_cap = 70
            self.is_all_in = False
            self.timing_phase_name = "Standard 3-Base CIA / Blink-Robo"

    def update_target_composition(self):
        """Set unit quotas and composition targets based on enemy race, detected threats, and late-game transitions."""
        enemy_race = self.bot.enemy_race
        game_time = self.bot.time
        ready_bases = self.bot.townhalls.ready.amount

        # Observers: army lead + base/lane patrol against stealth
        self.desired_observers = (
            2
            if self.threat_cloak_or_mines or self.threat_lurkers or game_time >= 360.0 or ready_bases >= 3
            else 1
        )

        # Reset composition counts
        self.target_colossi = 0
        self.target_immortals = 2
        self.target_voidrays = 0
        self.target_tempests = 0
        self.target_carriers = 0
        self.target_high_templars = 0
        self.target_archons = 2
        self.target_stalkers = 8
        self.max_zealot_share = 0.35

        # All-In Timing Override
        if self.is_all_in:
            self.target_colossi = 0
            self.target_immortals = 2
            self.target_voidrays = 0
            self.target_tempests = 0
            self.target_carriers = 0
            self.target_high_templars = 0
            self.target_archons = 0
            self.target_stalkers = 12
            self.max_zealot_share = 0.40
            return

        # 1. Lurkers are an immediate detection and armored-unit priority, even with other air tech present.
        if enemy_race == Race.Zerg and self.threat_lurkers:
            self.target_colossi = 0
            self.target_immortals = 5
            self.target_high_templars = 2 if game_time > 460 else 0
            self.target_archons = 4
            self.target_tempests = 2 if ready_bases >= 3 else 0
            self.target_stalkers = 6 if ready_bases >= 3 else 10
            self.desired_observers = 2
            self.max_zealot_share = 0.30

        # 2. Heavy Air (BCs, Carriers, Void Rays, Tempests, Broods)
        elif self.threat_heavy_air:
            # Archons + Blink Stalkers early/mid -> Tempests vs capital / Carriers / Void Rays, hard cap on Zealots
            self.target_colossi = 0
            self.target_immortals = 1
            self.target_archons = 4
            self.target_tempests = 3 if ready_bases >= 3 else 0
            self.target_voidrays = 2 if self.target_tempests == 0 else 0
            self.target_carriers = 2 if ready_bases >= 3 else 0
            self.target_high_templars = 2 if enemy_race in (Race.Zerg, Race.Protoss) else 0
            self.target_stalkers = 10
            self.max_zealot_share = 0.15  # Hard cap on Zealots vs Air

        # 3. Terran Bio (Marine/Marauder/Medivac/Mines)
        elif enemy_race == Race.Terran and (self.threat_bio or not self.threat_mech_armored):
            # Colossus (Thermal Lance) + Chargelots + HT (Storm) -> Archons, backed by Observers + Sentry
            self.target_colossi = 2 if game_time > 360 else 1
            self.target_immortals = 2
            self.target_high_templars = 3 if game_time > 420 else 0
            self.target_archons = 3 if game_time > 460 else 1
            self.target_stalkers = 6 if game_time > 480 else 10  # Shift gas from stalkers into Colossi/Storm
            self.max_zealot_share = 0.40

        # 4. Terran Mech (Tanks/Thors/Hellions)
        elif enemy_race == Race.Terran and (self.threat_mech_armored or self.threat_siege_tanks):
            # Immortals + Chargelots + Blink early/mid -> transition to Tempests/Carriers against Thor/Tank clumps
            self.target_colossi = 0
            self.target_immortals = 4
            self.target_archons = 2
            self.target_tempests = 3 if ready_bases >= 3 else 0
            self.target_carriers = 2 if ready_bases >= 4 else 0
            self.target_stalkers = 6 if ready_bases >= 3 else 10
            self.max_zealot_share = 0.35

        # 5. Zerg Swarm (Ling/Bane/Hydra)
        elif enemy_race == Race.Zerg and (self.threat_ling_bane_swarm or self.threat_bio):
            # Colossi or Storm/Archons + Chargelots buffer (avoid pure Stalker/Immortal into swarm)
            self.target_colossi = 2 if game_time > 400 else 1
            self.target_immortals = 2
            self.target_high_templars = 4 if game_time > 400 else 0
            self.target_archons = 4 if game_time > 460 else 2
            self.target_stalkers = 6 if game_time > 450 else 10
            self.max_zealot_share = 0.40

        # 6. Zerg Roach/Ravager
        elif enemy_race == Race.Zerg and self.threat_mech_armored:
            # Immortals + Archons against armored ground units
            self.target_colossi = 0
            self.target_immortals = 5
            self.target_high_templars = 2 if game_time > 460 else 0
            self.target_archons = 4
            self.target_stalkers = 6 if ready_bases >= 3 else 10
            self.max_zealot_share = 0.30

        # 7. PvP Gateway/Robo/Immortal
        elif enemy_race == Race.Protoss:
            # Immortals + Archons + Chargelots with enough Blink Stalkers to contest air/prism control
            self.target_colossi = 1 if game_time > 460 else 0
            self.target_immortals = 4
            self.target_high_templars = 2 if game_time > 460 else 0
            self.target_archons = 3 if game_time > 400 else 1
            self.target_tempests = 2 if ready_bases >= 3 else 0
            self.target_stalkers = 8 if ready_bases >= 3 else 12
            self.max_zealot_share = 0.35

        # 8. Default timeline / Unscouted
        else:
            if game_time < 360:
                self.target_colossi = 0
                self.target_immortals = 2
                self.target_archons = 1
                self.target_stalkers = 10
                self.max_zealot_share = 0.30
            else:
                self.target_colossi = 1
                self.target_immortals = 3
                self.target_high_templars = 2
                self.target_archons = 3
                self.target_tempests = 2 if ready_bases >= 3 else 0
                self.target_stalkers = 6
                self.max_zealot_share = 0.35
