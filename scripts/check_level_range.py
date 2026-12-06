import argparse
import asyncio

from app.services import interests
from app.services.promotion_targeting import level_center_and_sigma
from scripts._common import (
    add_config_argument,
    add_constants_argument,
    connect,
    find_account,
    read_config,
    read_constants,
)


async def run(args: argparse.Namespace) -> None:
    """Print the rating range promotion targeting assumes for an account.

    Args:
        args: Parsed command line.
    """
    config = read_config(args.config)
    constants = read_constants(args.constants)
    promotion_constants = constants.promotions
    conn = await connect(config.database)
    try:
        row = await find_account(conn, args.id, args.handle)
        if not row:
            print("Account not found.")
            return

        print(f"Account: {row.sonolus_username}#{row.sonolus_handle} ({row.sonolus_id})")
        profile = await interests.load_profile(conn, row.sonolus_id, constants.interests)
        if profile is None:
            print("Level range: none (interest tracking is off)")
            return
        levels = interests.level_weights(profile)
        total = sum(weight for weight in levels.values() if weight > 0)
        print(f"Level interest weight: {total:.1f}")

        info = level_center_and_sigma(levels, promotion_constants)
        if info is None:
            minimum = promotion_constants.min_level_weight_for_range
            if total < minimum:
                print(f"Level range: not decided (needs a weight of at least {minimum:g})")
            else:
                print("Level range: undetermined (levels too spread out)")
            return

        center, sigma = info
        print("Level range: decided")
        print(f"  Center (median): {center:g}")
        print(f"  Spread (sigma): {sigma:g}")
        print(f"  Approx range: {round(center - sigma)} - {round(center + sigma)}")
        engaged = [level for level, weight in levels.items() if weight > 0]
        print(f"  Observed min/max: {min(engaged)} / {max(engaged)}")
    finally:
        await conn.close()


def main() -> None:
    """Parse the command line and print the account's level range."""
    p = argparse.ArgumentParser(description="Check an account's tracked level range")
    add_config_argument(p)
    add_constants_argument(p)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--handle", type=int, help="Sonolus handle")
    group.add_argument("--id", help="Sonolus id")
    asyncio.run(run(p.parse_args()))


if __name__ == "__main__":
    main()
