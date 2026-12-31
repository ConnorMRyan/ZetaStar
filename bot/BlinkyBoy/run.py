from ladder import run_ladder_game
from sc2.data import Race

from sc2.player import Bot
from bot import AlphaStarWannabe

bot = Bot(Race.Protoss, AlphaStarWannabe())


def main():
    # Ladder game started by LadderManager
    print("Starting ladder game...")
    result, opponentid = run_ladder_game(bot)
    print(result, " against opponent ", opponentid)


if __name__ == '__main__':
    main()