# ZetaStar

[![Tests](https://github.com/ConnorMRyan/ZetaStar/actions/workflows/tests.yml/badge.svg)](https://github.com/ConnorMRyan/ZetaStar/actions/workflows/tests.yml)

A Protoss bot for StarCraft II, written in Python on [python-sc2](https://github.com/BurnySc2/python-sc2). The bot's class is called `AlphaStarWannabe`. It follows hand-written rules and uses no machine learning.

**[Watch it come back from behind and win](https://connorryan.dev/zetastar/)** in an interactive replay of a real game against the built-in VeryHard AI.

![A map of the game at 7:25, with ZetaStar's buildings in yellow and the AI's in red, above a chart where the AI's army value collapses](docs/replay.png)

*The same game at 7:25, drawn from its replay file. The chart shows the value of each army, and the AI's has just collapsed.*

## How it works

Each game step, the bot runs five managers:

| Manager | What it decides |
| --- | --- |
| `economy_manager.py` | Probes, gas, when to expand, moving workers between bases |
| `scout_manager.py` | Early probe scout, observer routes, a memory of enemy units and buildings, rush and proxy detection |
| `strategy_manager.py` | Opening plan, build path and which units to make, based on what was scouted |
| `production_manager.py` | Pylons, tech, upgrades, unit training, Chrono Boost |
| `army_director.py` | Attack, retreat and defend decisions, target choice, unit micro |

## Results

In the latest saved three-game run against the built-in VeryHard AI on Honorgrounds LE, it beat Protoss and Zerg and lost to Terran. Across all 20 saved replays, from many versions of the bot, it has 5 wins, 14 losses and a tie. VeryHard is the toughest built-in AI that doesn't cheat.

## Run it

You need Python 3.13, [uv](https://docs.astral.sh/uv/), StarCraft II and the Honorgrounds LE map.

```
uv sync
uv run python run.py                  # one game against BlinkyBoy, an earlier bot
uv run python -m bot.ladder_tester    # three games against the VeryHard AI
uv run python replay_analyzer.py      # win rate and length of the saved replays
```

Set `SC2PATH` to your StarCraft II folder. The default is `Z:\Blizzard\StarCraft II`.

## Test it

The tests use mocks, so they don't need the game installed.

```
uv run python -m unittest test_managers test_sc2_path
```

## More

ZetaStar is by [Connor Ryan](https://connorryan.dev).
