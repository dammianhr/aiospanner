import asyncio

from google.api_core.exceptions import AlreadyExists

from aiospanner.testing import create_database


async def main() -> None:
    try:
        path = await create_database(database="tutorial")
    except AlreadyExists:
        print("The tutorial database already exists")
    else:
        print(f"Created {path}")


if __name__ == "__main__":
    asyncio.run(main())
