import asyncio
from scraper.data_safety_scraper import fetch_data_safety

async def main():
    result = await fetch_data_safety("com.whatsapp")
    for e in result.entries:
        print(e.category, "-", e.data_type, "| purpose:", e.purpose, "| shared:", e.is_shared)
    print("declares no collection:", result.declared_no_collection)
    print("declares no sharing:", result.declared_no_sharing)
    print("security:", result.security)

asyncio.run(main())
